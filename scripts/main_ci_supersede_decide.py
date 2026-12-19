"""Split out of ``main_ci_supersede`` to keep both under the size cap (#1489); ``main_ci_supersede``
re-exports these names.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_dispatch_supersede import (  # noqa: E402 — sys.path bootstrap must precede the import
    Ancestry,
    superseded_dispatch,
    superseder,
)

# Re-exported so callers and tests reach the breaker through this module.
from main_ci_verdict_starvation import (  # noqa: E402 — sys.path bootstrap must precede the import
    DEFAULT_VERDICT_STARVATION_RUNS,
    starvation_message,
    verdict_starvation_chain,
)

# Operator-tunable knobs (CI operational parameters; scripts/ is exempt from the
# backend/app parameter-provenance rule). Defaults chosen 2026-07-12:
#   K=3  — allow up to three fast supersede-cancels before forcing a completion;
#          the stamp is then guaranteed to advance within ~K+1 merges. Operator
#          picked 3 (latency-favoring) over the more conservative 1/2.
#   PROTECT_AGE=25min — a full Main CI run is ~37 min; a run already past 25 min
#          is >~2/3 done, so protecting it costs less than restarting from zero.
_DEFAULT_MAX_CANCELS = 3


_DEFAULT_PROTECT_AGE_MIN = 25


_SHA_RE = re.compile(r"[0-9a-f]{40}")


@dataclasses.dataclass(frozen=True)
class MainCiRun:
    """One Main CI workflow run, reduced to the fields the decision needs."""

    run_id: int
    run_attempt: int
    head_sha: str
    head_branch: str
    event: str  # "push" | "schedule" | "workflow_dispatch" | ...
    # GitHub run statuses: the pre-start live states "queued" | "pending" |
    # "waiting" | "requested" (held by a concurrency group / deployment gate,
    # occupying no runner), the started live state "in_progress", and the
    # terminal "completed". Any non-"completed" status is live.
    status: str
    conclusion: str | None  # None until terminal; "success"/"failure"/"cancelled"/...
    created_epoch: int
    updated_epoch: int  # rerun-aware last activity; attempts reuse the original row
    run_started_epoch: int  # falls back to created_epoch when GitHub omits it
    did_start: bool  # Jobs-API ground truth when explicitly enriched. Without
    # enrichment, strictly-later start timestamps prove True; ambiguous
    # equal/null timestamps on cancelled runs also default True so the
    # starvation bound fails closed. Only an explicit jobs probe may mark such
    # a cancellation False (queued, never occupied a runner).
    # The SHA the run verifies (from its run name; ``head_sha`` for a non-dispatch
    # run without one) and the caller's compare-API proof about it. Both default
    # to "unknown", which keeps a dispatch run (main_ci_dispatch_supersede).
    verified_sha: str | None = None
    ancestry: Ancestry | None = None
    fans_out: bool = False  # its run name marks a called-suite fan-out (``main_ci_dispatch_supersede.fans_out``)


@dataclasses.dataclass(frozen=True)
class CancelAction:
    """A run the caller should cancel, with a log-ready reason."""

    run_id: int
    expected_status: str
    expected_attempt: int
    # Decision-time did_start: False iff this was a FREE reap (a pre-start-status
    # run that had not occupied a runner). The janitor revalidates it at its
    # mutation boundary — a free-reap candidate that started a runner between
    # decision and cancellation is no longer free and must not be cancelled past
    # the K/K+2 bound. A K-bounded candidate (in_progress, or a started-then-
    # gate-held waiting/requested run) carries True and already counts against K.
    expected_did_start: bool
    reason: str
    # A dispatch candidate's SUPERSEDER (the newer run whose verdict discharges
    # it); None for a push run. The mutation boundary re-reads it: an ancestor
    # must not be cancelled once its superseder was itself cancelled.
    superseded_by: int | None = None


def _cancels_since_last_completion(
    ordered_newest_first: Sequence[MainCiRun],
) -> int | None:
    """Count IN-PROGRESS cancellations from newest until the first verdict.

    The chain bounds how many runs that ACTUALLY OCCUPIED A RUNNER were
    preempted since the last completion, so it can force one such run to finish
    (advancing — or at least attempting — the stamp). Only real preemptions
    count:

    * Live (queued/in_progress) FIRST-attempt runs are skipped — not yet
      resolved, so they neither extend nor reset the chain. A live run at
      ``run_attempt > 1`` is different: its reused row HIDES any earlier
      started+cancelled attempt (GitHub exposes only the current attempt), so
      the history is indeterminate — return ``None`` (fail closed) rather than
      skip past the hidden cancellation and grant an over-K preemption.
    * A completed ``cancelled`` run that reached in_progress (``did_start``)
      extends the chain — it held shards and pinned the stamp, so it is exactly
      what the bound protects against.
    * A completed ``cancelled`` run that never started (``not did_start``: a
      queued run GitHub concurrency auto-cancelled) is SKIPPED, not counted. It
      held no shard and could never have advanced the stamp, so counting it
      would trip the bound without any real preemption — wrongly protecting a
      superseded in_progress run and blocking the newest commit for that run's
      full duration (the ~3-minute backstop-latency regression this fixes).
    * Any other terminal conclusion (success, failure, timed_out, …) resets the
      chain — it produced a verdict.

    ``None`` means the retained row history is insufficient to prove the
    chain. GitHub reuses one row for reruns and exposes only the current
    attempt's conclusion, so a cancelled row at ``run_attempt > 1`` — or a
    still-live rerun row masking a cancelled earlier attempt — may hide
    additional started cancellations. The caller treats that uncertainty as a
    spent budget and protects live in-progress runs (fail closed).
    """
    chain = 0
    for run in ordered_newest_first:
        if run.status != "completed":
            if run.run_attempt > 1:
                # A still-live (queued/in_progress) run at run_attempt > 1 is a
                # RERUN: GitHub reuses the row and exposes only the current
                # attempt, so an earlier attempt that started and was cancelled
                # is now HIDDEN behind this live status. Skipping it (as a
                # first-attempt live run is safely skipped) would omit that
                # hidden started cancellation from the chain and grant one extra
                # in-progress preemption, overspending K within a single process.
                # Fail closed — the history is indeterminate — matching the
                # completed-cancelled rerun handling below and the None contract.
                return None
            continue
        if run.conclusion is None:
            # GitHub normally populates conclusion before status becomes
            # completed. A transient/inconsistent completed-null row is not a
            # proven verdict boundary and may hide older started cancellations;
            # make the history indeterminate instead of resetting K.
            return None
        if run.conclusion == "cancelled":
            if run.did_start:
                # The row exposes only the CURRENT attempt's conclusion. A
                # rerun count cannot tell whether earlier attempts succeeded,
                # failed, or were also started cancellations. Neither counting
                # one nor counting run_attempt is sound, so refuse another
                # in-progress preemption until the ambiguous row falls behind a
                # proven non-cancelled completion.
                if run.run_attempt > 1:
                    return None
                chain += 1
            continue  # queued auto-cancel (no did_start): free reap, skip
        break
    return chain


def decide(
    runs: Sequence[MainCiRun],
    main_head_sha: str,
    main_branch: str,
    now_epoch: int,
    max_cancels: int,
    protect_age_sec: int,
    verdict_starvation_runs: int = DEFAULT_VERDICT_STARVATION_RUNS,
) -> list[CancelAction]:
    """Return the superseded Main CI runs to cancel, oldest-first.

    A run is *superseded* when its head is not the current ``main_head_sha`` (a
    newer main commit exists). Superseded pre-start push runs (any live status
    that never occupied a runner — queued/pending/waiting/requested) are always
    reaped (they hold no shards and never advanced the stamp). Superseded
    in-progress push runs are reaped subject to the K-bound and the near-done age
    guard. A live dispatch run whose verified SHA is a PROVEN strict ancestor of
    the newest live verification run's (``main_ci_dispatch_supersede``) takes the
    same pre-start / in-progress path, except that a STARTED fan-out run
    (``main_ci_dispatch_supersede.fans_out``) is never preempted. Schedule-event
    runs, the current-tip push run and the newest verification run are never cancelled.
    Under VERDICT STARVATION (``verdict_starvation_runs`` consecutive completed
    runs with no verdict, see ``main_ci_verdict_starvation``) nothing at all is
    cancelled.
    """
    main_runs, ordered_newest_first = _main_runs_newest_first(runs, main_branch)
    observed_chain = _cancels_since_last_completion(ordered_newest_first)
    budget = _CancelBudget.from_chain(observed_chain, max_cancels)

    # SECOND breaker: counts every consecutive verdictless run, including the
    # ones GitHub evicted from the pending slot that K cannot see. Past the
    # threshold even the normally-unconditional queued reaps wait, because a
    # superseded queued run may be the next one to start and give main a verdict.
    starved = verdict_starvation_chain(ordered_newest_first)
    if len(starved) >= verdict_starvation_runs:
        _log(starvation_message(starved, verdict_starvation_runs, max_cancels))
        return []

    why, by = _superseded_reasons(main_runs, main_head_sha, main_branch)
    superseded_live = sorted(
        (r for r in main_runs if r.run_id in why),
        key=lambda r: (r.created_epoch, r.run_id),  # oldest first
    )
    actions: list[CancelAction] = []
    for run in superseded_live:
        action = _plan_cancel(run, why[run.run_id], by.get(run.run_id), budget, now_epoch, protect_age_sec)
        if action is not None:
            actions.append(action)
    return actions


@dataclasses.dataclass
class _CancelBudget:
    """The K-bound for one decision pass: what is left, and what it was derived from."""

    remaining: int
    chain: int
    indeterminate: bool
    max_cancels: int
    planned_started_cancels: int = 0

    @classmethod
    def from_chain(cls, observed_chain: int | None, max_cancels: int) -> _CancelBudget:
        """``None`` (indeterminate history) is a spent budget: fail closed."""
        if observed_chain is None:
            return cls(remaining=0, chain=0, indeterminate=True, max_cancels=max_cancels)
        return cls(
            remaining=max(0, max_cancels - observed_chain),
            chain=observed_chain,
            indeterminate=False,
            max_cancels=max_cancels,
        )


def _main_runs_newest_first(
    runs: Sequence[MainCiRun], main_branch: str
) -> tuple[list[MainCiRun], list[MainCiRun]]:
    """The default-branch runs, and the same runs in the K-chain's newest-first order."""
    # GitHub reruns reuse the original workflow-run row and therefore retain its
    # old ``created_at``. ``updated_at`` advances with the latest attempt, so it
    # is the only row-level chronology that can put a cancellation from a rerun
    # after a newer row's successful completion. Sorting by creation time would
    # stop at that success and silently omit the later preemption from K.
    # Main CI is a workflow role, but the workflow file may legally handle
    # other branches too. Only the repository default branch participates in
    # this K budget or can be a supersede-cancel candidate.
    main_runs = [run for run in runs if run.head_branch == main_branch]
    ordered_newest_first = sorted(
        main_runs,
        # GitHub timestamps have one-second precision. When a cancellation and
        # a completion share a second their true order is unknowable; put the
        # cancellation, indeterminate completed-null row, OR a still-live rerun
        # (run_attempt > 1, whose reused row hides an earlier started
        # cancellation) first so a tie can only consume/protect K, never hide a
        # preemption, malformed verdict, or indeterminate rerun history behind a
        # proven completion boundary. Without the live-rerun clause a rerun that
        # ties a success on updated_at but sorts after it on run_id is scanned
        # AFTER the success, so _cancels_since_last_completion breaks at the
        # completion before reaching the rerun and its fail-closed None never
        # fires — granting the K+1st cancellation within one process.
        key=lambda r: (
            r.updated_epoch,
            (r.status == "completed" and r.conclusion in (None, "cancelled"))
            or (r.status != "completed" and r.run_attempt > 1),
            r.run_id,
        ),
        reverse=True,
    )
    return main_runs, ordered_newest_first


