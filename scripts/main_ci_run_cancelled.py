"""Was this live Main CI run cancelled, with only jobs that wait for a machine left?

Usage: ``main_ci_run_cancelled.py <owner/repo> <run_id>`` prints ``1`` for yes and ``0`` for no; exit 1 with the cause
on stderr when GitHub's answer could not be read.

GitHub's run list has no field for a cancel that is still under way: the run goes on reading ``queued`` while its
``if: always()`` job waits. The proof is on a cancelled JOB, where GitHub notes who cancelled the run. A cancelled job
alone proves nothing: a job stopped at its time limit, and the siblings of a red one, are ``cancelled`` too, and the
run they belong to still ends with a verdict.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pytest_freshness_gh import GhRunner, WatchdogInputError, all_jobs, default_gh, read_json

#: What GitHub notes on a job when the whole run is cancelled, by a person, a workflow or an API call.
RUN_CANCELLED = re.compile(r"^The run was canceled\b")
#: The note is on the first job the cancel reached; jobs that had not begun often carry none.
NOTES_READ = 5


def _notes(repo: str, job_id: object, gh: GhRunner) -> list[str]:
    path = f"repos/{repo}/check-runs/{job_id}/annotations?per_page=100"
    rows = read_json(gh(["api", path]), f"`gh api {path}`")
    if not isinstance(rows, list):
        raise WatchdogInputError(f"the notes of job {job_id} are {rows!r:.200}, not a list")
    return [str(row.get("message") or "") for row in rows if isinstance(row, dict)]


def cancelled_and_waiting(repo: str, run_id: int, gh: GhRunner) -> bool:
    """Whether GitHub says the run was cancelled, no job of it runs, and one still waits."""
    jobs = [job for job in all_jobs(repo, run_id, gh) if isinstance(job, dict)]
    left = [job for job in jobs if job.get("status") != "completed"]
    if not left or any(job.get("status") == "in_progress" for job in left):
        return False
    stopped = [job for job in jobs if job.get("conclusion") == "cancelled"]
    stopped.sort(key=lambda job: str(job.get("completed_at") or ""))
    return any(RUN_CANCELLED.match(note) for job in stopped[:NOTES_READ] for note in _notes(repo, job.get("id"), gh))


def main(argv: Sequence[str]) -> int:
    if len(argv) != 2 or not argv[1].isdigit():
        print(f"main_ci_run_cancelled: expected <owner/repo> <run_id>, got {list(argv)!r}", file=sys.stderr)
        return 1
    try:
        print(int(cancelled_and_waiting(argv[0], int(argv[1]), default_gh)))
    except WatchdogInputError as exc:
        print(f"main_ci_run_cancelled: run {argv[1]}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
