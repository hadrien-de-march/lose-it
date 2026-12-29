#!/usr/bin/env python3
"""Refuse to file a SECOND deferred-MEDIUM tracking issue for one deferral.

Ported from the reference consumer repository; the ``#NNNN`` numbers below and
in the sibling modules are that repository's issues and PRs.

Why this exists (issue #6019). The repo coordinates PR *branches* with
``pr-writer-lease`` (owner PID + TTL + a pre-push guard), but nothing
coordinated who picks up a deferred MEDIUM. On 2026-08-02 the MEDIUM deferred
from #6005 was picked up twice, in parallel: issue #6007 → PR #6011 (merged)
and issue #6009 → PR #6010 (superseded). Both sessions did the correct thing;
both edited ``scripts/ci-janitor-sweeps.sh``; one session's work was thrown
away and the two PRs would have conflicted had the other landed first.

The duplicate was detectable at the cheapest possible moment: **both tracking
issues cited the same ``**Source SHA:**``** (``3bddf55146fc``). A Source SHA
identifies one review verdict on one parent head — the deferral it stamps is
therefore unique. Two OPEN trackers carrying the same parent and the same
Source SHA are always the same work item, whatever their titles say.

Titles are exactly why the existing upstream dedup did not catch it: the
hstack daemon files a deterministic ``Deferred MEDIUM findings from #<parent>``
title and is idempotent on it, but an agent session writes a human title that
summarises the finding (``Follow-up MEDIUMs from #6005: <summary>``). Two
sessions summarise differently, so a title-keyed search misses. This check is
keyed on the stamp instead, which neither session can vary.

**Two questions, two modes — do not confuse them (issue #7090).** This module
answers "may I FILE a tracker?" A caller about to RESOLVE an already-filed
deferred finding is asking something else, and pointing it at this mode was
tautological: the tracker necessarily exists — it IS the assignment — so the
check self-matched and named the agent's own issue back at it, teaching agents
to override a refusal. ``--resolving <issue>`` routes to ``deferral_pickup``,
which excludes the named tracker and reports live OWNERSHIP instead. The filing
behaviour below is unchanged.

The tool is split by responsibility: ``deferral_tracker_match.py`` (what a
tracker is), ``deferral_tracker_listing.py`` (``gh`` reads, fail-closed),
``deferral_duplicate_report.py`` (verdict messages) and this CLI.

Usage::

    # FILING: may I open a tracker for this deferral? The claim's owner token
    # defaults to the agent session id; keep it alive with --heartbeat
    # (hstack#6745). A plain long-lived shell may pass --owner-pid "$$".
    python3 scripts/check_deferral_duplicate.py --pr 6005 --head <full-sha>
    python3 scripts/check_deferral_duplicate.py --pr 6005 --head <full-sha> \
        --heartbeat --claim-token <token>

    # PICKUP: may I work the tracker I was assigned?
    python3 scripts/check_deferral_duplicate.py --pr 7046 --head <full-sha> \
        --resolving 7047

Exit codes (both modes share them, so a caller cannot misread one for the other):

* ``0`` — filing: no OPEN tracker stamps this parent, at this head or at an
  earlier round, so this is the FIRST deferral of it: safe to file. Pickup:
  nobody else owns the named tracker, go ahead and work it.
* ``2`` — filing: a duplicate exists; the issue number(s) are named on stderr.
  It comes in TWO shapes and both mean "do not file a second one". An OPEN
  tracker: comment on it, or stand down if another session is live on it. A
  CLOSED tracker: this deferral was already filed AND already resolved at this
  exact (parent, Source SHA), so the fix is on ``main`` — re-read it before
  deciding the finding is still live, and if it genuinely is, the answer is a
  NEW review round on a NEW head, never a second tracker on the same SHA.
  Pickup: someone else owns it (assignee, open PR, live claim), it is not
  OPEN, or a SECOND tracker covers the same deferral.
* ``3`` — filing: a RE-STAMP candidate exists. An OPEN tracker names this
  parent but cites an EARLIER round's Source SHA, so this is a REPEAT
  deferral on a PR that already has a tracker. Do NOT file a second one and
  do NOT stand down: RE-STAMP the existing tracker onto this head (operator
  ruling 2026-09-08 — a repeat medium-only round is handled by moving the
  stamp and appending a ``## Round <k>`` section, not by escalating). The
  candidates are named on stderr with the exact re-stamp recipe:
  ``scripts/deferral_restamp.py`` when the repository carries it, otherwise
  the ``gh issue edit`` / ``gh pr comment`` steps ``own-pr.md`` documents.
* ``1`` — the check could not be completed (``gh`` failed, unparseable JSON,
  bad arguments). Fail CLOSED: an unanswered question is not a green light.
* ``75`` — the same, and the cause is a spent GitHub quota: ask again later.

Why ``3`` is a code of its own and not ``2``: they prescribe OPPOSITE actions.
``2`` means "stand down — this exact (parent, Source SHA) is already someone's
work item". ``3`` means "ACT, on the tracker that already exists" — the work
is yours, only its bookkeeping has to move rather than be re-created. Before
this code existed the check answered ``0`` for an earlier-round tracker, and the
caller opened a SECOND one: the duplicate this module exists to prevent.

The sibling ``scripts/deferral_restamp.py`` also exits ``3``, for the MIRROR-IMAGE
reason: "this tracker is unusable, file fresh".
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deferral_claim
import deferral_claim_owner_cli as owner_cli  # the owner flags (hstack#6745)
import deferral_duplicate_report as report  # noqa: F401 — re-exported for callers and tests
import deferral_tracker_listing as listing  # the ONE gh boundary; tests patch it here
import gh_read_route
from deferral_duplicate_report import (
    report_claimed,
    report_closed_duplicates,
    report_duplicates,
    report_mention_only,
    report_ok,
    report_restamp_candidates,
)
from deferral_tracker_listing import (  # noqa: F401 — re-exported API
    parent_head_note,
    require_head_is_the_pr_head,
    resolve_repo,
    run_gh,
)
from deferral_tracker_match import (  # noqa: F401 — re-exported API
    _TRACKER_LABEL,
    DuplicateCheckError,
    TrackerIssue,
    declares_parent,
    find_duplicates,
    find_mention_only_trackers,
    find_restamp_candidates,
    parse_source_shas,
    references_parent,
    shas_match,
)
from gh_quota_deferral import SPENT_EXIT, is_spent

_SHA_RE = re.compile(r"\A[0-9a-fA-F]{40}\Z")


class Lookup(NamedTuple):
    """Everything ONE read of the tracker backlog says about a (parent, head)."""

    trackers: list[TrackerIssue]
    duplicates: list[TrackerIssue]
    resolved: list[TrackerIssue]
    candidates: list[TrackerIssue]


def _validate_head(head: str) -> str:
    """The head SHA, or raise. Length alone is not validation.

    ``zzzzzzz`` is seven characters and not a commit; it used to reach the
    lookup, match nothing, and return the green "safe to file" result — a
    typo'd SHA silently becoming permission to file a duplicate (#6059).
    """
    stripped = head.strip()
    if not _SHA_RE.match(stripped):
        raise DuplicateCheckError(
            f"--head {head!r} is not a full commit SHA (expected 40 hex "
            "characters); pass the full head SHA the deferral stamps. An "
            "abbreviation cannot key a claim — two spellings of one commit "
            "would take two different claims and both sessions would proceed."
        )
    return stripped.lower()


_DESCRIPTION = (
    "Refuse to file a second deferred-MEDIUM tracking issue for a (parent PR, "
    "Source SHA) that a tracker — OPEN, or CLOSED and therefore already "
    "resolved — already covers, and route a REPEAT round to the tracker the "
    "first round opened (exit 3) instead of letting it file a second one. With "
    "--resolving, answer the DIFFERENT question 'may I WORK this existing "
    "tracker?' instead."
)

_EPILOG = (
    "exit codes:\n"
    "  0  safe to file — no OPEN tracker names this parent (filing), "
    "or nobody else owns the named tracker (--resolving).\n"
    "  1  the check could not be completed (gh failed, unparseable "
    "JSON, bad arguments). Fail CLOSED.\n"
    "  75 the same, because a GitHub quota is spent: ask again later.\n"
    "  2  STAND DOWN — a tracker already cites this exact "
    "(parent, Source SHA), or another session owns it. If that "
    "tracker is CLOSED the deferral was already RESOLVED: read its "
    "resolving PR, and open a NEW review round on a NEW head rather "
    "than a second tracker on this SHA.\n"
    "  3  RE-STAMP — an OPEN tracker names this parent but cites an "
    "EARLIER round's Source SHA. Do not file, and do not stand down: "
    "move its stamp to this head and append this round's findings, "
    "following the recipe printed on stderr.\n"
)

#: (flag, argparse keyword arguments) for every option, in help order.
_OPTIONS: tuple[tuple[str, dict[str, object]], ...] = (
    ("--pr", {"type": int, "required": True, "help": "parent PR number"}),
    ("--resolving", {
        "type": int, "default": 0,
        "help": "PICKUP mode: the tracker issue number you were assigned. Answers 'may I "
        "work this?' — the named issue is excluded from the duplicate set (it is the "
        "assignment, not a duplicate of itself) and live ownership is reported instead. "
        "Without it, the FILING question ('may I open a tracker?') is answered, unchanged.",
    }),
    ("--seal-pr", {"type": int, "default": 0, "help": "PICKUP of a THEME tracker: your follow-up PR; seals the "
                   "tracker (`**Sealed by:** #<it>`) only when its Sections: names every open section"}),
    ("--head", {"required": True, "help": "the parent's current head; with --resolving, the tracker's **Source SHA:**"}),
    ("--repo", {"default": "", "help": "owner/name (default: current)"}),
    *owner_cli.OWNER_OPTIONS,
    ("--release", {
        "action": "store_true",
        "help": "drop this pickup's claim (after the tracker exists, or on abort)",
    }),
    ("--claim-token", {
        "default": "",
        "help": "the token `acquire` printed; required with --release so a stalled "
        "session cannot delete the claim that superseded it",
    }),
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=_DESCRIPTION,
        epilog=_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    for flag, options in _OPTIONS:
        parser.add_argument(flag, **options)
    return parser


def _lookup(repo: str, parent_pr: int, head: str) -> Lookup:
    """ONE read of the backlog, answering the three filing questions in order.

    One ``open_trackers`` call reused by both OPEN verdicts: a second call would
    be a second point in time, and the two questions could disagree. The CLOSED
    population answers the duplicate question ONLY — a closed tracker is not
    re-stampable (its round is over) and owns nothing.
    """
    trackers = listing.open_trackers(repo)
    duplicates = find_duplicates(issues=trackers, parent_pr=parent_pr, head_sha=head, repo=repo)
    resolved: list[TrackerIssue] = []
    if not duplicates:
        closed = listing.closed_trackers(repo, parent_pr=parent_pr)
        resolved = find_duplicates(issues=closed, parent_pr=parent_pr, head_sha=head, repo=repo)
    candidates: list[TrackerIssue] = []
    if not duplicates and not resolved:
        candidates = find_restamp_candidates(issues=trackers, parent_pr=parent_pr, head_sha=head, repo=repo)
    return Lookup(trackers, duplicates, resolved, candidates)


def _conclude(repo: str, parent_pr: int, head: str, token: str, found: Lookup) -> int:
    """Report the verdict; every path that does not go on to FILE gives the claim back.

    Holding the claim after deciding not to file would block the next legitimate
    pickup for the full TTL.
    """
    refusal = (
        (found.duplicates, lambda: report_duplicates(found.duplicates, parent_pr, head)),
        (found.resolved, lambda: report_closed_duplicates(found.resolved, parent_pr, head)),
        (found.candidates, lambda: report_restamp_candidates(found.candidates, parent_pr, head, repo)),
    )
    for issues, render in refusal:
        if issues:
            deferral_claim.release(repo, parent_pr, head, token)
            return render()
    mention_only = find_mention_only_trackers(
        issues=found.trackers, parent_pr=parent_pr, head_sha=head, repo=repo
    )
    report_mention_only(mention_only, parent_pr)
    return report_ok(repo, parent_pr, head, token)


def _check(
    repo: str, parent_pr: int, head: str, owner_pid: int | None = None, owner: dict[str, object] | None = None
) -> int:
    """The decision itself, once arguments are known good.

    ORDER IS THE POINT: claim FIRST, then look up. Querying GitHub before
    acquiring puts the read outside the critical section: session B can start
    the lookup before A files, receive the empty result AFTER A has filed and
    released, then acquire the now-free claim and report OK. Both file (#6059).
    Holding the claim across the lookup means B cannot acquire while A is
    filing, and once A releases, B's lookup is FRESH and sees A's tracker.
    """
    owner = dict(owner or {}, **({"owner_pid": owner_pid} if owner_pid is not None else {}))
    claimed, detail = owner_cli.acquire_filing_claim(deferral_claim, repo, parent_pr, head, owner)
    if not claimed:
        return report_claimed(parent_pr, head, detail)
    try:
        found = _lookup(repo, parent_pr, head)
    except BaseException:
        deferral_claim.release(repo, parent_pr, head, detail)
        raise
    return _conclude(repo, parent_pr, head, detail, found)


def _check_pickup(repo: str, parent_pr: int, head: str, issue_number: int, seal_pr: int = 0) -> int:
    """Delegate the PICKUP question to ``deferral_pickup``.

    Imported HERE so that loading this CLI never pulls the pickup module in on
    the filing path; ``deferral_pickup`` depends on the match and listing
    modules, not on this one, so there is no cycle either way.
    """
    import deferral_pickup  # only the --resolving path needs it

    return deferral_pickup.check_pickup(
        repo=repo, issue_number=issue_number, parent_pr=parent_pr, head=head, seal_pr=seal_pr
    )


def validate_arguments(args: argparse.Namespace) -> str:
    """EVERY command-line shape check, in ONE place, before any network I/O.

    Returns the canonical head SHA. The boundary kept moving in the reference
    consumer (#7432, #7435): each check placed after network I/O produced an
    error blaming the repository for the caller's typo. So the RULE is
    structural — validation is this function, I/O begins after it returns, and
    a test asserts every malformed command line is rejected with ``run_gh``
    patched to explode.
    """
    head = _validate_head(args.head)
    if args.resolving and args.release:
        raise DuplicateCheckError(
            "--resolving and --release answer different questions and "
            "cannot be combined: --release drops a FILING claim this "
            "session took, and pickup mode never takes one."
        )
    if args.release and not args.claim_token:
        raise DuplicateCheckError(
            "--release needs --claim-token (the token acquire printed). "
            "Releasing without proving ownership can delete the claim of "
            "the session that superseded yours."
        )
    if args.seal_pr and (args.seal_pr < 0 or not args.resolving):
        raise DuplicateCheckError("--seal-pr takes a positive follow-up PR number, and only with --resolving")
    owner_cli.validate_owner_arguments(args, deferral_claim)
    return head


def _release(repo: str, parent_pr: int, head: str, token: str) -> int:
    """Drop OUR claim at ``head`` — which need not be the PR's current head any more.

    Dispatched BEFORE the current-head probe, so a claim taken at head A stays
    releasable after the parent moves to B. A phantom SHA, which the probe used
    to catch, is refused here: no LIVE claim at the key means nothing to release.
    """
    if deferral_claim.live_holder(repo, parent_pr, head) is None:
        print(
            f"check_deferral_duplicate: NOTHING TO RELEASE — no live claim is held on "
            f"#{parent_pr} at {head} (already released, expired, or not the SHA the claim "
            "was taken at: use the exact --head the acquiring run printed).",
            file=sys.stderr,
        )
        return 1
    if not deferral_claim.release(repo, parent_pr, head, token):
        print(
            f"check_deferral_duplicate: NOT YOURS — the claim on #{parent_pr} "
            f"at {head} is held by another session (your token no longer "
            "matches; yours most likely expired and was taken over). "
            "Leaving it alone.",
            file=sys.stderr,
        )
        return 2
    print(f"check_deferral_duplicate: released claim on #{parent_pr} at {head}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        # ONE block, and nothing below it may validate the command line.
        head = validate_arguments(args)
        gh_read_route.enable("check_deferral_duplicate")  # before the first GitHub call
        repo = args.repo.strip() or listing.resolve_repo()
        # A release answers for the head the claim was TAKEN at, which the
        # parent may since have left; `_release` refuses a key holding no claim.
        if args.release:
            return _release(repo, args.pr, head, args.claim_token)
        if args.heartbeat:
            return owner_cli.run_heartbeat(deferral_claim, repo, args, head)
        # A pickup keys on the SHA its tracker records, also when the parent moved on or merged: check_pickup
        # refuses any other. Filing keys on the CURRENT head.
        if args.resolving:
            if not args.seal_pr and (note := parent_head_note(repo, args.pr, head)):
                print(f"check_deferral_duplicate: INFO — {note}; the pickup keys on {head}.", file=sys.stderr)
            return _check_pickup(repo, args.pr, head, args.resolving, *((args.seal_pr,) if args.seal_pr else ()))
        require_head_is_the_pr_head(repo, args.pr, head)
        return _check(repo, args.pr, head, owner=owner_cli.filing_owner(args, deferral_claim))
    except (DuplicateCheckError, deferral_claim.ClaimStoreError, gh_read_route.GhRouteError) as exc:
        print(f"check_deferral_duplicate: FAILED — {exc}", file=sys.stderr)
        return SPENT_EXIT if is_spent(exc) else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    # Re-enter through the module's REAL name: running this file binds it as ``__main__``, and a sibling
    # importing ``check_deferral_duplicate`` would load a SECOND copy whose exception class slips past
    # ``main``'s ``except`` (#7124). The real-name ``main`` keeps every raise and catch on one class object.
    import check_deferral_duplicate  # see above

    raise SystemExit(check_deferral_duplicate.main())
