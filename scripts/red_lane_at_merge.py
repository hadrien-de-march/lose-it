#!/usr/bin/env python3
"""File a check that was red already when its pull request merged; ``guarded-gh-pr-merge.sh`` runs it after a merge.

The merge gate is a green review and no conflict, so a red ``quality`` merges and is fixed afterwards. Its report job
(``pytest_targeted_report.sh``) files it only when the check ends after the merge; one that ended before was filed by
nobody: 44 of the 483 merges of one repository from 26 to 29 December 2026, against 1 that ended after its merge.

A red is not filed, and said in one line instead, when each of its failed steps is

* one of :data:`PULL_REQUEST_STEPS`, which judge the pull request and not its code; or
* a step that the job ``main-ci-quality`` repeats on the default branch: Main Red Issue files that one.

The gate read its snapshot minutes before the merge. So a check that had not ended there is looked at again, and what
counts is the run as it is after the merge. Then exactly one of the two reports files the red: the report job when it
has yet to start, because it will read a merged pull request, and this script otherwise.

Reads on stdin the pull request's JSON as the gate read it (``number``, ``headRefOid``, ``statusCheckRollup``).
Exit status: 0 filed, or nothing to file; 1 a red it could not read or file, named on stderr. The merge is done.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh_bounded_read import bounded_read  # noqa: E402

#: The checks whose report job files a red that ends after the merge. A shard is named ``pytest-targeted (2)``.
LANES = ("quality", "pytest-targeted")
#: This step asks whether the tracker a follow-up closes is sealed. After the merge there is nothing left to repair.
PULL_REQUEST_STEPS = frozenset({"Deferral follow-up closes its tracker"})
#: A report job ends within its ``timeout-minutes`` of 5, usually in seconds: how long one that runs at the merge is
#: waited for, and the pause between two looks at it.
REPORT_WAIT_SECONDS, REPORT_PAUSE_SECONDS = 330.0, 5.0
Row = Mapping[str, object]
_RUN_PAGE = re.compile(r"/actions/runs/(\d+)(?:/|$)")
_STEP = re.compile(r"^ +- name: '?(.*?)'?$", re.MULTILINE)
#: Not resolved: ``scripts/`` may hold a link, and the workflow is the one of the repository the link lies in.
_ROOT = Path(__file__).absolute().parent.parent


def of_lane(row: Row, lane: str) -> bool:
    name = str(row.get("name") or "")
    return name == lane or (name.startswith(f"{lane} (") and name != f"{lane} (report)")


def runs_to_read(pull: Row, lane: str) -> list[str]:
    """The runs of the checks of *lane* that were red in the gate's snapshot, or had not ended yet."""
    newest: dict[str, Row] = {}
    rows = pull.get("statusCheckRollup")
    for row in rows if isinstance(rows, list) else []:
        name = str(row.get("name") or "")
        if of_lane(row, lane) and (name not in newest or str(row.get("startedAt") or "")
                                   >= str(newest[name].get("startedAt") or "")):
            newest[name] = row
    runs: dict[str, None] = {}
    for name, row in newest.items():
        if row.get("conclusion") in ("FAILURE", "", None):
            page = _RUN_PAGE.search(str(row.get("detailsUrl") or ""))
            if page is None:
                raise ValueError(f"the check {name!r} names no run: {row.get('detailsUrl')!r}")
            runs[page.group(1)] = None
    return list(runs)


def jobs_of(repo: str, run_id: str) -> list[Row]:
    """Every job of the run as it is now; ``OSError`` when GitHub gives no answer."""
    done = bounded_read(["gh", "api", "--paginate", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100",
                         "--jq", ".jobs[]"], f"the jobs of run {run_id}")
    if done.returncode != 0:
        raise OSError(f"the jobs of run {run_id} could not be read: {done.stderr.strip()[-300:]}")
    jobs = [json.loads(line) for line in done.stdout.splitlines() if line.strip()]
    if not jobs or not all(isinstance(job, dict) for job in jobs):
        raise ValueError(f"run {run_id}: the answer lists no jobs: {done.stdout[:200]!r}")
    return jobs


