#!/usr/bin/env python3
"""Per-PR CI-optimization-audit fragment collector.

Background: ``docs/ci_optimization_audit.md`` is the append-only record
every ``/accelerate-ci`` pass writes to. Because every PR appended to
the SAME sections of that one file, every pair of in-flight CI PRs
collided on the same line range — the identical failure mode that
``changelog.d/`` (hstack#238) and ``coordination/current_actions.d/``
already solved. Fragments give each PR its own file, so audit entries
never conflict.

Fragment file format::

    docs/ci_optimization_audit.d/<short-slug>.<section>.md

where ``<section>`` selects where ``--collect`` folds the body:

``bottleneck``
    One or more table rows appended to ``## Known bottlenecks``.
``tried``
    A ``### <date> - <change>`` block appended to ``## Tried & measured``.
``dropped``
    One or more table rows appended to ``## Dropped during review`` -
    the landmine list the skill makes mandatory reading.
``finding``
    A self-contained ``## `` section appended at the end of the audit
    (root-cause write-ups, fresh measurement passes).

Each section's body shape is validated, not assumed: prose appended to
a markdown table silently ENDS the table, which would drop landmines
out of the rendered list.

Modes
-----

``--check``
    Validate every fragment (name, non-empty body, section-appropriate
    body shape). Exits 1 with a summary if any are malformed. CI runs
    this so a typoed section (``.drop.md`` for ``.dropped.md``) cannot
    merge and be silently skipped by ``--collect``.

``--list``
    Print each pending fragment's section, slug, and FULL body.
    ``/accelerate-ci`` Step 0 reads this alongside the audit document,
    so an uncollected landmine is still visible to the next pass. The
    WHOLE body is printed because a ``dropped`` fragment may hold
    several rows, and a malformed fragment makes this mode exit 1
    rather than let a reader treat the listing as complete.

``--collect`` (idempotent)
    Fold every fragment into ``docs/ci_optimization_audit.md`` under
    its section and delete the consumed files. An empty fragments
    directory exits 0 with no edit.

Internals: reading and validating a fragment lives in the
``_ci_audit_helpers`` sibling module, and folding a validated body into
the document in ``_ci_audit_folding``. Both are loaded by file path so a
spec-loaded import never aliases another checkout's module.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

AUDIT_RELPATH = Path("docs") / "ci_optimization_audit.md"
FRAGMENTS_RELPATH = Path("docs") / "ci_optimization_audit.d"


def _load_sibling(stem: str) -> ModuleType:
    """Load a sibling internals module by path, not by a process-global name."""
    module_path = Path(__file__).resolve().with_name(f"{stem}.py")
    suffix = hashlib.sha1(str(module_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"{stem}_{suffix}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(
            f"ci_audit_fragments: could not load helper module at {module_path}"
        )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_sibling("_ci_audit_helpers")
_FOLDING = _load_sibling("_ci_audit_folding")
_COLLECT = _load_sibling("_ci_audit_collect")

_collect = _COLLECT._collect
_reject_non_directory = _COLLECT._reject_non_directory
_report_malformed = _COLLECT._report_malformed

SECTION_BODY_PREFIX = _HELPERS.SECTION_BODY_PREFIX
SECTION_COLLECT_ORDER = _FOLDING.SECTION_COLLECT_ORDER
SECTION_HEADINGS = _HELPERS.SECTION_HEADINGS
TABLE_SECTIONS = _HELPERS.TABLE_SECTIONS
VALID_SECTIONS = _HELPERS.VALID_SECTIONS
body_shape_reason = _HELPERS.body_shape_reason
classify_fragment = _HELPERS.classify_fragment
collect_into = _FOLDING.collect_into
find_heading = _FOLDING.find_heading
fold_one = _FOLDING.fold_one
fragment_paths = _HELPERS.fragment_paths
group_fragments = _FOLDING.group_fragments
indented_body = _FOLDING.indented_body
repo_root_default = _HELPERS.repo_root_default
section_end = _FOLDING.section_end
table_insert_point = _FOLDING.table_insert_point
write_atomic = _FOLDING.write_atomic

__all__ = [
    "SECTION_BODY_PREFIX",
    "SECTION_COLLECT_ORDER",
    "SECTION_HEADINGS",
    "TABLE_SECTIONS",
    "VALID_SECTIONS",
    "body_shape_reason",
    "classify_fragment",
    "collect_into",
    "find_heading",
    "fold_one",
    "fragment_paths",
    "group_fragments",
    "indented_body",
    "main",
    "repo_root_default",
    "section_end",
    "table_insert_point",
    "write_atomic",
]


# The three mutually exclusive modes, as data rather than as three
# near-identical ``add_argument`` calls. Adding a fourth mode is then a
# row here, and it cannot accidentally land outside the exclusive group.
_MODES: tuple[tuple[str, str], ...] = (
    ("--check", "validate fragment filenames + body shapes; exit 1 on malformed."),
    ("--list", "print every pending fragment IN FULL; exit 1 if any is unreadable."),
    ("--collect", "fold fragments into the audit document; delete consumed fragments."),
)


def _add_mode_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach the exclusive, required mode flags."""

    mode = parser.add_mutually_exclusive_group(required=True)
    for flag, help_text in _MODES:
        mode.add_argument(flag, action="store_true", help=help_text)