def _superseded_reasons(
    main_runs: Sequence[MainCiRun], main_head_sha: str, main_branch: str
) -> tuple[dict[int, str], dict[int, int]]:
    """Why each live superseded run may be cancelled, and (dispatch runs) the run that supersedes it."""
    # Live = every non-"completed" push run, matching
    # _cancels_since_last_completion's ``status != "completed"`` live model.
    # GitHub exposes pre-start live statuses (queued/pending/waiting/requested —
    # a run held by a concurrency group or a deployment gate that has NOT started
    # jobs) alongside in_progress; an allow-list of only ("queued", "in_progress")
    # silently dropped the others, leaving a superseded held run behind instead of
    # reaping it. Widening to ``!= "completed"`` also covers any future GitHub live
    # status. The loop below classifies pre-start (free-reap, holds no shards) vs
    # in_progress (K-bounded).
    tip = main_head_sha[:9]
    why = {
        r.run_id: f"push run head {r.head_sha[:9]} superseded by main {tip}"
        for r in main_runs
        if r.event == "push" and r.status != "completed" and r.head_sha != main_head_sha
    }
    dispatch_why = superseded_dispatch(main_runs, main_branch, _log)
    why.update(dispatch_why)
    newest = superseder(main_runs, main_branch)
    by = {run_id: newest.run_id for run_id in dispatch_why} if newest is not None else {}
    return why, by


