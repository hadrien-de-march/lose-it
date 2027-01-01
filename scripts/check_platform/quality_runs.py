"""The quality workflow's runs, each under the commit it tested, and whether one is a green for that commit.

By default a run answers for the commit its name carries (``deploy_evidence.quality_run_title``) and the evidence
gate's own decision judges it. With ``check_platform.quality_run_commit: head`` it answers for the commit it runs on, for
a repository whose quality runs start on a push or on a tag of the commit, and its quality job alone decides: such a
repository has its own gate, whose decision module need not be this group's.
"""

from __future__ import annotations

import re
import sys
from types import ModuleType

from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list

RUN_PAGE = 100
RUNS_JQ = ("[.workflow_runs[]|{id,event,status,conclusion,created_at,run_attempt,run_started_at,head_sha,"
           "title:.display_title,url:.html_url}]")
JOBS_JQ = "[.jobs[]|{name,status,conclusion,url:.html_url}]"


def _by_head(ctx: Context) -> bool:
    """Whether a quality run tests the commit it runs on, whatever its name says."""
    return ctx.board.quality_run_commit == "head"


def _decide_module() -> ModuleType:
    import ensure_exact_quality_decide  # lazy: the group's pure decision, reused as is

    return ensure_exact_quality_decide


def _listed(ctx: Context, where: str) -> dict[str, list[dict[str, object]]]:
    """Every quality run of a counted event in ONE listing, under the commit it tested, newest first."""
    workflow, by_head = ctx.evidence.quality_workflow, _by_head(ctx)
    prefix, _, suffix = ctx.evidence.quality_run_title.partition("{sha}")
    tested_sha = re.compile(re.escape(prefix) + "([0-9a-f]{40})" + re.escape(suffix))
    path = f"repos/{ctx.repo}/actions/workflows/{workflow}/runs?{where}per_page={RUN_PAGE}"
    out: dict[str, list[dict[str, object]]] = {}
    for run in as_list(ctx.gh.json(path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS), f"{workflow} runs"):
        named = tested_sha.fullmatch(str(run.get("title", "")))
        tested = run.get("head_sha") if by_head else named and named.group(1)
        if tested and run.get("event") in ctx.evidence.quality_run_events:
            out.setdefault(str(tested), []).append(run)
    return out


def runs_by_sha(ctx: Context, tip: str) -> dict[str, list[dict[str, object]]]:
    """The newest quality runs under the commit each tested, newest first, those of ``tip`` included.

    GitHub can leave runs out of a list and still answer as usual. On 2026-12-30 one list lacked at least 99 runs of two
    days, the newest 39 among them, and a tip with a green run read as never checked. So a tip with no run in the list
    is asked for by its own commit, one call more, and what that finds counts like any other run, a red one too. Both
    questions name the same branch, and a failed one fails the reading: no answer is not "no run".
    """
    # A run on a tag is listed under the tag's name, never under the branch's.
    where = "" if _by_head(ctx) else f"branch={ctx.evidence.branch}&"
    found = _listed(ctx, where)
    if tip in found:
        return found
    own = _listed(ctx, f"{where}head_sha={tip}&").get(tip, [])
    if own:
        print(f"check-platform: quality reading: GitHub's list of {ctx.evidence.quality_workflow} runs leaves out the "
              f"{len(own)} on the tip {tip[:9]}; asked for by that commit, they count", file=sys.stderr)
        found[tip] = own
    return found


def quality_job_green(ctx: Context, sha: str, run: dict[str, object]) -> bool:
    """Whether the gate's own decision accepts this run as a green on ``sha``; by head commit, whether its job is green."""
    attempt = run.get("run_attempt")
    # A rerun keeps the run's id, and an answer is kept an hour: a failed attempt's jobs must not answer for the next.
    again = f"/attempts/{attempt}" if _by_head(ctx) and isinstance(attempt, int) and attempt > 1 else ""
    path = f"repos/{ctx.repo}/actions/runs/{run['id']}{again}/jobs?per_page=100"
    jobs = as_list(ctx.gh.json(path, jq=JOBS_JQ, ttl=TTL_SETTLED_SECONDS), f"jobs of run {run['id']}")
    job = next((item for item in jobs if item.get("name") == ctx.evidence.quality_job), None)
    if _by_head(ctx):
        return job is not None and (job.get("status"), job.get("conclusion")) == ("completed", "success")
    decide = _decide_module()
    observed = decide.QualityRun(
        run_id=int(str(run["id"])), run_url=str(run.get("url")), run_status=str(run.get("status")),
        job_status=None if job is None else str(job.get("status")),
        job_conclusion=None if job is None or job.get("conclusion") is None else str(job["conclusion"]),
        job_url=None if job is None else str(job.get("url")),
    )
    verdict = decide.decide(sha, (observed,), dispatched=False, baseline=frozenset())
    return bool(verdict.action is decide.Action.DONE)


def may_be_green(ctx: Context, run: dict[str, object]) -> bool:
    """Whether the jobs of a run are worth a read: by head commit, a full run may fail beside its green quality job."""
    ended_red = run.get("status") == "completed" and run.get("conclusion") != "cancelled"
    return run.get("conclusion") == "success" or (_by_head(ctx) and ended_red)
