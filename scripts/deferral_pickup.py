#!/usr/bin/env python3
"""Answer "may I WORK this deferred-MEDIUM tracker?" — issue #7090.

Ported from the reference consumer repository; ``#NNNN`` numbers here are that
repository's issues and PRs. The ``gh`` payload readers live in
``deferral_pickup_payload.py``.

``check_deferral_duplicate`` answers a DIFFERENT question by default: "may I FILE a
tracker for this deferral?" Its exit 2 means an OPEN tracker already cites this
``(parent PR, Source SHA)``. Asked before WORKING a filed finding, it named the
caller's own assignment as the duplicate (measured 2026-08-20 on #7047 and #7058),
and a guard whose correct usage is "override it" teaches that refusals are advisory.

So the pickup question gets its own answer here, by ``check_deferral_duplicate.py
--resolving`` or by this file's own command line (:func:`main`)::

    python3 scripts/deferral_pickup.py --resolving <tracker> --pr <parent> --head <sha> [--seal-pr <follow-up PR>]

* the NAMED tracker is excluded from the duplicate set — an issue is not a
  duplicate of itself;
* a SECOND tracker citing the same ``(parent, Source SHA)`` is still a refusal.
  That is the #6019 collision, and excluding the self-match is what makes it
  VISIBLE instead of drowned out by the tautology;
* and the question actually asked — is anyone else LIVE on this? — is answered
  from ownership signals: a GitHub assignee, an OPEN PR referencing the issue,
  or an unexpired local pickup claim.

**This is a DETECTOR, not a mutex.** ``deferral_claim`` has a 6h TTL and a token its
holder must present, and a pickup session outlives both, so pickup READS the claim and
never takes it: running this check can never block the next legitimate FILING. Mutual
exclusion between two pickers rests on the durable GitHub signals (assignee, open PR).

**Theme trackers (theme-medium-trackers PR 3).** A theme tracker holds one section per parent, so the
pickup keys on the SECTION: the named tracker must hold a COUNTED section (before its seal) for this
``(parent, Source SHA)``; a section already ticked done is not workable; an open PR owns this section when
it references the tracker and its ``Sections:`` line names this parent (or it names no sections at all,
which may be any of them); and the issue's assignee is not read, because one assignee cannot own one
section among several. ``--seal-pr <follow-up PR>`` SEALS the tracker on a workable pickup only when that PR's
``Sections:`` line names every open section (it closes the tracker): it posts ``**Sealed by:** #<PR>`` unless a
seal is already there, and reads it back. A partial is answered workable and NOT sealed
(``_deferral_pickup_partial``, hstack#5594). A sealed sibling of the theme never holds the seal: trackers seal in
any order (founders' decision, 2026-12-22, hstack#5728). A per-parent tracker is answered exactly as before.

Exit codes match the filing mode so a caller cannot confuse them:

* ``0`` — nobody else owns this tracker; go ahead and work it.
* ``2`` — someone else owns it (assignee / open PR / live claim), it is not
  OPEN, or a second tracker covers the same deferral. Stand down.
* ``1`` — the question could not be answered (``gh`` failed, unparseable JSON,
  the named issue is not the tracker for this ``(parent, SHA)``). Fail CLOSED.
* ``75`` — the same, and the cause is a spent GitHub quota: ask again later.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deferral_claim
import deferral_tracker_listing as listing  # the ONE gh boundary
import deferral_tracker_match as match  # the shared tracker model
from _deferral_pickup_partial import (
    fold_destinations,
    partial_follow_up,
    report_unsealed,
)
from _deferral_theme_close import declared_sections, render_seal
from _deferral_theme_sections import ThemeSectionError
from deferral_pickup_payload import (  # noqa: F401 — re-exported API
    _OPEN_PR_LIMIT,
    PickupCheckError,
    _assignee_logins,
    _decode_gh_json,
    _parse_pr_rows,
    _require_str,
    as_tracker_issue,
    fetch_tracker,
)


@dataclass(frozen=True)
class OwnershipSignal:
    """One reason another session may already own this pickup."""

    #: ``assignee`` | ``open-pr`` | ``claim`` | ``sibling-tracker``
    kind: str
    detail: str


def assert_tracker_covers_deferral(
    issue: match.TrackerIssue, *, parent_pr: int, head: str, repo: str = ""
) -> None:
    """Refuse unless the named issue really is THIS deferral's tracker.

    Without this the pickup mode would answer a question about whatever issue number happened to be typed — and a
    mistyped ``--resolving`` would come back green ("nobody owns #1234") while the real tracker sat assigned to someone
    else. The same fail-closed reasoning as ``_validate_head``: an argument that cannot be confirmed is not permission.

    Re-stamped trackers are covered: ``parse_source_shas`` returns EVERY stamp
    in the body, including the old one quoted in a re-stamp note. A theme
    tracker is covered only by a COUNTED section of this (parent, SHA).
    """
    if issue.theme is not None:
        if not match.theme_section_matches(issue.theme, parent_pr, head):
            counted = ", ".join(f"#{s.parent}@{s.source_sha[:8]}" for s in issue.theme.counted) or "none"
            raise PickupCheckError(
                f"theme tracker #{issue.number} has no counted section for parent #{parent_pr} at {head} "
                f"(counted sections: {counted}; sealed by "
                f"{'#' + str(issue.theme.sealed_by) if issue.theme.sealed_by else 'nobody'}). "
                "A section posted after the seal does not count: its deferral is on a newer tracker."
            )
        return
    if not match.references_parent(issue, parent_pr, repo):
        raise PickupCheckError(
            f"issue #{issue.number} does not reference parent PR #{parent_pr} "
            "in its title or body, so it is not the tracker for this deferral. "
            "Pass the --pr the tracker actually cites."
        )
    stamps = match.parse_source_shas(issue.body)
    if not any(match.shas_match(stamp, head) for stamp in stamps):
        raise PickupCheckError(
            f"issue #{issue.number} carries no `**Source SHA:**` stamp matching "
            f"{head} (found {stamps or 'none'}), so it is not the tracker for "
            "this deferral. Pass the --head the tracker actually stamps."
        )


def section_done_refusal(issue: match.TrackerIssue, parent_pr: int) -> str | None:
    """A theme tracker's section already ticked done by a merged follow-up is not workable."""
    if issue.theme is None or parent_pr not in issue.theme.done:
        return None
    return (
        f"the section of parent #{parent_pr} on theme tracker #{issue.number} is already ticked done by a "
        "merged follow-up's `**Sections done by:**` comment. Do not re-do it."
    )


