#!/usr/bin/env python3
"""Per-PR changelog fragment collector.

Background: every PR's direct edit to ``## [Unreleased]`` in
``CHANGELOG.md`` conflicts with every other in-flight PR's edit on the
same line range. Fragments give each PR its own file, eliminating the
conflicts. See hstack#238.

Fragment file format::

    changelog.d/<short-slug>.<section>.md

where ``<section>`` is one of ``added``, ``changed``, ``fixed``,
``removed``, ``deprecated``, ``security`` (Keep-a-Changelog
conventions, lowercased). The body is paste-ready markdown bullet
content — typically a single ``- ...`` block.

Modes
-----

``--collect`` (idempotent)
    Read every fragment in ``changelog.d/``, group by section, insert
    under ``## [Unreleased]`` in ``CHANGELOG.md``, delete the consumed
    fragments. A clean ``changelog.d/`` exits 0 with no edit.

``--release <version>``
    Rename ``## [Unreleased]`` to ``## [<version>] — <YYYY-MM-DD>``
    and add a fresh empty ``## [Unreleased]`` heading above. Run
    ``--collect`` first if you want fragments folded in; ``--release``
    only renames.

``--check``
    Validate every fragment file (extension belongs to the
    Keep-a-Changelog section set; non-empty body). Exits 1 with a
    summary if any are malformed. CI runs this to catch typos before
    merge — a fragment named ``foo.add.md`` (typo for ``added``)
    would otherwise be silently dropped by ``--collect``.

``--check --changed-from <file>``
    Same validation, restricted to the fragments named in ``<file>``
    (one repo-relative path per line — the shape ``gh api
    .../pulls/<n>/files --jq '.[].filename'`` prints). Paths outside
    the fragments directory are ignored; a listed path absent on disk
    was deleted by the change and is skipped. This is the mode the
    canonical CI workflow runs: a consumer whose tree already carries
    legacy malformed fragments stays green on unrelated PRs, while no
    NEW malformed fragment can land (hstack#1781).

Internals: parsing/rendering helpers live in ``_changelog_helpers``
sibling module and are loaded by file path so spec-loaded imports do
not alias another checkout's helper module.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import importlib.util
import re
import sys
from pathlib import Path
from types import ModuleType


def _load_helpers() -> ModuleType:
    """Load the sibling helper module by path, not by a process-global name."""
    helper_path = Path(__file__).resolve().with_name("_changelog_helpers.py")
    helper_suffix = hashlib.sha1(str(helper_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(
        f"_changelog_helpers_{helper_suffix}",
        helper_path,
    )
    if spec is None or spec.loader is None:
        raise ImportError(
            f"changelog_fragments: could not load helper module at {helper_path}"
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_helpers()

SECTION_RENDER_ORDER = _HELPERS.SECTION_RENDER_ORDER
UNRELEASED_HEADER = _HELPERS.UNRELEASED_HEADER
VALID_SECTIONS = _HELPERS.VALID_SECTIONS
_classify_fragment = _HELPERS._classify_fragment
_existing_section_blocks = _HELPERS._existing_section_blocks
_fragment_paths = _HELPERS._fragment_paths
_group_fragments = _HELPERS._group_fragments
_preamble = _HELPERS._preamble
_read_changelog = _HELPERS._read_changelog
_render_unreleased = _HELPERS._render_unreleased
_repo_root_default = _HELPERS._repo_root_default
_section_render_index = _HELPERS._section_render_index
_split_changelog_around_unreleased = _HELPERS._split_changelog_around_unreleased
_starts_fence = _HELPERS._starts_fence

# Re-export for the test surface (``tests/test_changelog_fragments.py``
# reaches through ``_MOD.<name>`` for direct unit checks). Keeping the
# names attached to this module preserves that contract after the
# helper split.
__all__ = [
    "SECTION_RENDER_ORDER",
    "UNRELEASED_HEADER",
    "VALID_SECTIONS",
    "_classify_fragment",
    "_existing_section_blocks",
    "_fragment_paths",
    "_group_fragments",
    "_preamble",
    "_read_changelog",
    "_render_unreleased",
    "_repo_root_default",
    "_section_render_index",
    "_split_changelog_around_unreleased",
    "_starts_fence",
    "main",
]


def _add_mode_args(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--collect",
        action="store_true",
        help="fold fragments into [Unreleased]; delete consumed fragments.",
    )
    mode.add_argument(
        "--release",
        metavar="VERSION",
        help="rename [Unreleased] -> [<VERSION>] - <date>; add fresh [Unreleased].",
    )
    mode.add_argument(
        "--check",
        action="store_true",
        help="validate fragment filenames + bodies; exit 1 on malformed.",
    )


def _add_location_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--changelog",
        type=Path,
        default=None,
        help="path to CHANGELOG.md (default: <repo-root>/CHANGELOG.md).",
    )
    parser.add_argument(
        "--fragments-dir",
        type=Path,
        default=None,
        help="path to changelog.d/ directory (default: <repo-root>/changelog.d).",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="release date (YYYY-MM-DD) for --release; defaults to today (UTC).",
    )
    parser.add_argument(
        "--changed-from",
        type=Path,
        default=None,
        metavar="FILE",
        help=(
            "with --check: validate only the fragments listed in FILE "
            "(one repo-relative path per line); other paths are ignored."
        ),
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="changelog_fragments",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_mode_args(parser)
    _add_location_args(parser)
    args = parser.parse_args(argv)
    if args.changed_from is not None and not args.check:
        parser.error("--changed-from is only meaningful with --check")
    return args


def _listed_fragment_paths(fragments_dir: Path, listing: Path) -> list[Path]:
    """Resolve the fragment paths a change touched, from a newline list.

    Entries are repo-relative (``changelog.d/<name>``) or absolute; only
    those directly under ``fragments_dir`` count. A listed path that no
    longer exists was deleted by the change and is reported as skipped —
    there is nothing on disk to validate.
    """
    if not listing.is_file():
        raise SystemExit(
            f"changelog_fragments: --changed-from file not found at {listing}"
        )
    repo_root = fragments_dir.parent
    selected: list[Path] = []
    for raw in listing.read_text(encoding="utf-8").splitlines():
        entry = raw.strip()
        if not entry:
            continue
        candidate = Path(entry) if Path(entry).is_absolute() else repo_root / entry
        if candidate.parent.resolve() != fragments_dir.resolve():
            continue
        if candidate.name == "README.md":
            continue
        if not candidate.exists():
            print(f"SKIP {entry}: deleted by this change; nothing to validate.")
            continue
        selected.append(candidate.resolve())
    return sorted(set(selected))


def _check_scope(fragments_dir: Path, changed_from: Path | None) -> list[Path] | None:
    """Return the fragments to validate, or ``None`` when there is nothing to do.

    Prints the "nothing to validate" / "clean" line itself so the caller
    only has to translate ``None`` into exit 0.
    """
    paths = _fragment_paths(fragments_dir)
    if changed_from is not None:
        paths = _listed_fragment_paths(fragments_dir, changed_from)
        if not paths:
            print(
                f"changelog_fragments: no fragment under {fragments_dir} is "
                f"named in {changed_from}; nothing to validate."
            )
            return None
    if not paths:
        print(f"changelog_fragments: no fragments under {fragments_dir} (clean).")
        return None
    return paths


def _report_check(fragments_dir: Path, good: list[Path], bad: list[tuple[Path, str]]) -> int:
    for path in good:
        print(f"OK  {path.relative_to(fragments_dir.parent)}")
    for path, reason in bad:
        print(
            f"BAD {path.relative_to(fragments_dir.parent)}: {reason}",
            file=sys.stderr,
        )
    if bad:
        print(
            f"changelog_fragments: {len(bad)} malformed fragment(s); "
            f"valid sections are {sorted(VALID_SECTIONS)}.",
            file=sys.stderr,
        )
        return 1
    print(f"changelog_fragments: {len(good)} fragment(s) OK.")
    return 0


def _check_fragments(fragments_dir: Path, changed_from: Path | None = None) -> int:
    """Validate fragments. Returns 0 on success, 1 if any malformed.

    With ``changed_from`` the scope narrows to the listed fragments;
    the directory itself must still exist (a consumer that never
    adopted ``changelog.d/`` fails loud rather than passing vacuously).
    """
    paths = _check_scope(fragments_dir, changed_from)
    if paths is None:
        return 0
    bad: list[tuple[Path, str]] = []
    good: list[Path] = []
    for path in paths:
        section_or_none, body_or_reason = _classify_fragment(path)
        if section_or_none is None:
            bad.append((path, body_or_reason))
        else:
            good.append(path)
    return _report_check(fragments_dir, good, bad)


def _refuse_malformed_collect(fragments_dir: Path, malformed: list[tuple[Path, str]]) -> int:
    for path, reason in malformed:
        print(
            f"BAD {path.relative_to(fragments_dir.parent)}: {reason}",
            file=sys.stderr,
        )
    print(
        f"changelog_fragments: {len(malformed)} malformed fragment(s); refusing to collect.",
        file=sys.stderr,
    )
    return 1


def _consume_fragments(paths: list[Path]) -> int:
    consumed = 0
    for path in paths:
        section_or_none, _reason = _classify_fragment(path)
        if section_or_none is not None:
            path.unlink()
            consumed += 1
    return consumed


def _collect(changelog_path: Path, fragments_dir: Path) -> int:
    paths = _fragment_paths(fragments_dir)
    if not paths:
        print(f"changelog_fragments: no fragments under {fragments_dir}; nothing to collect.")
        return 0
    grouped, malformed = _group_fragments(paths)
    if malformed:
        return _refuse_malformed_collect(fragments_dir, malformed)
    text = _read_changelog(changelog_path)
    head, unreleased_block, tail = _split_changelog_around_unreleased(text)
    new_unreleased = _render_unreleased(
        _preamble(unreleased_block),
        _existing_section_blocks(unreleased_block),
        grouped,
    )
    changelog_path.write_text(head + new_unreleased + tail, encoding="utf-8")
    consumed = _consume_fragments(paths)
    print(
        f"changelog_fragments: collected {consumed} fragment(s) into "
        f"{changelog_path.name} under [Unreleased]."
    )
    return 0


def _release(changelog_path: Path, version: str, date_iso: str) -> int:
    text = _read_changelog(changelog_path)
    head, unreleased_block, tail = _split_changelog_around_unreleased(text)
    # Strip surrounding whitespace before re-inserting under the
    # versioned header so spacing matches the rest of the file.
    unreleased_body = unreleased_block.lstrip("\n").rstrip()
    if not unreleased_body.strip():
        raise SystemExit(
            "changelog_fragments: [Unreleased] is empty; refusing to cut a release "
            "with no content. Run --collect first OR add entries manually."
        )
    versioned_header = f"## [{version}] — {date_iso}\n"
    fresh_unreleased = f"{UNRELEASED_HEADER}\n\n"
    head_without_unreleased = head.rsplit(UNRELEASED_HEADER, 1)[0]
    new_text = (
        head_without_unreleased
        + fresh_unreleased
        + versioned_header
        + "\n"
        + unreleased_body
        + "\n\n"
        + tail
    )
    changelog_path.write_text(new_text, encoding="utf-8")
    print(
        f"changelog_fragments: cut release {version} dated {date_iso}; "
        "fresh [Unreleased] heading added."
    )
    return 0


def _validate_release_date(date_iso: str) -> None:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_iso):
        raise SystemExit(
            f"changelog_fragments: --date must be YYYY-MM-DD; got {date_iso!r}"
        )
    try:
        _dt.date.fromisoformat(date_iso)
    except ValueError as exc:
        raise SystemExit(
            f"changelog_fragments: --date must be a real calendar date; got {date_iso!r}"
        ) from exc


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    repo_root = _repo_root_default()
    changelog_path = (args.changelog or repo_root / "CHANGELOG.md").resolve()
    fragments_dir = (args.fragments_dir or repo_root / "changelog.d").resolve()
    if args.check:
        return _check_fragments(fragments_dir, args.changed_from)
    if args.collect:
        return _collect(changelog_path, fragments_dir)
    if args.release:
        date_iso = args.date or _dt.datetime.now(_dt.UTC).strftime("%Y-%m-%d")
        _validate_release_date(date_iso)
        return _release(changelog_path, args.release, date_iso)
    raise SystemExit("changelog_fragments: unreachable mode dispatch")


if __name__ == "__main__":
    sys.exit(main())
