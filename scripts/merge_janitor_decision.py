#!/usr/bin/env python3
"""The merge janitor's decision table: one open PR's facts in, one decision out.

WHY THIS EXISTS
===============

A merge janitor walks every open PR on a schedule and merges the ones the
gates already call mergeable. When its decision is spread across a driver
loop, a PR can fall through without a reason: it gets "refused" with the
cause dropped, or skipped by a branch nobody logged. Then the operator has
to ask why a review-green PR is sitting unmerged. This module makes the
decision a PURE function of the facts:

* **deterministic**: the same :class:`PrFacts` always yield the same
  :class:`Decision`. There is no clock read, no I/O and no environment read.
  The one time-dependent fact, how long the required check has been queued,
  is an INPUT.
* **total**: every combination of facts produces exactly one decision with a
  non-empty reason. There is no "skip". An unrecognised value is an
  ``error`` naming the value, never a silent fall-through.

The driver gathers the facts, calls :func:`decide`, performs the decision's
``prepare`` step (re-stamp or file the deferral) and ``action``, and logs one
record per PR per tick. Gathering and acting stay consumer-specific: which
classifier, which merge wrapper, which deferral scripts. The TABLE is shared.

THE TABLE (first matching row wins; the order is part of the contract)
======================================================================

====  =====================================================  ===========  ==========
row   condition                                              prepare      action
====  =====================================================  ===========  ==========
 1    PR is MERGED or CLOSED                                 none         settled
 2    PR state is not OPEN/MERGED/CLOSED                     none         error
 3    head SHA unreadable                                    none         error
 4    review classifier unreadable                           none         error
 5    draft                                                  none         wait
 6    mergeStateStatus DIRTY, or review ``dirty_no_runs``    none         conflicted
 7    mergeStateStatus UNKNOWN (GitHub still computing)      none         wait
 8    mergeStateStatus not a known GitHub value (empty,      none         error
      unread, a typo, or a value added after this table)
 9    review HIGH / DESIGN_CONFLICT / fix-in-parent /        none         blocked
      legacy follow-up state
22    ``no_review``, an urgent-lane candidate (H2)          none         urgent_lane
10    review not yet on this head (``no_review``)            none         wait
11    review state not recognised                            none         error
12    medium_only_defer, deferral fact not gathered yet      none         lookup_deferral
13    medium_only_defer, deferral lookup failed              none         error
14    medium_only_defer, another session files or writes it  none         wait
23    medium_only_defer, a newer verdict on this head        none         blocked
      changed the findings after the cross-link (#6591)
15    required check unreadable                              (deferral)   error
16    required check failed                                  (deferral)   blocked
17    required check pending                                 (deferral)   wait
18    required check has no verdict on this head             (deferral)   wait
19    required check green                                   (deferral)   merge
20    required check declared NOT a merge gate (any status)  (deferral)   merge
====  =====================================================  ===========  ==========

Row 21 is not in this table: it is the driver's board prefilter
(``merge_janitor_prefilter``), which records the ``wait`` of a draft, the
``conflicted`` of a DIRTY head and the ``wait`` of a head the fast-platform
gate would refuse, before any fact is gathered, and never a ``merge``.

Row 8 is what keeps the table total over ``mergeStateStatus``. Rows 6-7 name the two values that hold a PR; the
remaining GitHub values (:data:`MERGEABLE_MERGE_STATES`) let it through to the review and check rows. Anything
else is not "not conflicted": it is a mergeability the janitor never read, so it is an ``error`` naming the
value rather than a merge whose reason claims a conflict status nobody observed.

Row 22 (danger plan row H2) sits before row 10: a PR whose body carries a
``Danger:`` line, on a base whose ``merge.urgent_lane.enabled`` is true, is
handed to the merge wrapper with ``--urgent-lane`` instead of waiting for its
review. The guarded gate alone decides whether the lane takes it; a refusal is
reported and the PR is tried again next tick. It never fires on a head that
already carries a verdict (row 9 and the rows after row 11 judge those).

Row 20 exists because a consumer may decide its required check gates something other than merges.
lose-it's OPERATOR RULINGS of 2026-09-26 (``quality`` is not for merges, and a merge does not need it) say
``quality`` gates DEPLOYS only. Such a consumer sets ``CheckFact.gates_merge=False``. Rows 15-18 then do not
fire: the PR merges whether the check is queued, running, missing, unreadable or red, and the reason still names
the check's status, so a non-green check merged this way is reported, never hidden. Row 20 sits AFTER rows 1-14,
so it never lifts a real blocker: a DIRTY head, a HIGH / DESIGN_CONFLICT verdict, a missing review on this head
and the MEDIUM deferral steps all still hold the PR.

"(deferral)" means rows 15-20 carry the deferral preparation that the ``medium_only_defer`` facts call for:
``restamp`` when the tracker cites an older head, ``file_deferral`` when there is no tracker, ``none`` when the
artifacts already match this head or the review is ``clean_pass``. The deferral is PREPARED even while the
required check is pending or red. The artifacts cost nothing to keep current, and preparing early means a PR
merges on the first tick its check turns green, or through an operator's UI merge, instead of one tick later.

A LOW-only verdict (``medium_only_defer`` with MEDIUM=0) needs no deferral to merge: its tracker is bookkeeping.
Row 12 still fires for it, but only as a GATHER step: the driver looks the deferral up and decides again in the
same tick, so it never waits a tick on it. What the lookup answers never holds it back: a claimed tracker, a
failed dedup check, or a stale tracker whose issue number is unknown (rows 13-14 for a MEDIUM verdict) all fall
through to the check rows with no deferral prepared.

Ownership is not an input of THIS table, but the janitor still honours it: after the review, the required
check and mergeability, ``merge_sweep_wrapper.merge`` refuses the tick while another handler holds a live
writer lease on the PR (the pre-merge preconditions), and the consumer's merge wrapper re-validates the
review, the checks and mergeability on the exact head before merging. The idle-takeover rule governs pushes,
never this merge.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import StrEnum


class Action(StrEnum):
    """What the driver does with the PR on this tick."""

    MERGE = "merge"
    WAIT = "wait"
    BLOCKED = "blocked"
    CONFLICTED = "conflicted"
    SETTLED = "settled"
    ERROR = "error"
    #: Internal: gather the deferral fact, then call :func:`decide` again.
    #: Never a final decision, so never logged as one.
    LOOKUP_DEFERRAL = "lookup_deferral"
    #: Danger plan row H2: hand the PR to the merge wrapper with ``--urgent-lane``.
    URGENT_LANE = "urgent_lane"


class Prepare(StrEnum):
    """The deferral step the driver performs BEFORE ``action``."""

    NONE = "none"
    RESTAMP = "restamp"
    FILE_DEFERRAL = "file_deferral"


class CheckStatus(StrEnum):
    """The required pre-merge check's verdict on the EXACT head."""

    SUCCESS = "success"
    FAILED = "failed"
    PENDING = "pending"
    MISSING = "missing"
    UNREADABLE = "unreadable"


