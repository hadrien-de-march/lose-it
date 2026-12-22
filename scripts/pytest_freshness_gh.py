#!/usr/bin/env python3
"""The freshness watchdog's GitHub reads: the retrying ``gh`` runner, JSON decoding and the jobs listing.

Moved out of ``pytest_freshness_watchdog.py`` unchanged in behaviour (hstack#4308): the watchdog sat at the
400-line file cap and could not take the supersede hook, so the transport lives here. The watchdog re-exports
these names, so ``pytest_freshness_watchdog.default_gh`` and friends keep working for every caller.
Canonical copy: ``templates/scripts/pytest_freshness_gh.py``.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pytest_freshness_supersede import EvidenceUnreadableError  # noqa: E402

GhRunner = Callable[[Sequence[str]], str]
#: The jobs listing's page (hstack#3950): GitHub answers HTTP 502 to a page of 100 jobs of a run with a rerun
#: job (Main CI 42005677739, 2026-11-05); pages of 30 read it, as in ``shard_wall_budget_gh``.
JOBS_PAGE_SIZE = 30


class WatchdogInputError(EvidenceUnreadableError):
    """The evidence could not be read; never to be mistaken for GREEN."""


def default_gh(args: Sequence[str]) -> str:
    """Retry transient plain API reads; never repeat mutations or hide failed evidence."""
    plain_get = len(args) == 2 and args[0] == "api" and args[1] != "graphql" and not args[1].startswith("-")
    for attempt in range(3):
        completed = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
        if completed.returncode == 0:
            return completed.stdout
        error = completed.stderr.strip() or "no stderr"
        transient = re.search(r"\(HTTP (?:500|502|503|504)\)", error) is not None
        if not plain_get or not transient or attempt == 2:
            raise WatchdogInputError(f"`gh {' '.join(args)}` exited {completed.returncode}: {error}")
        print(f"pytest-freshness-watchdog: retry {attempt + 1}/2 of `gh {' '.join(args)}`: {error}", file=sys.stderr)
        time.sleep(attempt + 1)
    raise AssertionError("unreachable: each attempt returns, retries, or raises")


def read_json(raw: str, what: str) -> object:
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WatchdogInputError(f"{what} returned non-JSON: {exc}") from exc


def each_read_once(gh: GhRunner) -> GhRunner:
    """``gh`` for one verdict: the walk, the refusal check and the supersede rule read the same run's jobs, and a
    repeated read is answered from the first. Reads only: publishing the verdict keeps the plain runner."""
    answers: dict[tuple[str, ...], str] = {}

    def read(args: Sequence[str]) -> str:
        key = tuple(args)
        if key not in answers:
            answers[key] = gh(args)
        return answers[key]

    return read


def all_jobs(repo: str, run_id: int, gh: GhRunner) -> list[object]:
    """Every job of run ``run_id``, across every page: absence is only knowable after the last one."""
    jobs: list[object] = []
    page = 1
    while True:
        path = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page={JOBS_PAGE_SIZE}"
        if page > 1:
            path += f"&page={page}"
        payload = read_json(gh(["api", path]), f"`gh api {path}`")
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise WatchdogInputError(f"run {run_id}: jobs payload (page {page}) has no jobs list")
        jobs.extend(payload["jobs"])
        if len(payload["jobs"]) < JOBS_PAGE_SIZE:
            return jobs
        page += 1


def job_conclusion(repo: str, run_id: int, job: str, gh: GhRunner) -> str:
    """The named job's conclusion in run ``run_id``; ``""`` (undecided) when absent or skipped."""
    rows = [j for j in all_jobs(repo, run_id, gh) if isinstance(j, dict) and j.get("name") == job]
    if len(rows) > 1:
        raise WatchdogInputError(f"run {run_id}: {len(rows)} jobs are named {job!r}; the verdict is ambiguous")
    if not rows:
        return ""
    return verdict_job_conclusion(run_id, job, rows[0])


def verdict_job_conclusion(run_id: int, job: str, row: dict[str, object]) -> str:
    """A verdict job's conclusion, refusing a row GitHub could not have produced.

    ``""`` means "not decided yet" and is returned only for a well-formed job
    that has not completed. A missing or non-string ``status``, or a completed
    job without a conclusion, is unreadable evidence (exit 2), never undecided:
    reading it as undecided would let an older green close a live alert.
    """
    status, conclusion = row.get("status"), row.get("conclusion")
    if not isinstance(status, str) or not status:
        raise WatchdogInputError(f"run {run_id}: job {job!r} has status {status!r}, not a job status")
    if status != "completed":
        return ""
    if not isinstance(conclusion, str) or not conclusion:
        raise WatchdogInputError(
            f"run {run_id}: job {job!r} is completed but its conclusion is {conclusion!r}, not a conclusion"
        )
    return conclusion


#: The verdict job of Main CI and the step it runs ONLY after a proven host admission refusal (hstack#4398). The
#: verification job concludes ``failure`` on a refusal, exactly like a red test; this step (a name pinned against
#: ``main-ci.yml.j2`` by a test) is what tells the two apart, from the jobs payload the watchdog already reads.
VERDICT_JOB_NAME = "Main CI verdict"
NOT_RUN_STEP = "Main CI NOT RUN (host admission refused)"


def admission_refused(repo: str, run_id: int, gh: GhRunner) -> bool:
    """Whether run ``run_id`` ran its NOT RUN marker step: its failed verification was a refusal, not a test."""
    for job in all_jobs(repo, run_id, gh):
        steps = job.get("steps") if isinstance(job, dict) and job.get("name") == VERDICT_JOB_NAME else None
        if isinstance(steps, list) and any(
            isinstance(s, dict) and s.get("name") == NOT_RUN_STEP and s.get("conclusion") == "success" for s in steps
        ):
            return True
    return False
