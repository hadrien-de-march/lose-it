"""The newest merged PRs, which the ``ci`` section reads its lanes from.

One page of the closed PRs by UPDATE time holds them while nothing but merges and comments updates PRs. Deleting the
head branches of old PRs updates those too, and after a clean-up of thousands such a page holds old merges only, which
would be graded as the newest. So the page counts only when it proves itself: a PR it does not hold was last updated
before the page's last one, hence merged before it. When the sample is not newer than that, it is taken from the
week's merges by merge time (``reviews_listing``).
"""

from __future__ import annotations

from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS, Context, as_list, parse_instant
from check_platform.reviews_listing import merged_since

MAX_PR_SAMPLE = 15
PAGE_SIZE = 40
PULLS_JQ = "[.[]|{number,merged_at,updated_at,sha:.head.sha}]"
HEAD_JQ = "{number,merged_at,sha:.head.sha}"
Heads = list[dict[str, object]]


def _newest(rows: Heads, count: int) -> Heads:
    return sorted((row for row in rows if row["merged_at"] is not None), key=lambda row: str(row["merged_at"]),
                  reverse=True)[:count]


def _proven(rows: Heads, sample: Heads, count: int) -> bool:
    """Whether no PR outside ``rows`` can belong to ``sample``: the page holds every closed PR, or the sample is full
    and its oldest merge is not older than the page's last update."""
    if len(rows) < PAGE_SIZE:
        return True
    return len(sample) == count and parse_instant(str(sample[-1]["merged_at"])) >= parse_instant(
        str(rows[-1]["updated_at"]))


def merged_heads(ctx: Context) -> Heads:
    """The ``--prs`` most recently merged PRs, newest merge first."""
    count = max(1, min(ctx.pr_sample, MAX_PR_SAMPLE))
    rows = as_list(ctx.gh.json(f"repos/{ctx.repo}/pulls?state=closed&sort=updated&direction=desc&per_page={PAGE_SIZE}",
                               jq=PULLS_JQ, ttl=TTL_LIVE_SECONDS), "merged PR listing")
    sample = _newest(rows, count)
    if _proven(rows, sample, count):
        return sample
    return [_head(ctx, number) for number, _ in merged_since(ctx)[:count]]


def _head(ctx: Context, number: int) -> dict[str, object]:
    head = ctx.gh.json(f"repos/{ctx.repo}/pulls/{number}", jq=HEAD_JQ, ttl=TTL_SETTLED_SECONDS)
    return as_list([head], f"PR #{number}")[0]
