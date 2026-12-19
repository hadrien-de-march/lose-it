"""Verdict-starvation breaker for the Main CI supersede decision.

``main_ci_supersede.decide`` bounds its OWN preemptions with K: at most K
runner-holding runs cancelled since the last completion. K is shard
accounting, so it deliberately skips a cancelled run that never started.
That makes it blind to the other way ``main`` loses verdicts: GitHub's
concurrency rule evicting the single PENDING slot, which cancels a run before
any runner takes it. Measured on the donor repo on 2026-08-06: 13 consecutive
Main CI runs cancelled while the supersede module logged "decided 0 cancel(s)"
three times and issued exactly one cancel; six of ten cancelled runs probed
had zero jobs.

This module answers the question K does not: **how many consecutive main SHAs
got no verdict at all?** Past the threshold ``decide`` cancels NOTHING, not
even the normally-unconditional queued reaps, because during a drought a
superseded queued run may be the next one to start and give ``main`` a verdict.
Declining to cancel can only let a run finish, so "cancel nothing" is always
the safe direction.

The two chains answer different questions and must never be merged: widening
the K chain to count never-started runs trips K with no real preemption (the
donor's #4645 latency regression).
"""

from __future__ import annotations

import dataclasses
from collections.abc import Sequence
from typing import Protocol

#: The SECOND breaker's default threshold. Five is above the default K=3, so it
#: can only fire after the K-bound has already had its say: a backstop for
#: cancels K cannot see, never a replacement for K.
DEFAULT_VERDICT_STARVATION_RUNS = 5

#: Terminal conclusions that ARE a verdict on main and therefore break the
#: chain. Everything else terminal (``cancelled``, ``stale``, ``timed_out``,
#: ``action_required``, ``neutral``, ``skipped``, a null conclusion, and any
#: conclusion GitHub adds later) is VERDICTLESS and extends the chain. The
#: membership test is written this way round so an unrecognised conclusion
#: fails CLOSED: at worst it suppresses cancels for one cycle, where failing
#: open would keep cancelling through a drought the breaker cannot see.
VERDICT_CONCLUSIONS = frozenset({"success", "failure"})

#: How many starved heads the log names before summarising the rest.
_LOGGED_HEADS = 8


class StarvationRun(Protocol):
    """The fields of ``main_ci_supersede.MainCiRun`` this module reads."""

    @property
    def head_sha(self) -> str: ...

    @property
    def event(self) -> str: ...

    @property
    def status(self) -> str: ...

    @property
    def conclusion(self) -> str | None: ...

    @property
    def did_start(self) -> bool: ...


def verdict_starvation_chain(ordered_newest_first: Sequence[StarvationRun]) -> list[StarvationRun]:
    """Return the newest consecutive completed runs that produced NO verdict.

    Live (non-``completed``) runs are skipped: unresolved, so they neither
    extend nor break the chain. A completed run breaks it only when its
    conclusion is in ``VERDICT_CONCLUSIONS``. A ``stale`` run gives main no
    verdict, so it extends the chain rather than ending it (the donor's
    agent-review MEDIUM on #6409: four cancels plus one stale read as a 4-run
    chain and the breaker kept cancelling into the drought).
    """
    chain: list[StarvationRun] = []
    for run in ordered_newest_first:
        if run.status != "completed":
            continue
        if run.conclusion in VERDICT_CONCLUSIONS:
            break
        chain.append(run)
    return chain


@dataclasses.dataclass(frozen=True)
class StarvationAttribution:
    """Why each run in a starvation chain produced no verdict, by EVIDENCE.

    * ``preempted``: cancelled with ``did_start``. A runner had picked it up
      before it was cancelled. The runs API does not record WHO cancelled, so
      this is the supersede module's K-bounded cancel of a superseded push run
      together with any manual, workflow or other cancel of a running run.
    * ``never_started``: cancelled without ``did_start``. For a push run this
      is either the supersede module's unconditional queued reap or a
      GitHub-native pending-slot eviction; the runs API carries no field that
      separates them, so neither cause is claimed.
    * ``other``: verdictless for another reason (``stale``, ``timed_out``, an
      unknown conclusion). Kept explicit so an unknown cause is never reported
      as a known one.
    * ``non_push_cancels``: the cancelled runs (either bucket above) whose event
      is not ``push``. The supersede module only ever cancels push runs, so
      these are PROVABLY someone else's cancel: the one attribution the event
      field does support.
    """

    preempted: int
    never_started: int
    other: int
    non_push_cancels: int

    @property
    def total(self) -> int:
        return self.preempted + self.never_started + self.other


def attribute_starvation(starved: Sequence[StarvationRun]) -> StarvationAttribution:
    """Classify a starvation chain by what is knowable about each run.

    Deliberately does NOT read the K chain: that is a different population (it
    stops at the first completion and skips never-started runs), so using its
    count as this chain's numerator would mis-attribute every run the two sets
    disagree about (the donor's agent-review MEDIUM on #6380).
    """
    preempted = never_started = other = non_push = 0
    for run in starved:
        if run.conclusion != "cancelled":
            other += 1
            continue
        if run.did_start:
            preempted += 1
        else:
            never_started += 1
        if run.event != "push":
            non_push += 1
    return StarvationAttribution(
        preempted=preempted, never_started=never_started, other=other, non_push_cancels=non_push
    )


def starvation_message(starved: Sequence[StarvationRun], threshold: int, max_cancels: int) -> str:
    """The loud log line naming the drought, its heads and its attribution."""
    heads = ", ".join(f"{run.head_sha[:9]}({run.event})" for run in starved[:_LOGGED_HEADS])
    more = f" +{len(starved) - _LOGGED_HEADS} older" if len(starved) > _LOGGED_HEADS else ""
    attribution = attribute_starvation(starved)
    return (
        f"STARVATION: main has {len(starved)} consecutive Main CI run(s) with NO verdict "
        f"(>= threshold {threshold}) — newest first: {heads}{more}. "
        "Cancelling NOTHING this cycle so a run can complete. "
        f"ATTRIBUTION (of these {attribution.total}, by evidence — NOT derived from the K chain, "
        "which is a different population): "
        f"preempted_while_running={attribution.preempted} — a runner had picked these up before they "
        "were cancelled; the runs API does not record who cancelled, so this counts the supersede "
        f"module's K-bounded cancels of superseded push runs (K={max_cancels}) together with any "
        "manual, workflow or other cancel of a running run; "
        f"never_started={attribution.never_started} — cancelled before any runner took them, which "
        "for a push run is EITHER the supersede module's unconditional queued reap OR GitHub-native "
        "concurrency evicting the single PENDING slot; the runs API carries nothing that separates "
        f"the two, so this bucket is NOT attributed to either; other={attribution.other} — "
        f"verdictless for some other reason; non_push_cancels={attribution.non_push_cancels} of the "
        "cancelled runs are not push runs, which the supersede module never cancels, so those are "
        "provably another canceller's. If never_started is large AND these are schedule/dispatch runs, the Main CI "
        "workflow's concurrency split between push and scheduled runs has regressed and the "
        "scheduled (nightly) run is being evicted by pushes; if they are superseded PUSH runs, "
        "suspect the supersede module's own queued-reap policy first."
    )
