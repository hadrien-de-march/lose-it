"""The freshness watchdog's completed runs, read down to the proof window (hstack#5287).

GitHub lists a workflow's runs newest CREATED first, and a rerun keeps its run's ``created_at``, while the proof row
orders by when each run's CURRENT attempt began (hstack#5064). One page of 10 runs could therefore leave out a fresh
rerun of an older run, and the row graded an older verdict. The listing now pages, :data:`RUNS_LISTED` runs a page
(GitHub's largest), until a page reaches a run created before the proof window or the listing ends, so every run
created inside the window is read, whichever attempt it is on: at the canonical 3-hourly cadence a 192 h window holds
64 runs, one page. A rerun of a run created before the window is not read, since reaching it would mean reading every
older run. A window holding more than :data:`RUNS_PAGES` pages is a named failure, never a truncated listing.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, parse_instant
from check_platform.rows import MeasureError

RUNS_LISTED = 100
RUNS_PAGES = 5


def runs_path(repo: str, workflow: str, page: int) -> str:
    """One page of the watchdog's newest completed runs: one listing for the cadence and the proof row."""
    return f"repos/{repo}/actions/workflows/{workflow}/runs?per_page={RUNS_LISTED}&status=completed&page={page}"


def _created(run: dict[str, object], workflow: str) -> datetime:
    try:
        return parse_instant(str(run.get("created_at")))
    except ValueError as exc:
        raise MeasureError(f"gh run list --workflow {workflow}", f"run {run.get('id')!r} lists created_at "
                           f"{run.get('created_at')!r}: {exc}") from exc


def completed_runs(ctx: Context, workflow: str, jq: str, legacy_jq: str | None) -> list[dict[str, object]]:
    """Every completed run of ``workflow`` down to the first page reaching one created before the proof window, each
    once: a run that a newer one pushed onto the next page between two reads is not listed twice."""
    floor = ctx.now - timedelta(hours=ctx.evidence.proof_ttl_hours)
    listed: dict[object, dict[str, object]] = {}
    for page in range(1, RUNS_PAGES + 1):
        answer = ctx.gh.json(runs_path(ctx.repo, workflow, page), jq=jq, ttl=TTL_LIVE_SECONDS, legacy_jq=legacy_jq)
        runs = as_list(answer, f"{workflow} runs")
        for run in runs:
            listed.setdefault(run.get("id"), run)
        if len(runs) < RUNS_LISTED or any(_created(run, workflow) < floor for run in runs):
            return list(listed.values())
    raise MeasureError(f"gh run list --workflow {workflow}",
                       f"the newest {RUNS_PAGES * RUNS_LISTED} completed runs were all created inside the "
                       f"{ctx.evidence.proof_ttl_hours} h proof window; the listing stops at {RUNS_PAGES} pages")
