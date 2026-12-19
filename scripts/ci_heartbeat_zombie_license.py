#!/usr/bin/env python3
"""The pre-cancel LICENSE for ci-heartbeat.sh §7's zombie cancel (``run-capacity``).

``ci_heartbeat_queue_zombies.classify`` reads a queue SNAPSHOT and only
NOMINATES runs; nothing it read may authorise a cancel on its own. Six review
rounds each found one more gap between the snapshot's evidence and the cancel
(an idle runner of the wrong type, a job that started, a rerun, a run object
that started, a created_at standing in for a missing attempt start), so the
rule is closed rather than patched per case:

    THE RUN OBJECT READ LAST MUST ITSELF PROVE id, attempt, ``queued`` status
    AND an attempt age (its OWN ``run_started_at``) above ``ZOMBIE_SECONDS``.
    EVERY fresh job must be at that attempt, still queued and unassigned, and
    have an online, explicitly idle runner carrying all of its labels.

Anything missing, unparseable or too young is ``incompatible`` with a named
cause: a wrong cancel destroys work that was about to start, a wrong deferral
costs one tick. The attempt age is read from ``run_started_at`` ALONE — never
``created_at``, which is the ORIGINAL run's birth and never moves on a rerun
(the donor's #7205) — through the janitor's own ruler
(``ci_janitor_attempt.attempt_age_seconds``) handed nothing else to fall back on.
"""

from __future__ import annotations

import re

from ci_janitor_attempt import attempt_age_seconds
from ci_janitor_run_capacity import QUEUED_JOB_STATUS, queued_job_capacity

#: A queued attempt older than this is treated as unable to start. The ONE
#: threshold: classify nominates by it and the license re-proves it.
ZOMBIE_SECONDS = 21600

COMPATIBLE = "compatible"
INCOMPATIBLE = "incompatible"


