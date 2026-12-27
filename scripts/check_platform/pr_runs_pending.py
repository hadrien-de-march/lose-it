"""``ci`` row ``ci_pr_runs_pending``: pull request runs GitHub holds behind another run of their concurrency group.

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``runners_pr_ci_pending``. A new
head's run stays ``pending`` while a superseded head's run still owns the group. No runner is missing, so no pool row
says so, and the PR has no CI at all: measured on the reference on 2026-11-12, seven PRs sat like that for 1 to 3 h.

One REST page of ``actions/runs?status=pending&event=pull_request``. FAIL on a run held over 15 min, naming its PR and
workflow; UNKNOWN when GitHub counts more pending runs than the page holds, unless one on the page already FAILs.
"""

from __future__ import annotations

from typing import Final

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, guarded, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

ROW: Final = "ci_pr_runs_pending"
SECTION: Final = "ci"
PLACE: Final = 40
BOUND_MINUTES: Final = 15
PAGE: Final = 100
TARGET: Final = f"no pull request run held pending over {BOUND_MINUTES} min behind its concurrency group"
JQ: Final = ("{total: .total_count, runs: [.workflow_runs[] | {id, name, head_branch, run_started_at, created_at, "
             "prs: [.pull_requests[]?.number]}]}")


def _named(ctx: Context, run: dict[str, object], minutes: float) -> str:
    raw = run.get("prs")
    prs = ", ".join(f"#{number}" for number in raw) if isinstance(raw, list) and raw else str(run.get("head_branch"))
    return f"{prs} {run.get('name')} {minutes:.0f} min (run {run.get('id')})"


def _measure(ctx: Context) -> Row:
    path = f"repos/{ctx.repo}/actions/runs?status=pending&event=pull_request&per_page={PAGE}"
    answer = ctx.gh.json(path, jq=JQ, ttl=TTL_LIVE_SECONDS)
    total = answer.get("total") if isinstance(answer, dict) else None
    if not isinstance(answer, dict) or isinstance(total, bool) or not isinstance(total, int):
        raise MeasureError(f"gh api {path}", "the run listing carries no total_count")
    runs = as_list(answer.get("runs"), "pending run listing")
    held = []
    for run in runs:
        started = parse_instant(str(run.get("run_started_at") or run.get("created_at")))
        minutes = (ctx.now - started).total_seconds() / 60
        if minutes > BOUND_MINUTES:
            held.append((minutes, _named(ctx, run, minutes)))
    if held:
        shown = "; ".join(text for _, text in sorted(held, reverse=True)[:5])
        return Row(ROW, SECTION, Status.FAIL, f"{len(held)} of {total} pending run(s) held: {shown}"[:VALUE_CHARS],
                   TARGET, (f"gh api {path}",),
                   "find the older run that owns the group (`gh run list --branch <branch>`) and cancel it when its "
                   f"head is superseded: `gh api -X POST repos/{ctx.repo}/actions/runs/<id>/cancel`")
    if total > len(runs):
        raise MeasureError(f"gh api {path}", f"{total} runs are pending and one page holds {len(runs)}")
    return Row(ROW, SECTION, Status.PASS, f"{total} pending, none over {BOUND_MINUTES} min", TARGET)


def collect(ctx: Context) -> list[Row]:
    return guarded(ROW, SECTION, TARGET, lambda: _measure(ctx))
