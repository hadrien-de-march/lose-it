"""Row ``merge_flow_open_prs``: the open PRs against the goal "Merges flow: < N open PRs", graded.

Programme qtp-reference-2026-12, row a35, ported from the reference's ``merge_flow_open`` (the reference wins). Its
KPI goal table quoted an ungraded count of this row, so 17 open PRs read PASS: the row grades it. Drafts count (the
goal does not exclude them); the cell says how many there are. ``N`` is ``merge_flow.open_pr_bound`` (default 10).

Reads: the board's shared listing (:mod:`open_listing`), oldest first. One that disagrees with GitHub's own count, or
is longer than its page bound, is refused (UNKNOWN), never cut into a partial count.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from check_platform.context import Context, parse_instant
from check_platform.open_listing import open_prs
from check_platform.rows import MeasureError, Row, Status

ROW: Final = "merge_flow_open_prs"
SECTION: Final = "merge_flow"


def target(bound: int) -> str:
    return f"< {bound} open PRs, drafts included (merge_flow.open_pr_bound)"


def action(bound: int) -> str:
    return ("merge the ready PRs first, drive each owned PR to merge, then finish or close idle drafts until under "
            f"{bound} open (`gh pr list --state open`)")


def grade(now: datetime, bound: int, prs: list[dict[str, object]]) -> Row:
    """Grade the complete oldest-first listing ``prs`` against ``bound``."""
    if not prs:
        return Row(ROW, SECTION, Status.PASS, "no open PR", target(bound))
    missing = [pr.get("number") for pr in prs if not isinstance(pr.get("isDraft"), bool)]
    if missing:  # a missing flag is incomplete evidence, never a non-draft
        raise MeasureError("open PR listing", f"PR(s) {missing} carry no boolean `isDraft`; drafts cannot be counted")
    count, under = len(prs), len(prs) < bound
    drafts = sum(1 for pr in prs if pr["isDraft"] is True)
    oldest = prs[0]
    age = (now - parse_instant(str(oldest.get("createdAt")))).total_seconds() / 3600
    value = (f"{count} open ({'under' if under else 'NOT under'} {bound}), {drafts} drafts; "
             f"oldest #{oldest.get('number')} {oldest.get('title')}: {age:.1f} h old")
    if under:
        return Row(ROW, SECTION, Status.PASS, value, target(bound))
    return Row(ROW, SECTION, Status.FAIL, value, target(bound), (), action(bound))


def build(ctx: Context, bound: int) -> Row:
    return grade(ctx.now, bound, open_prs(ctx))
