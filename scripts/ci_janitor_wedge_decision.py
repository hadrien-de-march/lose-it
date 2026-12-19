"""The #7390 WEDGE arm: a queued job that can never be scheduled.

Its own module because it is the arm that has to PROVE a negative, and that
proof needs three independent things the run verdict does not: the queued
status allowlist, a measured runner pool, and a second observation spaced in
time. Keeping them beside the STRANDED arm made one file answer two questions
with two different burdens of proof.
"""

from __future__ import annotations

from typing import Any

from ci_janitor_decision import ALIVE, REAP, Decision
from ci_janitor_run_capacity import QUEUED_JOB_STATUS as _QUEUED_JOB_STATUS
from ci_janitor_wedge_witness import Confirmation

_TERMINAL_JOB_STATUS = "completed"


def _decide_not_only_queued(other: list[str]) -> Decision:
    """A non-terminal status that is not ``queued`` can still progress on its own.

    The wedge argument is specifically about a job QUEUED behind cancelled
    dependencies: nothing will ever satisfy them, so it can never start. That
    argument does not carry to `waiting`, `pending` or `requested` — an
    environment-approval or deployment gate is idle because it is waiting on a
    HUMAN, and force-cancelling it destroys a run that was about to move
    (agent-review HIGH).

    An ALLOWLIST, not a denylist: GitHub may add a status tomorrow, and the
    safe default for an unknown one is "it might still progress". Enumerating
    what to spare would fail toward reaping the unknown; requiring `queued`
    fails toward sparing it.
    """
    return Decision(
        ALIVE,
        f"no job is live and no job is {_QUEUED_JOB_STATUS!r} — the "
        f"non-terminal job(s) are {sorted(set(other))}, which can still "
        f"progress on their own (an approval or deployment gate waits on a "
        f"human, not on a cancelled dependency); the wedge argument does not "
        f"apply and reaping would destroy a healthy run",
    )


def _decide_no_live_job(
    jobs: list[dict[str, Any]],
    statuses: list[str],
    idle_seconds: int,
    wedge_idle_seconds: int,
    capacity_available: bool | None,
    confirmation: Confirmation | None,
) -> Decision:
    """#7390: nothing running, something queued — a wedge only if a sibling was cancelled."""
    # The docstring said "something queued" and nothing checked it: EVERY
    # non-completed, non-in_progress status landed here, so one cancelled
    # sibling beside a legitimately waiting job was force-cancelled as WEDGED.
    other = [
        status
        for status in statuses
        if status not in (_TERMINAL_JOB_STATUS, _QUEUED_JOB_STATUS)
    ]
    if other:
        return _decide_not_only_queued(other)
    cancelled = [job for job in jobs if job.get("conclusion") == "cancelled"]
    if not cancelled:
        return Decision(
            ALIVE,
            f"{len(jobs)} job(s), none live and none cancelled — lanes queued for pool "
            f"capacity (idle {idle_seconds}s); a capacity wait is not a wedge",
        )
    return _decide_wedge(
        len(cancelled),
        idle_seconds,
        wedge_idle_seconds,
        capacity_available,
        confirmation,
    )


def _unconfirmed(confirmation: Confirmation | None) -> Decision | None:
    """ALIVE until a SECOND observation has seen this exact state.

    A capacity, concurrency or approval wait all RESOLVE, and every one of them
    changes the job state when it does. A wedge never changes. One sample
    cannot tell them apart no matter how much detail it carries, which is why
    three rounds of narrowing kept finding another queue cause.
    """
    if confirmation is not None and confirmation.confirmed:
        return None
    why = confirmation.why if confirmation else "no witness was supplied"
    return Decision(
        ALIVE,
        f"the wedge is not CONFIRMED by a second observation ({why}) — a "
        "transient cause cannot survive two spaced samples and a wedge cannot "
        "fail to, so this run is left alone until a later tick sees the same "
        "state again",
    )


def _wedge_unproven(
    cancelled_count: int,
    idle_seconds: int,
    capacity_available: bool | None,
    confirmation: Confirmation | None,
) -> Decision | None:
    """ALIVE whenever the wedge cannot be PROVEN — None when it can."""
    unconfirmed = _unconfirmed(confirmation)
    if unconfirmed is not None:
        return unconfirmed
    if capacity_available is None:
        return Decision(
            ALIVE,
            "whether the queued job(s) could be scheduled right now cannot be "
            "PROVEN (no runner listing, or labels naming no self-hosted pool) — "
            "a wedge is proven, never assumed, so this run is left alone",
        )
    if not capacity_available:
        return Decision(
            ALIVE,
            f"{cancelled_count} cancelled job(s) beside queued job(s), but NO "
            f"online idle runner carries the queued job's labels — it is waiting "
            f"for CAPACITY (idle {idle_seconds}s), and a saturated pool is not a "
            f"wedge however long it waits",
        )
    return None


def _decide_wedge(
    cancelled_count: int,
    idle_seconds: int,
    wedge_idle_seconds: int,
    capacity_available: bool | None,
    confirmation: Confirmation | None,
) -> Decision:
    """Both premises hold — the idle CLOCK and CAPACITY are left to decide."""
    unproven = _wedge_unproven(
        cancelled_count, idle_seconds, capacity_available, confirmation
    )
    if unproven is not None:
        return unproven
    if idle_seconds < wedge_idle_seconds:
        return Decision(
            ALIVE,
            f"{cancelled_count} cancelled job(s) beside queued job(s) but the newest "
            f"transition was {idle_seconds}s ago (< {wedge_idle_seconds}s idle line) — "
            f"not yet proven wedged",
        )
    return Decision(
        REAP,
        f"WEDGED (issue #7390): no job is live, >=1 job is still queued and "
        f"{cancelled_count} job(s) are CANCELLED, idle {idle_seconds}s >= "
        f"{wedge_idle_seconds}s, and an online IDLE runner carries its labels so "
        f"capacity is NOT what holds it — the aggregate can never start behind "
        f"cancelled dependencies, so the run can never reach a terminal state and "
        f"`gh run rerun` refuses it as 'already running'",
    )