def state_refusal(tracker: dict[str, object], issue_number: int) -> str | None:
    """A message when the tracker's state forbids working it, else None."""
    state = str(tracker.get("state") or "").upper()
    if state == "OPEN":
        return None
    return (
        f"#{issue_number} is {state or 'UNKNOWN'}, not OPEN. A closed tracker is "
        "a RESOLVED one: the fix already landed. Do not re-do it — if the "
        "finding is genuinely still live, say so on the issue; a live finding "
        "needs a NEW review round on a NEW head (reopening is refused "
        "fleet-wide, hstack#1908)."
    )


def assignee_signal(
    tracker: dict[str, object], issue_number: int
) -> OwnershipSignal | None:
    """An assigned tracker has a named owner — that IS the stand-down signal."""
    # NOT ``or []``: a FALSY malformed container ({}, "", 0, false) would become a valid empty list BEFORE the shape
    # check could see it, and still answer "OK — yours to work" (#7183).
    # OPERATOR RULING 2026-08-21 (#7183, Option A): a present-but-``null`` field REFUSES, exactly like an absent one.
    # ``gh`` returns ``[]`` for an empty list and never ``null``, so ``null`` is a schema shift: a false OK costs a
    # DUPLICATED PR (the #6005 -> #6007/#6009 waste), a false refusal one manual re-check.
    named = _assignee_logins(tracker, issue_number)
    if not named:
        return None
    return OwnershipSignal(
        "assignee",
        f"#{issue_number} is assigned to {', '.join(sorted(named))}",
    )


def owns_section(body: str, section_parent: int | None) -> bool:
    """Whether a PR referencing the tracker owns the section of ``section_parent`` (``None``: per-parent).

    A PR naming no ``Sections:`` may be working any section, so it counts. An unreadable line raises
    ``ThemeSectionError``: the caller names the PR and the tracker, so the refusal can be diagnosed.
    """
    if section_parent is None:
        return True
    declared = declared_sections(body)
    return declared is None or section_parent in declared


def _competitor_owns(repo: str, number: int, issue_number: int, body: str, section_parent: int | None) -> bool:
    """:func:`owns_section` for open PR ``number``; an unreadable ``Sections:`` line is a refusal naming it."""
    try:
        return owns_section(body, section_parent)
    except ThemeSectionError as exc:
        raise PickupCheckError(
            f"open PR {repo}#{number} references tracker #{issue_number} but its `Sections:` line is "
            f"unreadable, so whether it owns parent #{section_parent}'s section is unknown: {exc}"
        ) from exc