def _add_path_arguments(parser: argparse.ArgumentParser) -> None:
    """Attach the two path overrides, each defaulting inside the repo."""

    parser.add_argument(
        "--audit",
        type=Path,
        default=None,
        help=f"path to the audit document (default: <repo-root>/{AUDIT_RELPATH}).",
    )
    parser.add_argument(
        "--fragments-dir",
        type=Path,
        default=None,
        help=f"path to the fragments directory (default: <repo-root>/{FRAGMENTS_RELPATH}).",
    )


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ci_audit_fragments",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_mode_arguments(parser)
    _add_path_arguments(parser)
    return parser.parse_args(argv)






def _check(fragments_dir: Path) -> int:
    """Validate fragments. Returns 0 on success, 1 if any are malformed.

    A missing directory is CLEAN, not an error: a repo that has never
    run an acceleration pass has no audit and no fragments, and this
    check runs in every consumer's CI.
    """
    _reject_non_directory(fragments_dir)
    if not fragments_dir.exists():
        print(f"ci_audit_fragments: no fragments directory at {fragments_dir} (clean).")
        return 0
    paths = fragment_paths(fragments_dir)
    if not paths:
        print(f"ci_audit_fragments: no fragments under {fragments_dir} (clean).")
        return 0
    grouped, malformed = group_fragments(paths, fragments_dir)
    good = sum(len(bodies) for bodies in grouped.values())
    for path in paths:
        if path not in {bad_path for bad_path, _ in malformed}:
            print(f"OK  {path.relative_to(fragments_dir.parent)}")
    _report_malformed(malformed, fragments_dir)
    if malformed:
        print(
            f"ci_audit_fragments: {len(malformed)} malformed fragment(s); valid "
            f"sections are {sorted(VALID_SECTIONS)}.",
            file=sys.stderr,
        )
        return 1
    print(f"ci_audit_fragments: {good} fragment(s) OK.")
    return 0


def _list(fragments_dir: Path) -> int:
    """Print every pending fragment IN FULL. Returns 1 if any is malformed.

    This is the mandatory reading path for landmines not yet folded into
    the audit, so it prints whole bodies (a ``dropped`` fragment may hold
    several rows) and refuses to report success when it had to skip
    something a reader therefore never saw.
    """
    _reject_non_directory(fragments_dir)
    paths = fragment_paths(fragments_dir)
    if not paths:
        print("ci_audit_fragments: no pending audit fragments.")
        return 0
    malformed = 0
    for path in paths:
        section_or_none, body_or_reason = classify_fragment(path, fragments_dir)
        if section_or_none is None:
            malformed += 1
            print(f"  {path.name}  [MALFORMED: {body_or_reason}]", file=sys.stderr)
            continue
        slug = path.name.rsplit(f".{section_or_none}.md", 1)[0]
        print(f"  [{section_or_none}] {slug}")
        print(indented_body(body_or_reason))
    if malformed:
        print(
            f"ci_audit_fragments: {malformed} pending fragment(s) could not be read "
            "and are NOT listed above; fix them before relying on this listing.",
            file=sys.stderr,
        )
        return 1
    return 0


















def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    repo_root = repo_root_default()
    # NOT resolve(), for the same reason the fragments directory below is not
    # resolved: it dereferences a symlink this program has to REFUSE. A
    # default audit that is a link into another checkout made --collect
    # replace that external file and drop its lock and journal beside it,
    # while the local fragments were consumed as though the fold had landed
    # here (agent-review HIGH on #1604). abspath normalises without
    # following, so _require_audit_document sees the path as given.
    audit_path = Path(os.path.abspath(args.audit or repo_root / AUDIT_RELPATH))
    # NOT resolve(): it dereferences the symlink this program has to refuse,
    # so a live one made --collect scan and unlink inside its target directory
    # and a dangling one made --check report the missing target as clean
    # (round-15 review). abspath normalises without following, and
    # _reject_non_directory below sees the path as given.
    fragments_dir = Path(
        os.path.abspath(args.fragments_dir or repo_root / FRAGMENTS_RELPATH)
    )
    if args.check:
        return _check(fragments_dir)
    if args.list:
        return _list(fragments_dir)
    if args.collect:
        return _collect(audit_path, fragments_dir)
    raise SystemExit("ci_audit_fragments: unreachable mode dispatch")


if __name__ == "__main__":
    sys.exit(main())