class DeferralStatus(StrEnum):
    """What the deferral dedup check said about this (parent, head)."""

    #: Not gathered yet. :func:`decide` asks for it through ``lookup_deferral``.
    NOT_GATHERED = "not_gathered"
    #: A tracker and cross-link already cite THIS head.
    CURRENT = "current"
    #: A tracker cites an EARLIER head of this parent; re-stamp it.
    STALE = "stale"
    #: No tracker; file one.
    ABSENT = "absent"
    #: Another live session is filing it right now, or holds the PR's writer lease.
    CLAIMED = "claimed"
    #: The dedup check, or the writer-lease read before it, failed.
    UNREADABLE = "unreadable"
    #: The cross-link predates a newer verdict on THIS head with other MEDIUMs: the guard refuses it (#6591).
    SUPERSEDED = "superseded"


#: Review states that can never merge without a human or a push.
#: ``medium_only_in_followup`` is retired (hstack#4702); kept for an older classifier.
#: ``escalate_round_cap`` waits on the operator past ``review.round_cap`` (DECIDED on hstack#4783, part c).
BLOCKING_REVIEW_STATES: frozenset[str] = frozenset(
    {"high_findings", "design_conflict", "medium_only_fix_in_parent", "medium_only_in_followup", "escalate_round_cap"}
)
CLEAN_PASS = "clean_pass"
#: The classifier's state for a head conflicting with its base, on which GitHub runs no CI and no review: row 6.
DIRTY_NO_RUNS = "dirty_no_runs"
MEDIUM_ONLY_DEFER = "medium_only_defer"
#: Every HIGH lies in test files review.test_only_high declares (founders' decision 2026-12-23).
TEST_ONLY_HIGH_DEFER = "test_only_high_defer"
DEFER_STATES = (MEDIUM_ONLY_DEFER, TEST_ONLY_HIGH_DEFER)
NO_REVIEW = "no_review"
UNREADABLE_REVIEW = "unreadable"
_OPEN, _MERGED, _CLOSED = "OPEN", "MERGED", "CLOSED"
#: GitHub ``mergeStateStatus`` values that do not hold the PR at rows 6-7.
#: DIRTY and UNKNOWN are handled there; any value in neither set is row 8.
MERGEABLE_MERGE_STATES: frozenset[str] = frozenset({"CLEAN", "UNSTABLE", "BEHIND", "BLOCKED", "HAS_HOOKS", "DRAFT"})