def open_prs_referencing(
    repo: str, issue_number: int, *, section_parent: int | None = None
) -> list[tuple[int, str]]:
    """OPEN PRs whose title or body names ``repo``'s issue ``issue_number`` (any spelling).

    For a theme tracker ``section_parent`` keeps only the PRs that own that parent's section.

    Enumerated and matched locally rather than handed to GitHub's ``--search``
    index: that index lags by minutes, and a race guard that reads a stale
    index reports "nobody is on it" precisely while somebody just started.
    """
    raw = listing.run_gh([
        "pr", "list", "--repo", repo, "--state", "open",
        "--json", "number,title,body", "--limit", str(_OPEN_PR_LIMIT),
    ])
    rows = _parse_pr_rows(raw, repo)
    found: list[tuple[int, str]] = []
    for index, row in enumerate(rows):
        number = row.get("number")
        # ``bool`` is an ``int`` subclass, so a JSON ``true`` would have slipped
        # through an isinstance check and then compared as 1.
        if not isinstance(number, int) or isinstance(number, bool):
            raise PickupCheckError(
                f"open-PR row {index} for {repo} has a non-integer 'number' "
                f"({number!r}) — skipping it would drop a PR that may be the "
                "very one already working this issue."
            )
        where = f"open-PR row {index} for {repo}"
        title = _require_str(row, "title", where)
        body = _require_str(row, "body", where)
        named = match.references(title, issue_number, repo) or match.references(body, issue_number, repo)
        if named and _competitor_owns(repo, number, issue_number, body, section_parent):
            found.append((number, title))
    return found


def claim_signal(repo: str, parent_pr: int, head: str) -> OwnershipSignal | None:
    """A live FILING claim means a session is mid-pickup on this deferral."""
    holder = deferral_claim.live_holder(repo, parent_pr, head)
    if holder is None:
        return None
    return OwnershipSignal("claim", holder)


def sibling_tracker_signals(
    *, repo: str, issue_number: int, parent_pr: int, head: str, folded_to: frozenset[int] = frozenset()
) -> list[OwnershipSignal]:
    """OTHER open trackers citing the same deferral — the #6019 collision.

    The named tracker is excluded because it is the assignment. Everything else
    that cites this ``(parent, Source SHA)`` is a genuine duplicate, and this is
    the only mode in which it is visible: in the filing mode the self-match
    dominates the report. ``folded_to`` are the verified destinations of the
    sealing fold ledger PR (``fold_destinations``, hstack#5740).
    """
    duplicates = match.find_duplicates(
        issues=listing.open_trackers(repo), parent_pr=parent_pr, head_sha=head, repo=repo
    )
    return [
        OwnershipSignal(
            "sibling-tracker",
            f"#{issue.number} ({issue.title}) also tracks this deferral",
        )
        for issue in duplicates
        if issue.number != issue_number and issue.number not in folded_to
    ]


def gather_signals(
    *, repo: str, issue_number: int, parent_pr: int, head: str,
    tracker: dict[str, object], theme: bool = False, seal_pr: int = 0, folded_to: frozenset[int] = frozenset(),
) -> list[OwnershipSignal]:
    """Every reason to stand down, in the order they are cheapest to act on (a theme tracker: per section)."""
    signals: list[OwnershipSignal] = []
    assigned = None if theme else assignee_signal(tracker, issue_number)
    if assigned is not None:
        signals.append(assigned)
    signals.extend(
        OwnershipSignal("open-pr", f"PR #{number} ({title}) references #{issue_number}")
        for number, title in open_prs_referencing(
            repo, issue_number, section_parent=parent_pr if theme else None
        )
        if not (theme and number == seal_pr)  # the caller's own follow-up is not a competing owner
    )
    claimed = claim_signal(repo, parent_pr, head)
    if claimed is not None:
        signals.append(claimed)
    signals.extend(
        sibling_tracker_signals(
            repo=repo, issue_number=issue_number, parent_pr=parent_pr, head=head, folded_to=folded_to
        )
    )
    return signals


def _report_owned(signals: list[OwnershipSignal], issue_number: int, parent_pr: int, head: str) -> int:
    """Stand down, naming every live owner signal."""
    print(
        f"deferral_pickup: OWNED — #{issue_number} (the deferral of PR "
        f"#{parent_pr} at {head}) already has a live owner: "
        + "; ".join(f"[{s.kind}] {s.detail}" for s in signals)
        + ". Stand down, or coordinate with the owner before starting.",
        file=sys.stderr,
    )
    return 2


def seal_theme_tracker(repo: str, issue_number: int, follow_up: int) -> int:
    """Seal theme tracker ``issue_number`` for follow-up PR ``follow_up``; the sealing PR, read back.

    Idempotent: an existing seal (this PR's or an earlier one's) is kept, never doubled, because only the
    FIRST seal counts. The post is read back, so a seal that did not land is a refusal, not a green.
    """
    sealed = listing.theme_state(repo, issue_number).sealed_by
    if sealed is not None:
        return sealed
    listing.run_gh(["issue", "comment", str(issue_number), "--repo", repo, "--body", render_seal(follow_up)])
    sealed = listing.theme_state(repo, issue_number).sealed_by
    if sealed is None:
        raise PickupCheckError(f"posted the seal for #{follow_up} on theme tracker #{issue_number}, "
                               "but its comments still read unsealed; refusing to report it sealed")
    return sealed