def attempt_number(value: object) -> int | None:
    """A GitHub ``run_attempt`` (a positive int), or ``None`` for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else None


def attempt_age_evidence(run: dict[str, object], *, now_epoch: int) -> tuple[int | None, str]:
    """``(age, "")`` from the run's OWN ``run_started_at``, or ``(None, why)``.

    Only ``run_started_at`` is handed to the shared ruler, so no fallback to
    ``created_at`` exists on this path by construction.
    """
    started = run.get("run_started_at")
    if started is None:
        return None, "run_started_at missing"
    if isinstance(started, str) and started:
        try:
            return attempt_age_seconds({"run_started_at": started}, now_epoch=now_epoch), ""
        except ValueError:
            pass
    return None, f"run_started_at unparseable ({started!r})"


def _job_name(job: dict[str, object]) -> str:
    return f"job {job.get('name', '<unnamed>')!r} (id {job.get('id', '?')})"


def _job_blocker(job: dict[str, object], verdict: bool | None) -> str | None:
    """Why this queued job does NOT license the cancel, or ``None`` when it does."""
    if verdict is True:
        return None
    labels = job.get("labels")
    if verdict is None:
        return (
            f"{_job_name(job)} labels {labels!r}: UNPROVABLE — the job's labels or a candidate "
            "runner's status/busy/labels are unreadable"
        )
    if not labels:
        return f"{_job_name(job)} requests NO labels, so no runner can be proven to carry them"
    return f"{_job_name(job)} labels {labels!r}: no online runner that is explicitly idle carries all of them"


def _run_moved_on(jobs: list[object]) -> str | None:
    """Why the FRESH jobs payload shows this run is no longer a queued zombie, or ``None``.

    The janitor's ANY-job match reads only the QUEUED jobs, so it cannot see a
    job already running (agent-review HIGH). Any job that is not ``queued``,
    has a runner assigned, or has completed refuses the cancel. ``started_at``
    is deliberately NOT a signal: GitHub stamps it on jobs that are still
    queued, so it would refuse every cancel.
    """
    for job in jobs:
        if not isinstance(job, dict):
            continue
        status = job.get("status")
        runner = job.get("runner_id") or job.get("runner_name")
        if isinstance(status, str) and status != QUEUED_JOB_STATUS:
            cause = f"status {status!r}"
        elif runner:
            cause = f"a runner assigned ({runner!r})"
        elif job.get("completed_at") is not None:
            cause = f"completed_at {job.get('completed_at')!r}"
        else:
            continue
        return (
            f"the run is no longer a queued zombie: {_job_name(job)} has {cause} in the fresh jobs "
            "payload (the run moved on after the queue snapshot)"
        )
    return None


def run_capacity(jobs: list[object], runners: list[object], *, total_count: object = None) -> tuple[str, str]:
    """``(state, detail)``: could EVERY queued job of this ONE run start right now?

    ``compatible`` only when each queued job has an online, explicitly idle
    runner carrying ALL of its labels. A malformed job entry, a run with no
    queued job, or a jobs page shorter than ``total_count`` (the unseen jobs
    could want any runner) is ``incompatible``.
    """
    if isinstance(total_count, int) and total_count > len(jobs):
        return INCOMPATIBLE, f"jobs page TRUNCATED: {len(jobs)} of total_count {total_count} read"
    moved_on = _run_moved_on(jobs)
    if moved_on is not None:
        return INCOMPATIBLE, moved_on
    pairs, saw_unreadable = queued_job_capacity(jobs, runners)
    if saw_unreadable:
        return INCOMPATIBLE, "a job entry is unreadable (not an object, or no string status)"
    if not pairs:
        return INCOMPATIBLE, f"no queued job among {len(jobs)} job(s) to match runner labels against"
    blockers = [reason for job, verdict in pairs if (reason := _job_blocker(job, verdict)) is not None]
    if blockers:
        return INCOMPATIBLE, "; ".join(blockers)
    return COMPATIBLE, f"every one of {len(pairs)} queued job(s) has an idle online runner carrying its labels"


def _attempt_mismatch(run_id: int, expected: int, run: dict[str, object], jobs: list[object]) -> str | None:
    """Why the fresh run or any fresh job is not at the snapshot's attempt, or ``None``."""
    observed: list[tuple[str, object]] = [("the fresh run object", run.get("run_attempt"))]
    for job in jobs:
        where = _job_name(job) if isinstance(job, dict) else "an unreadable job entry"
        observed.append((f"{where} in the fresh jobs", job.get("run_attempt") if isinstance(job, dict) else None))
    for where, value in observed:
        if attempt_number(value) != expected:
            return (
                f"run {run_id}: ATTEMPT CHANGED or unreadable — snapshot attempt {expected}, observed attempt "
                f"{value!r} on {where}; the run was re-run after the queue snapshot (or its attempt is "
                "unreadable), so the 6h age does not describe the attempt now queued"
            )
    return None


def _age_blocker(run_id: int, run: dict[str, object], *, now_epoch: int) -> str | None:
    """Why the fresh run object does not itself prove an attempt older than ``ZOMBIE_SECONDS``."""
    age, why = attempt_age_evidence(run, now_epoch=now_epoch)
    if age is not None and age > ZOMBIE_SECONDS:
        return None
    computed = f"{age}s" if age is not None else f"none ({why})"
    return (
        f"run {run_id}: the fresh run object (read last) does not prove a stuck attempt — observed "
        f"run_started_at {run.get('run_started_at')!r}, computed attempt age {computed}, needs > "
        f"{ZOMBIE_SECONDS}s; the snapshot only nominates, and created_at is never a substitute"
    )


def attempt_identity_blocker(
    run_id: int, snapshot: str, run: dict[str, object], jobs: list[object], *, now_epoch: int
) -> str | None:
    """Why the run object read LAST does not prove id, attempt, ``queued`` and >6h age, or ``None``."""
    expected = int(snapshot) if re.fullmatch(r"[1-9][0-9]*", snapshot) else None
    if expected is None:
        return (
            f"run {run_id}: the queue snapshot's run_attempt {snapshot!r} is missing or malformed, "
            "so the fresh jobs cannot be tied to the attempt that aged past 6h"
        )
    if run.get("id") != run_id:
        return f"run {run_id}: the fresh run object carries id {run.get('id')!r}, not {run_id}"
    if run.get("status") != "queued":
        return f"run {run_id}: the fresh run object (read last) reports status {run.get('status')!r}, not 'queued'"
    mismatch = _attempt_mismatch(run_id, expected, run, jobs)
    if mismatch is not None:
        return mismatch
    return _age_blocker(run_id, run, now_epoch=now_epoch)
