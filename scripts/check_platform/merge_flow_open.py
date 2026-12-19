"""Row ``merge_flow_open_prs``: the open PRs against the goal "Merges flow: < N open PRs", graded.

Programme loseit-reference-2026-12, row a35, ported from the reference's ``merge_flow_open`` (the reference wins). Its
KPI goal table quoted an ungraded count of this row, so 17 open PRs read PASS: the row grades it. Drafts count (the
goal does not exclude them); the cell says how many there are. ``N`` is ``merge_flow.open_pr_bound`` (default 10).

Reads: one REST page of 100 open PRs per call, oldest first, cached :data:`TTL_LIVE_SECONDS`; never GraphQL. A
listing longer than :data:`MAX_PAGES` pages is refused (UNKNOWN), never cut into a partial count.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list, parse_instant
from check_platform.rows import MeasureError, Row, Status

ROW: Final = "merge_flow_open_prs"
SECTION: Final = "merge_flow"
PER_PAGE: Final = 100
MAX_PAGES: Final = 20
JQ: Final = "[.[]|{number,title,created_at,draft}]"


def target(bound: int) -> str:
    return f"< {bound} open PRs, drafts included (merge_flow.open_pr_bound)"


def action(bound: int) -> str:
    return ("merge the ready PRs first, drive each owned PR to merge, then finish or close idle drafts until under "
            f"{bound} open (`gh pr list --state open`)")


def open_prs(ctx: Context) -> list[dict[str, object]]:
    """Every open PR, oldest first; a listing past :data:`MAX_PAGES` pages is refused, never cut."""
    prs: list[dict[str, object]] = []
    for page in range(1, MAX_PAGES + 1):
        path = (f"repos/{ctx.repo}/pulls?state=open&sort=created&direction=asc&per_page={PER_PAGE}"
                f"&page={page}")
        batch = as_list(ctx.gh.json(path, jq=JQ, ttl=TTL_LIVE_SECONDS), f"open PR listing page {page}")
        prs += batch
        if len(batch) < PER_PAGE:
            return prs
    raise MeasureError("gh api pulls", f"more than {MAX_PAGES * PER_PAGE} open PRs; the listing is refused, never cut")


def grade(now: datetime, bound: int, prs: list[dict[str, object]]) -> Row:
    """Grade the complete oldest-first listing ``prs`` against ``bound``."""
    if not prs:
        return Row(ROW, SECTION, Status.PASS, "no open PR", target(bound))
    missing = [pr.get("number") for pr in prs if not isinstance(pr.get("draft"), bool)]
    if missing:  # a missing flag is incomplete evidence, never a non-draft
        raise MeasureError("open PR listing", f"PR(s) {missing} carry no boolean `draft`; drafts cannot be counted")
    count, under = len(prs), len(prs) < bound
    drafts = sum(1 for pr in prs if pr["draft"] is True)
    oldest = prs[0]
    age = (now - parse_instant(str(oldest.get("created_at")))).total_seconds() / 3600
    value = (f"{count} open ({'under' if under else 'NOT under'} {bound}), {drafts} drafts; "
             f"oldest #{oldest.get('number')} {oldest.get('title')}: {age:.1f} h old")
    if under:
        return Row(ROW, SECTION, Status.PASS, value, target(bound))
    return Row(ROW, SECTION, Status.FAIL, value, target(bound), (), action(bound))


def build(ctx: Context, bound: int) -> Row:
    return grade(ctx.now, bound, open_prs(ctx))
