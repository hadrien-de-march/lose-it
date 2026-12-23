"""Row ``main_post_merge_shards``: did the post-merge refresher's newest graded run find main's shards green?

Programme loseit-reference-2026-12, row a35, ported from the reference's ``main_post_merge`` (the reference wins, with one
generalisation). WHY (measured there 2026-11-24): three main-red clusters stayed red for days, unseen, because PR
test rows are skipped under fast-platform and main's full run is rare. A scheduled refresher re-proves main's shards
and prints one verdict line; this row is that line, read from the newest completed refresher run whose job reached
a result. Nothing is re-derived. The refresher is declared in ``merge_flow.post_merge`` (workflow, job name, the
verdict line's needle, the alarm age); undeclared, the row is NA.

The generalisation: the reference grades its own ``state=`` word; this row grades the job's CONCLUSION, which both
refreshers set from the verdict (each exits non-zero on a red or an unreadable read), so any refresher fits.

* A run with no such job is a tick its concurrency group superseded before any job started: skipped. Any other
  conclusion without the job is UNKNOWN (its evidence is missing).
* A job CANCELLED or SKIPPED never reached its verdict: skipped and counted. A passing verdict read past one is a
  WARN, never a PASS (the refresher is not finishing its ticks); none graded among :data:`SCAN_RUNS` is a WARN.
* A FAILED job grades FAIL with its verdict line; a success older than ``max_age_hours`` is a WARN.
* A graded job that printed no verdict line is UNKNOWN, and so is a failed one whose verdict line starts
  :data:`UNREADABLE`: the refresher could not read GitHub, so it says nothing about main's shards.

Reads (REST only): one run listing, one job listing per run scanned, one log of the graded job (cached settled).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, parse_instant
from check_platform.merge_flow_config import PostMerge
from check_platform.rows import MeasureError, Row, Status

ROW: Final = "main_post_merge_shards"
SECTION: Final = "merge_flow"
TARGET: Final = "the post-merge refresher's newest graded run found main's shards green, within its alarm age"
RUNS_JQ: Final = "[.workflow_runs[]|{id,status,conclusion,created_at,html_url}]"
JOBS_JQ: Final = "[.jobs[]|{id,name,conclusion}]"
#: Completed runs scanned for one whose job reached a result; a push burst supersedes a few queued ticks.
SCAN_RUNS: Final = 20
UNGRADED: Final = frozenset({"cancelled", "skipped"})
#: How a refresher's verdict line starts when its evidence could not be read (``deploy_proof_refresher``).
UNREADABLE: Final = "UNREADABLE:"


@dataclass(frozen=True)
class Scan:
    """The newest graded (run, job), or None, and what was skipped above it."""

    found: tuple[dict[str, object], dict[str, object]] | None
    superseded: int
    ungraded_ids: tuple[str, ...] = ()

    def note(self, job: str) -> str:
        if not (self.superseded or self.ungraded_ids):
            return ""
        return (f" [skipped {self.superseded + len(self.ungraded_ids)} newer run(s): {len(self.ungraded_ids)} with a "
                f"cancelled or skipped `{job}` job, {self.superseded} superseded with no `{job}` job]")


def na_row() -> Row:
    return Row(ROW, SECTION, Status.NA, "no post-merge refresher declared (merge_flow.post_merge in .hstack.yaml)",
               "no target: this repository declares no post-merge refresher")


def _runs(ctx: Context, refresher: PostMerge) -> list[dict[str, object]]:
    path = (f"repos/{ctx.repo}/actions/workflows/{refresher.workflow}/runs?per_page={SCAN_RUNS}"
            "&status=completed")
    runs = as_list(ctx.gh.json(path, jq=RUNS_JQ, ttl=TTL_LIVE_SECONDS), f"{refresher.workflow} runs")
    if not runs:
        raise MeasureError(f"gh run list --workflow {refresher.workflow}", "no completed run listed")
    return sorted(runs, key=lambda run: str(run.get("created_at")), reverse=True)


def _job(ctx: Context, run: dict[str, object], name: str) -> dict[str, object] | None:
    jobs = as_list(ctx.gh.json(f"repos/{ctx.repo}/actions/runs/{run.get('id')}/jobs", jq=JOBS_JQ,
                               ttl=TTL_SETTLED_SECONDS), f"jobs of run {run.get('id')}")
    return next((job for job in jobs if job.get("name") == name), None)


def scan(ctx: Context, refresher: PostMerge, runs: list[dict[str, object]]) -> Scan:
    """The newest run whose job concluded with a result (a failure included), counting what it skipped."""
    superseded, ungraded = 0, []
    for run in runs:
        job = _job(ctx, run, refresher.job)
        if job is None and run.get("conclusion") != "cancelled":
            raise MeasureError(f"gh run view {run.get('id')}", f"run concluded {run.get('conclusion')!r} with no "
                               f"`{refresher.job}` job, so its post-merge evidence is missing; read why")
        if job is None:
            superseded += 1
        elif job.get("conclusion") in UNGRADED:
            ungraded.append(str(run.get("id")))
        else:
            return Scan((run, job), superseded, tuple(ungraded))
    return Scan(None, superseded, tuple(ungraded))


def _verdict(ctx: Context, refresher: PostMerge, run: dict[str, object], job: dict[str, object]) -> str:
    hits = ctx.gh.lines(f"repos/{ctx.repo}/actions/jobs/{job.get('id')}/logs", refresher.needle)
    if not hits:
        raise MeasureError(f"gh run view {run.get('id')} --log",
                           f"the `{refresher.job}` job printed no `{refresher.needle.strip()}` line")
    return hits[-1].split(refresher.needle, 1)[1].strip()


def _none_graded(ctx: Context, refresher: PostMerge, runs: list[dict[str, object]], found: Scan) -> Row:
    value = (f"none of the {len(runs)} newest completed {refresher.workflow} runs (since "
             f"{ctx.when(parse_instant(str(runs[-1].get('created_at'))))}) has a graded `{refresher.job}` job: "
             f"{len(found.ungraded_ids)} cancelled or skipped, {found.superseded} superseded")
    return Row(ROW, SECTION, Status.WARN, value, TARGET, tuple(str(run.get("html_url")) for run in runs[:3]),
               f"read why the `{refresher.job}` job does not finish (`gh run view <id> --log`), then "
               f"`gh workflow run {refresher.workflow}` and read its job")


def build(ctx: Context, refresher: PostMerge) -> Row:
    runs = _runs(ctx, refresher)
    found = scan(ctx, refresher, runs)
    if found.found is None:
        return _none_graded(ctx, refresher, runs, found)
    run, job = found.found
    created = parse_instant(str(run.get("created_at")))
    passed = job.get("conclusion") == "success"
    verdict = _verdict(ctx, refresher, run, job)
    unread = not passed and verdict.startswith(UNREADABLE)
    grade = "GREEN" if passed else "NOT GRADED" if unread else str(job.get("conclusion")).upper()
    value = f"{grade} at {ctx.when(created)}: {verdict[:400 if unread else 260]}{found.note(refresher.job)}"
    evidence = (str(run.get("html_url")),)
    if unread:
        return Row(ROW, SECTION, Status.UNKNOWN, value, TARGET, evidence,
                   f"main's shards are not known red: `gh workflow run {refresher.workflow}`, and if it is unreadable "
                   f"again read `gh run view {run.get('id')} --log` for the read that failed")
    if not passed:
        return Row(ROW, SECTION, Status.FAIL, value, TARGET, evidence,
                   f"read `gh run view {run.get('id')} --log` (its verdict line names each red shard), then fix the "
                   "test or the merge that broke it")
    if found.ungraded_ids:
        return Row(ROW, SECTION, Status.WARN, value, TARGET, evidence,
                   f"the newest {len(found.ungraded_ids)} `{refresher.job}` job(s) were cancelled or skipped, so this "
                   f"older verdict is not the current state: read why (`gh run view {found.ungraded_ids[0]} --log`)")
    if ctx.now - created > timedelta(hours=refresher.max_age_hours):
        return Row(ROW, SECTION, Status.WARN, f"{value} ({(ctx.now - created).total_seconds() / 3600:.1f} h old)",
                   TARGET, evidence, f"the refresher is late: `gh workflow run {refresher.workflow}`")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)
