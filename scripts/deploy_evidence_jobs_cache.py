"""A disk cache of the jobs of a FINISHED run attempt, so a gate run reads each one from GitHub once.

hstack 0.15.88: the gate's walk read the jobs of every producer and caller run in the 192 h window (367 Main CI
runs and 50 Deploy Candidate runs on main), one or more pages each, on every pass, and ran out its 600 s budget.
A finished attempt never changes: a re-run is a NEW attempt, under a new key. So an entry is written only when the
run says ``status: completed`` with a ``run_attempt``, and every job read carries that same attempt and
``status: completed``; anything else (a run in progress, a re-run that started between the listing and the jobs
read, an answer that does not name its attempt) is read live and never stored.

Only the fields the group reads are kept (a job's name, status, conclusion, times, URL, attempt, and its steps'
names and conclusions, which carry the partition assignment). An entry that cannot be read back is dropped, named
on stderr and re-read; entries older than the proof TTL plus a day are pruned once per process.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from pathlib import Path

#: The folder, under the gate's ``state_dir``, that holds the entries.
CACHE_DIR_NAME = "run-jobs-cache"
_JOB_FIELDS = ("name", "status", "conclusion", "completed_at", "html_url", "run_attempt")
_STEP_FIELDS = ("name", "conclusion")
_pruned: set[Path] = set()

Jobs = list[dict[str, object]]


def cached_jobs(root: Path, repo: str, run: dict[str, object], ttl_hours: int, read: Callable[[], Jobs]) -> Jobs:
    """``run``'s jobs: the stored entry of its finished attempt, else ``read()`` (stored when it is final)."""
    attempt = run.get("run_attempt")
    run_id = run.get("id")
    if run.get("status") != "completed" or not isinstance(attempt, int) or not isinstance(run_id, int):
        return read()
    folder = root / repo.replace("/", "__")
    _prune_once(folder, ttl_hours)
    path = folder / f"{run_id}-{attempt}.json"
    if (hit := _load(path)) is not None:
        return hit
    jobs = read()
    if jobs and all(job.get("status") == "completed" and job.get("run_attempt") == attempt for job in jobs):
        _store(path, [_slim(job) for job in jobs])
    return jobs


def _slim(job: dict[str, object]) -> dict[str, object]:
    kept = {key: job[key] for key in _JOB_FIELDS if key in job}
    steps = job.get("steps")
    if isinstance(steps, list):
        kept["steps"] = [{key: step[key] for key in _STEP_FIELDS if key in step}
                         for step in steps if isinstance(step, dict)]
    return kept


def _load(path: Path) -> Jobs | None:
    if not path.is_file():
        return None
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
            return rows
        why = "not a non-empty list of jobs"
    except (OSError, ValueError) as exc:
        why = f"{type(exc).__name__}: {exc}"
    print(f"deploy-evidence: run-jobs cache entry {path} is unreadable ({why}); dropped, the jobs are read again",
          file=sys.stderr)
    path.unlink(missing_ok=True)
    return None


def _store(path: Path, jobs: Jobs) -> None:
    """Write atomically (a temp file renamed), so a concurrent gate never reads half an entry."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(f".{time.time_ns()}.tmp")
    temp.write_text(json.dumps(jobs, sort_keys=True), encoding="utf-8")
    temp.replace(path)


def _prune_once(folder: Path, ttl_hours: int) -> None:
    """Delete entries older than the proof TTL plus a day: no proof can come from a run that old."""
    if folder in _pruned or not folder.is_dir():
        return
    _pruned.add(folder)
    cutoff = time.time() - (ttl_hours + 24) * 3600
    for entry in folder.glob("*.json"):
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except FileNotFoundError:
            continue
