#!/usr/bin/env python3
"""Per-PR active-claim fragment validator.

Background: ``coordination/CURRENT_ACTIONS.md`` was historically a
shared "Active Entries" board edited directly by every agent. Every
PR's edit to that single block conflicted with every other in-flight
PR's edit on the same line range, costing real time on every back-to-
back PR cycle. We replaced the shared board with per-branch fragment
files under ``coordination/current_actions.d/``, identical in spirit
to ``changelog.d/`` (see hstack#238). Each agent gets its own file,
no conflicts.

Fragment file format::

    coordination/current_actions.d/<branch-slug>.md

where ``<branch-slug>`` is a kebab-case slug derived from the agent's
PR branch name (drop ``/`` separators in favor of ``-``). The body
is free-form markdown — conventionally a short bulleted block with
``branch``, ``status``, ``started_at``, ``scope``, ``owned_paths``,
and ``notes`` keys, but the validator only enforces that the file
is named correctly and the body is non-empty.

Modes
-----

``--check``
    Validate every fragment file under ``coordination/current_actions.d/``
    (filename matches ``<slug>.md``; body non-empty). Exits 1 with a
    summary if any are malformed. CI runs this on every PR so a typo
    in the extension or an empty file is caught before it ships.

``--list``
    Print every LOCAL fragment's ``branch-slug`` plus the first
    non-empty line of its body — only fragments already in your
    checkout (i.e. on your current branch + everything merged into
    main). Use ``--list-remote`` for the cross-branch view.

``--list-remote``
    Enumerate every open PR via ``gh pr list`` and fetch each
    immutable head's ``coordination/current_actions.d/`` fragments through
    bulk Git-object reads and reusable, exact-head scan receipts. Provides the live
    cross-branch claim view that ``--list`` cannot: per-branch
    fragments live only on each PR's own branch until merge, so a
    local checkout never sees concurrent open-PR claims. This mode
    walks them. Skips fork-based ("isCrossRepository") PRs because
    authentication against the head repo cannot be assumed.

Usage examples
--------------

    # During PR authoring — agents call this once with the entry text:
    cat <<'EOF' > coordination/current_actions.d/feat-some-thing.md
    - branch: `feat/some-thing`
    - status: in_progress
    - scope: add the some-thing feature
    EOF

    # In CI:
    python3 scripts/coordination_fragments.py --check

    # Operator (local view — only your branch + main):
    python3 scripts/coordination_fragments.py --list

    # Operator (cross-branch view — every open PR):
    python3 scripts/coordination_fragments.py --list-remote
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Make the helper sibling importable from the script directory in BOTH
# script-mode (``python3 scripts/coordination_fragments.py``) and
# package-mode (``python3 -m hstack.resources.templates...``). The
# previous bare ``except ImportError:`` swallowed every import failure
# from the relative form — including symbol-level errors INSIDE
# ``_coordination_helpers`` — and replaced them with a misleading
# fallback ModuleNotFoundError from the bare-name retry, hiding the
# true cause from the operator (#363 round-1 review MEDIUM, deferred
# to #378). An explicit sys.path bootstrap removes the dual-import
# branch entirely so any real import error surfaces with its original
# traceback.
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))
from _coordination_helpers import (  # noqa: E402
    FRAGMENT_NAME_RE,
    classify_fragment,
    first_non_empty_line,
    fragment_paths,
    gh_json_result,
    list_remote_fragments,
    repo_root_default,
)

# Re-export legacy private names so any out-of-tree caller importing
# them keeps working bit-for-bit. See module docstring for the public
# CLI surface (--check / --list / --list-remote), which is the actual
# stable contract.
_FRAGMENT_NAME_RE = FRAGMENT_NAME_RE
_repo_root_default = repo_root_default
_fragment_paths = fragment_paths
_classify_fragment = classify_fragment
_first_non_empty_line = first_non_empty_line
_gh_json_result = gh_json_result
_list_remote_fragments = list_remote_fragments


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="coordination_fragments",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_mode_args(parser)
    _add_option_args(parser)
    return parser.parse_args(argv)


def _add_mode_args(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--check",
        action="store_true",
        help="validate fragment filenames + bodies; exit 1 on malformed.",
    )
    mode.add_argument(
        "--list",
        action="store_true",
        help=(
            "print every LOCAL fragment's slug + first body line "
            "(only fragments already in your checkout)."
        ),
    )
    mode.add_argument(
        "--list-remote",
        action="store_true",
        help=(
            "fetch fragments from EVERY open PR's branch via gh and "
            "print one line per fragment. Provides the cross-branch "
            "live-claim view that the local --list cannot, since "
            "fragments live on each PR's own branch until merge. "
            "Requires gh authenticated; skips fork-based PRs."
        ),
    )


def _add_option_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--fragments-dir",
        type=Path,
        default=None,
        help=(
            "path to coordination/current_actions.d/ "
            "(default: <repo-root>/coordination/current_actions.d). "
            "Used by --check and --list; ignored by --list-remote."
        ),
    )
    parser.add_argument(
        "--remote-pr-limit",
        type=int,
        default=100,
        help=(
            "max number of open PRs to query in --list-remote "
            "(default: 100, the gh pr list default cap)."
        ),
    )


def _check_fragments(fragments_dir: Path) -> int:
    """Validate fragments. Returns 0 on success, 1 if any malformed."""
    paths = fragment_paths(fragments_dir)
    if not paths:
        print(f"coordination_fragments: no fragments under {fragments_dir} (clean).")
        return 0
    bad: list[tuple[Path, str]] = []
    good: list[Path] = []
    for path in paths:
        slug_or_none, body_or_reason = classify_fragment(path)
        if slug_or_none is None:
            bad.append((path, body_or_reason))
        else:
            good.append(path)
    for path in good:
        print(f"OK  {path.relative_to(fragments_dir.parent)}")
    for path, reason in bad:
        print(
            f"BAD {path.relative_to(fragments_dir.parent)}: {reason}",
            file=sys.stderr,
        )
    if bad:
        print(
            f"coordination_fragments: {len(bad)} malformed fragment(s).",
            file=sys.stderr,
        )
        return 1
    print(f"coordination_fragments: {len(good)} fragment(s) OK.")
    return 0


def _list_fragments(fragments_dir: Path) -> int:
    """Print every fragment's slug + first non-empty body line."""
    paths = fragment_paths(fragments_dir)
    if not paths:
        print("coordination_fragments: no active claims.")
        return 0
    for path in paths:
        slug_or_none, body_or_reason = classify_fragment(path)
        if slug_or_none is None:
            print(
                f"  {path.name}  [MALFORMED: {body_or_reason}]",
                file=sys.stderr,
            )
            continue
        print(f"  {slug_or_none}  {first_non_empty_line(body_or_reason)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.list_remote:
        return list_remote_fragments(args.remote_pr_limit)
    repo_root = repo_root_default()
    fragments_dir = (
        args.fragments_dir
        or repo_root / "coordination" / "current_actions.d"
    ).resolve()
    if args.check:
        return _check_fragments(fragments_dir)
    if args.list:
        return _list_fragments(fragments_dir)
    raise SystemExit(
        "coordination_fragments: no mode selected "
        "(use --check, --list, or --list-remote)"
    )


if __name__ == "__main__":
    raise SystemExit(main())