def _pickup_refusal(tracker: dict[str, object], issue: match.TrackerIssue, parent_pr: int) -> str | None:
    return state_refusal(tracker, issue.number) or section_done_refusal(issue, parent_pr)


def check_pickup(*, repo: str, issue_number: int, parent_pr: int, head: str, seal_pr: int = 0) -> int:
    """The pickup decision. See the module docstring for the exit codes."""
    tracker = fetch_tracker(repo, issue_number)
    issue = listing.with_theme_state(repo, as_tracker_issue(tracker, issue_number))
    assert_tracker_covers_deferral(issue, parent_pr=parent_pr, head=head, repo=repo)
    listing.require_recorded_in_full(repo, issue, parent_pr, head, sealing=bool(seal_pr))
    if seal_pr and issue.theme is None:
        raise PickupCheckError(f"--seal-pr seals a THEME tracker; #{issue_number} is a per-parent tracker")

    refusal = _pickup_refusal(tracker, issue, parent_pr)
    if refusal is not None:
        print(f"deferral_pickup: NOT WORKABLE — {refusal}", file=sys.stderr)
        return 2

    folded_to = (fold_destinations(repo, issue.theme, seal_pr, parent_pr, head)
                 if seal_pr and issue.theme is not None else frozenset())
    signals = gather_signals(
        repo=repo, issue_number=issue_number, parent_pr=parent_pr, head=head,
        tracker=tracker, theme=issue.theme is not None, seal_pr=seal_pr, folded_to=folded_to,
    )
    if signals:
        return _report_owned(signals, issue_number, parent_pr, head)
    if issue.theme is not None:
        return _report_theme_ok(repo, issue_number, parent_pr, head, seal_pr)

    print(
        f"deferral_pickup: OK — #{issue_number} tracks the deferral of PR "
        f"#{parent_pr} at {head}, is OPEN, has no assignee, no open PR "
        "references it and no session holds its pickup claim. It is yours to "
        "work. This is a DETECTOR, not a mutex: assign yourself the issue so "
        "the next session sees the same answer you just got."
    )
    return 0


def _report_theme_ok(repo: str, issue_number: int, parent_pr: int, head: str, seal_pr: int) -> int:
    """The theme pickup's green: sealed for ``seal_pr`` when it closes the tracker, else NOT sealed (a partial)."""
    where = f"theme tracker #{issue_number} (the section of PR #{parent_pr} at {head})"
    state = listing.theme_state(repo, issue_number) if seal_pr else None
    partial = partial_follow_up(repo, state, seal_pr) if state is not None else None
    if state is None or partial is not None:
        return report_unsealed(where, partial)
    sealed = seal_theme_tracker(repo, issue_number, seal_pr)
    print(f"deferral_pickup: OK — {where} is yours to work; the tracker is sealed by #{sealed}. Name the parents "
          "you fix on a `Sections: #<parent>, ...` line of your PR body.")
    return 0


def main(argv: list[str] | None = None) -> int:
    """This file's command line: the pickup mode of ``check_deferral_duplicate.py``, which owns checks and exits.

    ``--issue`` is ``--resolving``. A tracker number of 0 is refused here: the check would read it as "may I FILE?".
    """
    import check_deferral_duplicate as check  # here, because the check imports this module for ``--resolving``

    parser = argparse.ArgumentParser(description="May I WORK this deferred-MEDIUM tracker (and seal a theme one)?")
    parser.add_argument("--resolving", "--issue", type=int, required=True, help="the tracker's issue number")
    parser.add_argument("--pr", type=int, required=True, help="the parent PR the deferral came from")
    parser.add_argument("--head", required=True, help="the **Source SHA:** the tracker records")
    parser.add_argument("--seal-pr", type=int, default=0, help="your follow-up PR: seals a theme tracker it closes")
    parser.add_argument("--repo", default="", help="owner/name (default: current)")
    args = parser.parse_args(argv)
    if args.resolving <= 0:
        print(f"deferral_pickup: FAILED — --resolving {args.resolving} is no issue number", file=sys.stderr)
        return 1
    return check.main([f"--resolving={args.resolving}", f"--pr={args.pr}", f"--head={args.head}",
                       f"--seal-pr={args.seal_pr}", f"--repo={args.repo}"])


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    import deferral_pickup  # by its real name: the check imports it, and one copy keeps one set of error classes

    raise SystemExit(deferral_pickup.main())