@dataclass(frozen=True)
class CheckFact:
    """The required check on the exact head.

    ``detail`` is the sub-lane or failing step for FAILED, the check status
    for PENDING, and the cause for UNREADABLE. ``pending_seconds`` is how long
    a PENDING check has been waiting; ``None`` when unknown or not pending.
    """

    name: str
    status: CheckStatus
    detail: str = ""
    pending_seconds: int | None = None
    #: False when the consumer's policy says this check gates something other
    #: than merges (row 20): it is reported in the reason but never blocks.
    gates_merge: bool = True


@dataclass(frozen=True)
class DeferralFact:
    status: DeferralStatus
    #: The tracker issue for CURRENT/STALE, when the check named one.
    issue: int | None = None
    detail: str = ""


NOT_GATHERED = DeferralFact(DeferralStatus.NOT_GATHERED)


@dataclass(frozen=True)
class PrFacts:
    """Everything the table reads about one PR. Gathered by the driver."""

    pr: int
    pr_state: str
    head_sha: str | None
    is_draft: bool
    merge_state: str
    review_state: str
    review_rationale: str
    medium_count: int
    required_check: CheckFact
    deferral: DeferralFact = NOT_GATHERED
    #: A ``Danger:`` line in the body and the base urgent-lane knob on (row 22).
    urgent_lane: bool = False


@dataclass(frozen=True)
class Decision:
    pr: int
    head_sha: str | None
    action: Action
    prepare: Prepare
    reason: str
    #: The row of the table that produced this decision (see the docstring).
    row: int

    def record(self) -> dict[str, object]:
        """A JSON-ready record: the enums as plain strings."""
        out = asdict(self)
        out["action"] = str(self.action)
        out["prepare"] = str(self.prepare)
        return out

    def line(self) -> str:
        """One human-readable log line."""
        head = (self.head_sha or "?")[:8]
        prep = "" if self.prepare is Prepare.NONE else f" [{self.prepare}]"
        return f"#{self.pr:<6} {head}  {self.action:<10}{prep} (row {self.row}) {self.reason}"


