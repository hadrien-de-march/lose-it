"""Start again, once, an Agent Review job that died without a verdict (its worker lost, the runner's disk full).

A review whose worker crashed posts nothing, so ``review_infra_rerun`` has no verdict to act on.
``review_infra_rerun_tick`` calls :func:`recover` for a PR that nobody holds and whose current head has no verdict.
Only the NEWEST review job of the head counts, and only once it and its run have ended: GitHub refuses to re-run a job
of an open run. The re-run comes first and its record second, so a refused re-run stays possible at the next tick.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import review_infra_rerun as rules

Gh = Callable[[Sequence[str], str | None], str]
#: The key prefix of the attempt record; ``review_infra_rerun.records`` reads it back like its own keys.
LOST = "lost:"
#: The review job's name: what the shared workflow displays, then the bare job id of a workflow that names none.
CHECK_NAMES = ("Agent PR Review", "agent-review")
#: The workflow that reviews a pull request on its own head.
WORKFLOW = "ci.yml"
#: How a job that died without answering ends. ``cancelled`` is somebody's decision, not a death.
DEAD = frozenset({"failure", "timed_out"})


@dataclass(frozen=True)
class Job:
    """One review job of a head and the run it belongs to."""

    job_id: int
    run_id: int
    status: str
    conclusion: str


def newest_job(gh: Gh, repo: str, head: str) -> Job | None:
    """The newest review job of ``head``, or ``None`` when it never had one; a refused read raises. Read through the
    Actions API: the tick's token has ``actions`` and no ``checks``, so the head's check runs answer HTTP 403."""
    runs = gh(["api", "--paginate", f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={head}&per_page=100",
               "--jq", ".workflow_runs[].id"], None)
    named = " or ".join(f'.name == "{name}"' for name in CHECK_NAMES)
    found: list[Job] = []
    for run_id in map(int, runs.split()):
        jq = f'.jobs[] | select({named}) | [.id, .status, .conclusion] | @json'
        text = gh(["api", "--paginate", f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
                   "--jq", jq], None)
        found.extend(Job(int(row[0]), run_id, str(row[1]), str(row[2] or "")) for row in map(json.loads, text.split()))
    return max(found, key=lambda job: job.job_id, default=None)


def skip_reason(pr: rules.PullRequest, job: Job | None) -> str | None:
    """Why the head's review is not started again, or ``None`` when it died and may be."""
    done = [key for key in rules.recorded_keys(pr) if key.startswith(LOST)]
    if done:
        return f"its review was already started again once ({done[0]}); a person looks at the runner"
    if job is None:
        return "no agent-review job on this head yet"
    if job.status != "completed":
        return f"agent-review job {job.job_id} is {job.status}"
    if job.conclusion not in DEAD:
        return f"agent-review job {job.job_id} ended {job.conclusion or 'without a conclusion'}"
    return None


def record_body(head: str, job: Job) -> str:
    """The PR comment that records the one attempt of this head."""
    return (
        f"<!-- {rules.MARKER} head={head} key={LOST}{job.job_id} -->\n"
        f"Agent Review started again on head `{head[:12]}`: job {job.job_id} of run {job.run_id} ended "
        f"`{job.conclusion}` without posting a verdict, so that exact job runs once more. A second death on this "
        "head is not retried.\n"
    )


def recover(gh: Gh, repo: str, pr: rules.PullRequest, *, dry_run: bool,
            live_run: Callable[[Gh, str, int, str], str | None],
            reread: Callable[[], rules.PullRequest]) -> str:
    """Start the dead review of ``pr`` again when the rules allow it; returns what was decided, in words."""
    job = newest_job(gh, repo, pr.head)
    reason = skip_reason(pr, job)
    if reason is not None or job is None:
        return f"skip: {reason}"
    if rules.newest_head_verdict(reread()) is not None:
        return f"skip: the verdict of job {job.job_id} was posted while this tick was reading"
    live = live_run(gh, repo, job.run_id, pr.head)
    if live is not None:
        return f"wait: review job {job.job_id} died without a verdict, but {live}; the next tick tries again"
    if dry_run:
        return f"would start review job {job.job_id} of run {job.run_id} again (dry run): it died without a verdict"
    gh(["run", "rerun", "--job", str(job.job_id), "--repo", repo], None)
    gh(["pr", "comment", str(pr.number), "--repo", repo, "--body-file", "-"], record_body(pr.head, job))
    return f"started review job {job.job_id} of run {job.run_id} again: it died without a verdict"
