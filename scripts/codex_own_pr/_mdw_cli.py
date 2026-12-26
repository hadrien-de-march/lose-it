"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from collections.abc import Sequence
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._daemon_orchestrate_defer import (
    OrchestrateDeferError,
)
from codex_own_pr._mdw_config import (
    GhRunner,
    bounded_run_gh,
    reset_label_scan_cache,
)
from codex_own_pr._mdw_records import (
    _resolve_repo,
)
from codex_own_pr._mdw_recover import (
    _recent_merged_prs,
    _run_open_stale_sweep,
    recover_dropped_defer,
)

if TYPE_CHECKING:
    pass


def _seam() -> ModuleType:
    """``codex_own_pr.medium_defer_watchdog``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.medium_defer_watchdog")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    _refuse_bad_flags(parser, args)
    repo_root = os.path.abspath(args.repo_root)
    run_gh = _seam()._default_run_gh
    # Target resolution is inside the handler: a sweep that cannot enumerate
    # its own targets must report rc=1, not sweep zero PRs and exit 0 — which
    # is the same "could not look reads as nothing to report" the ingest guard
    # in ``_gh_json`` refuses one layer down (hstack#1614).
    try:
        repo = args.repo or _resolve_repo(run_gh)
        if args.tick_theme_sections:
            return _tick_theme_sections(run_gh, repo=repo, pr_number=args.pr)
        if args.close_done_theme_trackers:
            return _close_done_trackers(run_gh, repo=repo, apply=not args.dry_run)
        if args.scan_open_stale is not None:
            return _run_open_stale_sweep(run_gh, repo=repo, limit=args.scan_open_stale)
        if args.scan_recent_merged is not None:
            targets = _recent_merged_prs(
                run_gh, repo=repo, limit=args.scan_recent_merged
            )
        else:
            targets = [args.pr]
    except OrchestrateDeferError as exc:
        print(f"medium-defer-watchdog: ERROR {exc}", file=sys.stderr)
        return 1

    # One sweep, one set of label enumerations.
    reset_label_scan_cache()
    recovered, errors = _reconcile_targets(targets, repo_root=repo_root, repo=repo, run_gh=run_gh)
    if recovered:
        print(f"medium-defer-watchdog: recovered {recovered} dropped deferral(s).")
    # Non-zero ONLY on hard errors. A successful RECOVERY is the system
    # self-healing (surfaced as a ::warning:: annotation, with the filed
    # deferred-medium PR as the durable reviewable artifact) — not a failed run.
    return 1 if errors else 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="medium-defer-watchdog",
        description=(
            "Post-merge watchdog: recover a Rule-3 deferral dropped because a "
            "PR merged via a path that bypassed the script merge gate "
            "(UI / admin / manual merge)."
        ),
    )
    parser.add_argument("--repo", help="owner/repo (autodetected via gh if omitted)")
    parser.add_argument("--repo-root", default=".", help="consumer repo root used to resolve the daemon owner slug")
    _add_tick_flag(parser)
    target = parser.add_mutually_exclusive_group(required=True)
    _add_close_done_flags(parser, target)
    target.add_argument("--pr", type=int, help="a single merged PR to reconcile")
    target.add_argument(
        "--scan-recent-merged", type=int, metavar="N",
        help="sweep the N most-recently-merged PRs (cron safety net)",
    )
    target.add_argument(
        "--scan-open-stale", type=int, metavar="N",
        help=(
            "report the N most-recently-updated OPEN PRs whose merge a STALE "
            "deferral blocks (report-only; exits 1 when any is found)"
        ),
    )
    return parser


def _add_close_done_flags(parser: argparse.ArgumentParser, target: argparse._MutuallyExclusiveGroup) -> None:
    target.add_argument(
        "--close-done-theme-trackers", action="store_true",
        help="close every open theme tracker whose counted sections are all ticked done, then tick the merged "
        "follow-ups of the last days whose sections are still open (cron safety net)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="with --close-done-theme-trackers: report what it would close, tick and change nothing",
    )


def _add_tick_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--tick-theme-sections", action="store_true",
        help="with --pr: theme mode only, tick the merged follow-up's `Sections:` done on the theme trackers it "
        "references (theme-medium-trackers PR 3); a no-op in per_parent mode",
    )


def _refuse_bad_flags(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Exit 2 on a flag value or a combination no mode takes."""
    if args.scan_recent_merged is not None and args.scan_recent_merged <= 0:
        parser.error("--scan-recent-merged must be a positive integer")
    if args.scan_open_stale is not None and args.scan_open_stale <= 0:
        parser.error("--scan-open-stale must be a positive integer")
    if args.dry_run and not args.close_done_theme_trackers:
        parser.error("--dry-run applies to --close-done-theme-trackers only")


def _close_done_trackers(run_gh: GhRunner, *, repo: str, apply: bool) -> int:
    """``--close-done-theme-trackers``: close what is done, then (never in a dry run) make the lost ticks again on what
    stays open, unless a rate limit ended the first part; 1 when either part was refused."""
    from codex_own_pr._mdw_theme_catch_up import run_catch_up  # noqa: PLC0415 — only this mode needs them
    from codex_own_pr._mdw_theme_close import run_pass  # noqa: PLC0415

    left_open: dict[int, frozenset[int] | None] = {}
    closed = run_pass(run_gh, repo=repo, apply=apply, open_parents=left_open)
    return max(closed, run_catch_up(bounded_run_gh, repo=repo, left_open=left_open)) if apply else closed


def _tick_theme_sections(run_gh: GhRunner, *, repo: str, pr_number: int | None) -> int:
    """``--tick-theme-sections``: one merged PR, its sections ticked; 1 on a refusal, named."""
    if pr_number is None:
        print("medium-defer-watchdog: ERROR --tick-theme-sections needs --pr", file=sys.stderr)
        return 1
    from codex_own_pr._mdw_theme import tick_theme_sections  # noqa: PLC0415 — only this mode needs it

    result = tick_theme_sections(run_gh, repo=repo, pr_number=pr_number)
    print(f"medium-defer-watchdog: PR #{result.pr_number} {result.status}: {result.detail}")
    return 0


def _reconcile_targets(targets: list[int], *, repo_root: str, repo: str, run_gh: GhRunner) -> tuple[int, int]:
    """Run the watchdog on each target PR; ``(recovered, errors)``."""
    recovered = 0
    errors = 0
    for pr_number in targets:
        try:
            result = recover_dropped_defer(
                pr_number=pr_number,
                repo_root=repo_root,
                repo=repo,
                run_gh=run_gh,
            )
        except OrchestrateDeferError as exc:
            errors += 1
            print(f"medium-defer-watchdog: PR #{pr_number} ERROR: {exc}", file=sys.stderr)
            continue
        print(f"medium-defer-watchdog: PR #{result.pr_number} {result.status}: {result.detail}")
        if result.status == "recovered":
            recovered += 1
            print(
                f"::warning title=Dropped deferral recovered::PR "
                f"#{result.pr_number} merged without its required deferral; "
                f"filed deferred-medium tracking issue #{result.tracking_issue}"
            )
    return recovered, errors
