"""A bulk run's own measures and a job's wait, for ``ci_pool_tier_wait_<tier>`` (split out of ``pool_tier_github``).

A BULK run (:func:`is_bulk`: at least :data:`BULK_MIN_JOBS` tiered jobs that STARTED, :func:`started_jobs`, since a
skipped or never-started job takes no box and never counts; from ``workflow_dispatch`` or ``schedule``) queues many
jobs together, at once or in batches as the jobs they need end, so their wait is queue arithmetic, not a tier fault.
Its jobs never enter the per-tier waits;
:class:`BulkRun` keeps what its own row grades (``pool_tier_wait.bulk_row``).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from datetime import datetime

from check_platform.context import parse_instant
from check_platform.pool_tier_jobs import jobs_path
from check_platform.pool_tier_sample import BULK_EVENTS, Run
from check_platform.rows import MeasureError

BULK_MIN_JOBS = 20


@dataclass(frozen=True)
class BulkRun:
    """What a bulk run's own row grades: how many of its tiered jobs ran (a skipped or never-started job takes no box),
    their median run time and the longest that one of them waited, from its OWN creation: GitHub creates a job that
    needs others when those have ended, so a closing job starts last and waited for no box."""

    member: str
    run_id: int
    jobs: int
    median_seconds: float
    longest_wait_seconds: float


def job_wait(job: dict[str, object]) -> float | None:
    """One job's created -> started seconds; ``None`` for a job that never started (skipped, cancelled in queue).

    A start stamped before its creation is clock skew between GitHub's services: no wait, never negative."""
    started, created = job.get("started_at"), job.get("created_at")
    if started is None or job.get("conclusion") == "skipped":
        return None
    try:
        return max(0.0, (parse_instant(str(started)) - parse_instant(str(created))).total_seconds())
    except ValueError as exc:
        raise ValueError(f"job {job.get('name')!r}: created_at {created!r} / started_at {started!r}: {exc}") from exc


def started_jobs(jobs: list[dict[str, object]]) -> list[dict[str, object]]:
    """The jobs that took a box: neither skipped nor never started. The bulk threshold and a bulk row count these."""
    return [job for job in jobs if job.get("conclusion") != "skipped" and job.get("started_at") is not None]


def is_bulk(run: Run, started_tiered_jobs: int) -> bool:
    """Whether ``run`` is a bulk run; ``started_tiered_jobs`` counts :func:`started_jobs` of its tiered jobs only."""
    return started_tiered_jobs >= BULK_MIN_JOBS and run.event in BULK_EVENTS


def _instants(jobs: list[dict[str, object]], key: str, path: str) -> list[datetime]:
    try:
        return [parse_instant(str(job[key])) for job in jobs if job.get(key) is not None]
    except ValueError as exc:
        raise MeasureError(f"gh api {path}", f"{key}: {exc}") from exc


def bulk_run(member: str, run: Run, jobs: list[dict[str, object]]) -> BulkRun:
    path = jobs_path(member, run, 1)
    ran = started_jobs(jobs)
    try:
        waits = [wait for wait in map(job_wait, ran) if wait is not None]
    except ValueError as exc:
        raise MeasureError(f"gh api {path}", str(exc)) from exc
    done = [job for job in ran if job.get("completed_at") is not None]
    runtimes = [(end - begin).total_seconds()
                for begin, end in zip(_instants(done, "started_at", path), _instants(done, "completed_at", path),
                                      strict=True)]
    return BulkRun(member, run.id, len(ran), statistics.median(runtimes) if runtimes else 0.0,
                   max(waits, default=0.0))