def _format_age(seconds: int | None) -> str:
    if seconds is None:
        return "age unknown"
    minutes, secs = divmod(max(0, seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h{minutes:02d}m"
    return f"{minutes}m{secs:02d}s"


def _settled_or_invalid(facts: PrFacts) -> Decision | None:
    """Rows 1-8: PR lifecycle, readability, draft and mergeability."""

    def d(action: Action, reason: str, row: int) -> Decision:
        return Decision(facts.pr, facts.head_sha, action, Prepare.NONE, reason, row)

    if facts.pr_state in (_MERGED, _CLOSED):
        return d(Action.SETTLED, f"PR is {facts.pr_state} — nothing to do", 1)
    if facts.pr_state != _OPEN:
        return d(Action.ERROR, f"unrecognised PR state {facts.pr_state!r}", 2)
    if not facts.head_sha:
        return d(Action.ERROR, "head SHA unreadable", 3)
    if facts.review_state == UNREADABLE_REVIEW:
        return d(Action.ERROR, f"review classifier failed: {facts.review_rationale or '<no detail>'}", 4)
    if facts.is_draft:
        return d(Action.WAIT, "draft PR — not a merge candidate", 5)
    if facts.merge_state == "DIRTY" or facts.review_state == DIRTY_NO_RUNS:
        return d(Action.CONFLICTED, "conflicted with the base branch (DIRTY) — needs a merge/rebase push; GitHub "
                 "runs no CI and no review on it, so do not wait for one", 6)
    if facts.merge_state == "UNKNOWN":
        return d(Action.WAIT, "GitHub has not computed mergeability yet (UNKNOWN)", 7)
    if facts.merge_state not in MERGEABLE_MERGE_STATES:
        known = ", ".join(sorted(MERGEABLE_MERGE_STATES | {"DIRTY", "UNKNOWN"}))
        return d(Action.ERROR, f"unrecognised mergeStateStatus {facts.merge_state!r} (known: {known})", 8)
    return None


def _review_gate(facts: PrFacts) -> Decision | None:
    """Rows 9-11: the review verdict."""
    state = facts.review_state
    why = facts.review_rationale or state
    if state in BLOCKING_REVIEW_STATES:
        return Decision(facts.pr, facts.head_sha, Action.BLOCKED, Prepare.NONE, f"{state}: {why}", 9)
    if state == NO_REVIEW and facts.urgent_lane:
        return Decision(facts.pr, facts.head_sha, Action.URGENT_LANE, Prepare.NONE,
                        f"urgent-lane candidate, no review yet: {why}", 22)
    if state == NO_REVIEW:
        return Decision(facts.pr, facts.head_sha, Action.WAIT, Prepare.NONE, f"waiting on review: {why}", 10)
    if state not in (CLEAN_PASS, *DEFER_STATES):
        return Decision(
            facts.pr, facts.head_sha, Action.ERROR, Prepare.NONE, f"unrecognised review state {state!r}", 11
        )
    return None


_STUCK = "stuck: re-review changed the findings on a deferred head; push a new head (fix in place)"
#: Rows 13, 14 and 23: a MEDIUM deferral that holds the PR, by the lookup's answer.
_DEFERRAL_TROUBLE: dict[DeferralStatus, tuple[Action, str, int]] = {
    DeferralStatus.SUPERSEDED: (Action.BLOCKED, _STUCK, 23),
    DeferralStatus.CLAIMED: (Action.WAIT, "another session is filing the deferral or writing the PR", 14),
    DeferralStatus.UNREADABLE: (Action.ERROR, "deferral lookup failed", 13),
}


def _deferral_prepare(facts: PrFacts) -> tuple[Prepare, str] | Decision:
    """Rows 12-14, plus the ``prepare`` step that rows 15-20 carry."""
    if facts.review_state not in DEFER_STATES:
        return Prepare.NONE, ""
    deferral = facts.deferral
    status = deferral.status
    low_only = facts.medium_count == 0

    def d(action: Action, reason: str, row: int) -> Decision:
        return Decision(facts.pr, facts.head_sha, action, Prepare.NONE, reason, row)

    if status is DeferralStatus.NOT_GATHERED:
        return d(Action.LOOKUP_DEFERRAL, f"{facts.review_state} — deferral state not gathered yet", 12)
    if status is DeferralStatus.CURRENT:
        issue = f"#{deferral.issue}" if deferral.issue is not None else "an existing tracker"
        return Prepare.NONE, f"deferral current ({issue} cites this head)"
    if status is DeferralStatus.STALE:
        if deferral.issue is None and low_only:
            return Prepare.NONE, "LOW-only verdict — stale tracker with no issue number is bookkeeping, does not gate"
        if deferral.issue is None:
            return d(Action.ERROR, "deferral tracker cites an older head but its issue number is unknown", 13)
        return Prepare.RESTAMP, f"re-stamp tracker #{deferral.issue} to this head"
    if status is DeferralStatus.ABSENT:
        return Prepare.FILE_DEFERRAL, "file the deferral tracker + cross-link"
    if low_only:
        # A LOW-only tracker is bookkeeping; it never gates the merge.
        return Prepare.NONE, f"LOW-only verdict — deferral bookkeeping {status} ({deferral.detail}) does not gate"
    if status not in _DEFERRAL_TROUBLE:
        return d(Action.ERROR, f"unrecognised deferral status {status!r}", 13)
    action, why, row = _DEFERRAL_TROUBLE[status]
    return d(action, f"{why}: {deferral.detail}", row)


def _check_gate(facts: PrFacts, prepare: Prepare, prep_note: str) -> Decision:
    """Rows 15-20: the required check on the exact head (20 when it does not gate merges)."""
    check = facts.required_check
    note = f"; {prep_note}" if prep_note else ""

    def d(action: Action, reason: str, row: int) -> Decision:
        return Decision(facts.pr, facts.head_sha, action, prepare, reason + note, row)

    status = check.status
    if not check.gates_merge:
        state = f"{status}" + (f": {check.detail}" if check.detail else "")
        loud = "" if status is CheckStatus.SUCCESS else " — NOT GREEN, reported, not blocking"
        return d(
            Action.MERGE,
            f"{facts.review_state} + not conflicted; {check.name} is not a merge gate ({state}){loud}",
            20,
        )
    if status is CheckStatus.UNREADABLE:
        return d(Action.ERROR, f"`{check.name}` unreadable: {check.detail or '<no detail>'}", 15)
    if status is CheckStatus.FAILED:
        return d(Action.BLOCKED, f"{check.name} red: {check.detail or '<no sub-lane named>'}", 16)
    if status is CheckStatus.PENDING:
        state = check.detail or "pending"
        return d(Action.WAIT, f"waiting on {check.name} ({state} for {_format_age(check.pending_seconds)})", 17)
    if status is CheckStatus.MISSING:
        return d(Action.WAIT, f"`{check.name}` has no verdict on this head yet: {check.detail or 'not scheduled'}", 18)
    if status is CheckStatus.SUCCESS:
        return d(Action.MERGE, f"{facts.review_state} + {check.name} green + not conflicted", 19)
    return d(Action.ERROR, f"unrecognised {check.name} status {status!r}", 15)


def decide(facts: PrFacts) -> Decision:
    """The decision for one PR. Pure and total; see the module docstring."""
    early = _settled_or_invalid(facts) or _review_gate(facts)
    if early is not None:
        return early
    prepared = _deferral_prepare(facts)
    if isinstance(prepared, Decision):
        return prepared
    prepare, note = prepared
    return _check_gate(facts, prepare, note)


def record_json(decision: Decision, **extra: object) -> str:
    """One JSONL row: the decision plus driver-supplied context (tick, result)."""
    payload: dict[str, object] = {**extra, **decision.record()}
    return json.dumps(payload, sort_keys=True)
