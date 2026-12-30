#!/usr/bin/env python3
"""Is anyone WORKING PR #N? Complements `pr-writer-lease status`.

``pr-writer-lease status`` answers the narrower "may I write to this branch
right now", and is absent for the entire interval between someone's pushes —
which is most of the time a branch is being worked. This answers the wider
question: from a worktree checkout, from the OWN/FOREIGN/UNKNOWN push
attribution (``pr_push_record``, hstack#1868 wave), and — via
``--idle-takeover-check`` — from the direct clock of PR Merge Discipline Rule 7
(``pr_ownership_verdict.direct_takeover_verdict``), or the richer
claim-or-yield workflow (``--nudge`` / ``--takeover-check``).

It is a DETECTOR, not a mutex: it takes nothing and blocks nothing. The push
lease remains the thing that actually serialises writes.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

# `pr_push_record` and the `pr_ownership_*` siblings sit beside this script.
# Running the script puts that directory on sys.path, but a test loading this
# file by PATH (importlib) does not — so make the sibling import work either
# way instead of failing only under test.
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pr_ownership_nudge import DEFAULT_NUDGE_MINUTES, post_nudge
from pr_ownership_signals import (
    Head,
    OwnershipError,
    Worktree,
    committer_date_epoch,
    describe,
    head_repo_identity,
    json_worktree,
    local_worktrees_for_branch,
    pr_head_ref,
)
from pr_ownership_verdict import (
    LIVE_MTIME_SECONDS,
    direct_takeover_verdict,
    takeover_verdict,
)
from pr_ownership_walk import Newest, newest_mtime_epoch, write_age
from pr_push_record import Attribution, attribute


def _attribution_lines(attribution: Attribution | None) -> list[str]:
    """What the idleness clock is EVIDENCE OF, spelled out.

    Without this, a session reads its own subagent's push back as a live peer
    and stands down on its own work (QTP #8704: `idle=8m`, reported as a live
    owner, PR at ten review rounds).
    """
    if attribution is None:
        return []
    labels = {"OWN": "this session pushed", "FOREIGN": "another session pushed"}
    label = labels.get(attribution.state, "no record says who pushed")
    return [f"  LAST PUSH: {attribution.state} — {label} the current head.", f"  {attribution.reason}"]


def _report_unheld(pr_number: int, branch: str, attribution: Attribution | None) -> int:
    """No local worktree holds the branch: say so, and what that does NOT prove."""
    print(
        f"pr-ownership: no worktree has PR #{pr_number}'s branch "
        f"{branch!r} checked out. Nothing here says it is being worked — "
        "but this is a DETECTOR, not a mutex, and it cannot see a session "
        "that has not made a worktree yet. Take the push lease before "
        "writing."
    )
    for line in _attribution_lines(attribution):
        print(line)
    return 0


def report(
    pr_number: int, branch: str, holders: list[Worktree], now: float, attribution: Attribution | None = None
) -> int:
    """The human report: exit 0 when nobody holds the branch here, 2 when a worktree does."""
    if not holders:
        return _report_unheld(pr_number, branch, attribution)
    print(
        f"pr-ownership: PR #{pr_number} branch {branch!r} IS checked out — "
        f"{len(holders)} worktree(s). Do not start on it without settling "
        "ownership with whoever holds it.",
        file=sys.stderr,
    )
    for holder in holders:
        print(f"  {describe(holder, write_age(holder.path, now), LIVE_MTIME_SECONDS)}", file=sys.stderr)
    for line in _attribution_lines(attribution):
        print(line, file=sys.stderr)
    print(
        "  `git worktree add` would refuse this branch anyway; this is the "
        "same fact, before you spend the work.",
        file=sys.stderr,
    )
    return 2


def _unmeasurable_worktree(holder: Worktree, newest: Newest) -> str:
    """The refusal for a holder whose newest write cannot be established.

    Names the path and the cause, because the two cases call for different
    actions: a registered-but-gone path is a stale registry entry
    (`git worktree prune`), anything else is a live tree this process cannot
    read. Either way its idleness is UNKNOWN, and unknown is never idle.
    """
    state = "is registered but GONE" if newest.missing else "cannot be measured"
    hint = " `git worktree prune` clears a stale entry." if newest.missing else ""
    return (
        f"worktree {holder.path} {state} ({newest.error}), so whether it is "
        f"idle is UNKNOWN — refusing takeover rather than reading an "
        f"unmeasured tree as either fresh or old.{hint}"
    )


def worktree_age_or_refusal(holders: list[Worktree], now: float) -> float | str | None:
    """Age of the freshest write under any local holder, or why it is unknown.

    ``None`` when no worktree holds the branch — Rule 7 then gates on the
    commit-date signal alone. Measured with the bounded file walk, not the
    root's own mtime: a directory's mtime does not move when an EXISTING file
    in it is edited, so a root-only stat reads an active editor as idle.
    """
    youngest: float | None = None
    for holder in holders:
        newest = newest_mtime_epoch(holder.path)
        if newest.epoch is None:
            return _unmeasurable_worktree(holder, newest)
        seconds = max(0.0, now - newest.epoch)
        youngest = seconds if youngest is None else min(youngest, seconds)
    return youngest


def _run_idle_takeover_check(head: Head, holders: list[Worktree], now: float) -> int:
    worktree_age = worktree_age_or_refusal(holders, now)
    if isinstance(worktree_age, str):
        print(f"pr-ownership: {worktree_age}", file=sys.stderr)
        return 2
    commit_age = now - committer_date_epoch(head)
    allowed, reason = direct_takeover_verdict(commit_age, worktree_age)
    stream = sys.stdout if allowed else sys.stderr
    print(f"pr-ownership: {reason}", file=stream)
    return 0 if allowed else 2


def _run_takeover_mode(
    args: argparse.Namespace, head: Head, holders: list[Worktree], now: float, attribution: Attribution
) -> int:
    """Dispatch either takeover check, after the OWN short-circuit.

    OWN means THIS session pushed the current head: every idleness clock is
    then this session's own echo, not evidence of a peer (the clock
    measures FOREIGN activity ONLY). Running a clock anyway makes
    a session stand down on its own work — QTP #8704, ten review rounds. So
    OWN answers "already yours, act on it" (exit 0) before either clock runs.
    UNKNOWN is deliberately NOT short-circuited: it fails toward FOREIGN and
    the clocks decide — but its reason (an absent or UNREADABLE push record)
    is printed first, so a takeover verdict never hides the read failure.
    """
    if not attribution.clock_measures_foreign_activity:
        print(
            f"pr-ownership: PR #{args.pr} is ALREADY YOURS — {attribution.reason} "
            "The idleness clock would only measure your own push; act on it.",
        )
        return 0
    for line in _attribution_lines(attribution):
        print(f"pr-ownership:{line}", file=sys.stderr)
    if args.idle_takeover_check:
        return _run_idle_takeover_check(head, holders, now)
    allowed, reason = takeover_verdict(
        args.pr, args.repo, holders, now, accept_remote_blindspot=args.accept_remote_blindspot
    )
    print(f"pr-ownership: {reason}", file=sys.stdout if allowed else sys.stderr)
    return 0 if allowed else 2


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Is anyone WORKING this PR? Complements `pr-writer-lease status`."
    )
    parser.add_argument("pr", type=int, help="PR number")
    parser.add_argument("--repo", default="", help="owner/name (default: current)")
    parser.add_argument("--json", action="store_true", dest="as_json", help="machine-readable output")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--nudge", action="store_true", help="post a dated claim-or-yield comment")
    mode.add_argument(
        "--takeover-check", action="store_true", dest="takeover_check",
        help="has a nudge expired with no reply, no push and no worktree write?",
    )
    mode.add_argument(
        "--idle-takeover-check", action="store_true", dest="idle_takeover_check",
        help="PR Merge Discipline Rule 7 direct clock: commit age AND worktree age both > 1h, no asking",
    )
    parser.add_argument("--minutes", type=int, default=DEFAULT_NUDGE_MINUTES, help="grace period for --nudge")
    parser.add_argument("--by", default="", help="who is asking (recorded in the marker)")
    parser.add_argument(
        "--accept-remote-blindspot", action="store_true", dest="accept_remote_blindspot",
        help="allow --takeover-check when no local worktree holds the branch",
    )
    return parser


def _json_report(
    pr_number: int, branch: str, holders: list[Worktree], now: float, attribution: Attribution, head_repo: str = ""
) -> int:
    print(
        json.dumps(
            {
                "pr": pr_number,
                "branch": branch,
                "head_repo": head_repo,
                "checked_out": bool(holders),
                "last_push": {
                    "state": attribution.state,
                    "reason": attribution.reason,
                    "session_id": attribution.session_id,
                    "clock_measures_foreign_activity": attribution.clock_measures_foreign_activity,
                },
                "worktrees": [json_worktree(w, write_age(w.path, now)) for w in holders],
            }
        )
    )
    return 2 if holders else 0


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.minutes <= 0:
        parser.error(f"--minutes must be positive; got {args.minutes}.")
    try:
        pr_head = pr_head_ref(args.pr, args.repo)
        branch = pr_head.branch
        holders = local_worktrees_for_branch(branch)
        now = time.time()
        attribution = attribute(
            repo=head_repo_identity(pr_head.repo), branch=branch, head_sha=pr_head.sha
        )

        if args.nudge:
            post_nudge(args.pr, args.repo, args.minutes, args.by)
            return 0
        if args.idle_takeover_check or args.takeover_check:
            return _run_takeover_mode(args, pr_head, holders, now, attribution)
        if args.as_json:
            return _json_report(args.pr, branch, holders, now, attribution, pr_head.repo)
        return report(args.pr, branch, holders, now, attribution)
    except OwnershipError as exc:
        print(f"pr-ownership: FAILED — {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