def _plan_cancel(
    run: MainCiRun, why: str, superseded_by: int | None, budget: _CancelBudget, now_epoch: int, protect_age_sec: int
) -> CancelAction | None:
    """The cancellation for one superseded live run, or ``None`` (logged) when it is protected."""
    head = run.head_sha[:9]
    if run.status in ("queued", "pending", "waiting", "requested") and not run.did_start:
        # A pre-start-status run that NEVER started (not did_start) holds no
        # shards and never advanced the stamp — always safe to reap, not
        # subject to the K-bound (matches the pre-existing sweep-3 path and the
        # `not did_start` free-reap in the chain counter above). A run that DID
        # start and only LATER entered waiting/requested — an in_progress run
        # whose next job hit a downstream environment-approval gate goes
        # 'waiting' — occupied a runner and may hold shards, so it falls
        # through to the K-bounded branch below: cancelling it is a STARTED
        # cancellation that MUST count against K, exactly like in_progress
        # (else a chain already at max_cancels still cancels it, overspending
        # K within one process — round-12 HIGH).
        # did_start is False here (the branch guard is `not run.did_start`): a FREE reap.
        reap_reason = f"{run.status} {why}"
        return CancelAction(run.run_id, run.status, run.run_attempt, run.did_start, reap_reason, superseded_by)
    if run.fans_out:
        _log(f"protect: started run {run.run_id} ({run.status}, head {head}) fans its suite out to capacity "
             "paid per started hour; preempting it would only discard that spend")
        return None
    # A superseded push run that OCCUPIED a runner — in_progress, or a run
    # that started and is now gate-held in waiting/requested (did_start) — the
    # load-bearing K-bounded case.
    age = now_epoch - run.run_started_epoch
    if age >= protect_age_sec:
        _log(
            f"protect: started run {run.run_id} ({run.status}, head {head}) is near "
            f"done — age {age}s >= protect {protect_age_sec}s; letting it finish"
        )
        return None
    if budget.remaining <= 0:
        _log(_budget_refusal(run, head, budget))
        return None
    budget.remaining -= 1
    budget.planned_started_cancels += 1
    reason = (
        f"{run.status} {why} "
        f"(started; age {age}s < protect {protect_age_sec}s; cancel-chain "
        f"{budget.chain} < K={budget.max_cancels})"
    )
    # did_start here is K-bounded: in_progress, or a started-then-gate-held run.
    return CancelAction(run.run_id, run.status, run.run_attempt, run.did_start, reason, superseded_by)