def failed_steps(jobs: Sequence[Row]) -> set[str]:
    listed = [steps for job in jobs if isinstance(steps := job.get("steps"), list)]
    return {str(step["name"]) for steps in listed for step in steps if step["conclusion"] == "failure"}


def repeated_on_main(root: Path = _ROOT) -> set[str]:
    """The steps of ``main-ci-quality``; none where the repository has no such job."""
    workflow = root / ".github" / "workflows" / "main-ci.yml"
    if not workflow.is_file():
        return set()
    _, _, job = workflow.read_text(encoding="utf-8").partition("\n  main-ci-quality:\n")
    return set(_STEP.findall(re.split(r"\n  \S", job, maxsplit=1)[0]))


def report_is_to_come(repo: str, run_id: str, lane: str, jobs: Sequence[Row]) -> bool:
    """Whether the lane's report job has yet to start. It will read a merged pull request, and file the red itself.

    One that runs now may have read the pull request before or after the merge. Nothing is filed beside it: its end is
    awaited, and the report script then sees whether it reported this run. ``OSError`` when it does not end.
    """
    deadline = time.monotonic() + REPORT_WAIT_SECONDS
    while True:
        status = next((job.get("status") for job in jobs if job.get("name") == f"{lane} (report)"), "completed")
        if status != "in_progress":
            return status != "completed"
        if time.monotonic() >= deadline:
            raise OSError(f"'{lane} (report)' of run {run_id} still runs after {REPORT_WAIT_SECONDS:.0f} s, so nothing "
                          "was filed beside it; read whether it filed the red")
        time.sleep(REPORT_PAUSE_SECONDS)
        jobs = jobs_of(repo, run_id)


def file_red(repo: str, pull: Row, lane: str, run_id: str) -> None:
    """The report job's own script, told that the red is older than the merge; ``OSError`` when it fails."""
    env = {**os.environ, "REPO": repo, "PR_NUMBER": str(pull["number"]), "RUN_ID": run_id, "LANE": lane,
           "RUN_URL": f"https://github.com/{repo}/actions/runs/{run_id}", "MERGED_RED_HEAD": str(pull["headRefOid"])}
    script = Path(__file__).resolve().parent / "pytest_targeted_report.sh"
    if (status := subprocess.run(["bash", str(script)], env=env, check=False).returncode) != 0:
        raise OSError(f"{script.name} ended with exit {status}; its reason is above")


def settle(repo: str, pull: Row, lane: str, run_id: str) -> None:
    """File the red of *lane* in this run, or say why it is not filed; nothing when the lane is not red."""
    jobs = jobs_of(repo, run_id)
    red = [job for job in jobs if of_lane(job, lane) and job.get("conclusion") == "failure"]
    if not red:
        return
    steps = failed_steps(red)
    where = f"red_lane_at_merge: {lane} of #{pull['number']} was red when it merged"
    if steps and steps <= PULL_REQUEST_STEPS:
        print(f"{where}, only in '{', '.join(sorted(steps))}', which judges no code: not filed")
    elif steps and steps <= PULL_REQUEST_STEPS | repeated_on_main():
        print(f"{where}, in '{', '.join(sorted(steps))}', which main's own quality job repeats: "
              "Main Red Issue files it")
    elif report_is_to_come(repo, run_id, lane, jobs):
        print(f"{where}; its report job has not started yet, sees the merge and files it")
    else:
        file_red(repo, pull, lane, run_id)


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="File a check that was red already when its pull request merged.")
    parser.add_argument("--repo", required=True)
    repo, pull, status = parser.parse_args(argv).repo, json.load(sys.stdin), 0
    for lane in LANES:
        try:
            for run_id in runs_to_read(pull, lane):
                settle(repo, pull, lane, run_id)
        except (OSError, ValueError, KeyError) as exc:
            print(f"red_lane_at_merge: {lane} of #{pull.get('number')} is not settled: {exc!r}", file=sys.stderr)
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