def _budget_refusal(run: MainCiRun, head: str, budget: _CancelBudget) -> str:
    if budget.indeterminate:
        return (
            f"protect: started run {run.run_id} ({run.status}, head {head}) — "
            "starvation circuit-breaker history is indeterminate because "
            "a cancelled rerun hides prior attempt conclusions; refusing "
            "another in-progress preemption"
        )
    effective_chain = budget.chain + budget.planned_started_cancels
    return (
        f"protect: started run {run.run_id} ({run.status}, head {head}) — starvation "
        f"circuit-breaker: {effective_chain} cancel(s) since last completion "
        "including cancellations planned in this pass >= "
        f"K={budget.max_cancels}; letting it finish to advance the stamp"
    )


def _log(message: str) -> None:
    """Emit an observability line to stderr (stdout carries only cancel rows)."""
    print(f"main_ci_supersede: {message}", file=sys.stderr)


def _parse_iso_epoch(value: object, *, fallback: int) -> int:
    """Parse a GitHub ISO-8601 UTC timestamp to epoch seconds.

    GitHub emits e.g. ``2026-07-12T14:24:09Z``. Returns ``fallback`` when the
    field is absent/null (``run_started_at`` can be null on freshly-created
    runs); raises on a malformed non-empty value so a schema change fails LOUD
    rather than silently mis-aging a run.
    """
    if value is None:
        return fallback
    if not isinstance(value, str) or not value:
        raise ValueError(f"expected an ISO-8601 string timestamp, got {value!r}")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return int(parsed.timestamp())


def _require_str(mapping: dict[str, object], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise ValueError(f"run field {key!r} must be a string, got {value!r}")
    return value
