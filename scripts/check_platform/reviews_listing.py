"""The ``reviews`` section's merged-PR listing (hstack#5237) and the GraphQL connection readers its reader shares.

The window is asked by MERGE time. Asked by update time, as until January 2027, anything that touches old PRs fills it:
deleting a PR's head branch updates the PR, so a clean-up of 2,564 dead branches put 5,113 PRs into one week's window.

One GitHub search serves at most 1,000 results and says how many there are (hstack#5237), so a span that holds more is
halved until each half fits: no cap on the merges of a window, and one call while they fit in one page. The window has
an end, so a merge during the walk moves no page, and a later update moves none either. A search that serves fewer PRs
than it counts is refused, never taken as whole.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from functools import partial

from check_platform.context import TTL_SETTLED_SECONDS, Context, parse_instant
from check_platform.rows import MeasureError

COMMAND = "gh api graphql"
WINDOW_DAYS = 7
#: Pages followed per PR's comments (100 each); more is refused as partial.
MAX_PAGES = 10
#: What one GitHub search serves, whatever it counts.
SEARCH_SERVES = 1_000
#: A span this short is not halved again: a search knows whole seconds.
SHORTEST = timedelta(seconds=2)
#: The listing's cache key: the window's merged PRs with their merge and update times, kept
#: :data:`TTL_SETTLED_SECONDS`. v1 carried no update time, which a PR's kept record is keyed by (hstack#6447).
LISTING_KEY = f"reviews-merged:v2:{WINDOW_DAYS}d"
LISTING = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 100, after: $after) {
    issueCount
    nodes { ... on PullRequest { number mergedAt updatedAt } }
    pageInfo { hasNextPage endCursor }
  }
}
"""


def fail(detail: str) -> MeasureError:
    return MeasureError(COMMAND, detail)


def as_object(value: object, what: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise fail(f"{what} is missing or not an object")
    return value


def objects(connection: object, what: str) -> list[dict[str, object]]:
    nodes = as_object(connection, what).get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(node, dict) for node in nodes):
        raise fail(f"{what}.nodes is not a list of objects")
    return nodes


def page_info(connection: object, what: str) -> tuple[bool, object]:
    """``hasNextPage`` and ``endCursor``; a page that does not say whether another follows is never the last."""
    info = as_object(as_object(connection, what).get("pageInfo"), f"{what}.pageInfo")
    more = info.get("hasNextPage")
    if not isinstance(more, bool):
        raise fail(f"{what}.pageInfo.hasNextPage is missing or not a boolean ({more!r}); the read may be partial")
    return more, info.get("endCursor")


def nodes_and_cursor(connection: object, what: str) -> tuple[list[dict[str, object]], str | None]:
    """A connection's nodes and the cursor of its next page (None on the last)."""
    nodes, (more, cursor) = objects(connection, what), page_info(connection, what)
    if not more:
        return nodes, None
    if not isinstance(cursor, str) or not cursor:
        raise fail(f"{what} has a next page but no usable cursor ({cursor!r})")
    return nodes, cursor


def whole(connection: object, what: str, overflow: str) -> list[dict[str, object]]:
    """A connection read in one page, whose query asks no cursor: a next page is refused naming its own limit."""
    nodes, (more, _) = objects(connection, what), page_info(connection, what)
    if more:
        raise fail(overflow)
    return nodes


def _listed(node: dict[str, object]) -> tuple[int, str, str]:
    """A listing node's number, merge time and update time; a node lacking one makes the listing unreadable."""
    number, merged, updated = node.get("number"), node.get("mergedAt"), node.get("updatedAt")
    if isinstance(number, bool) or not isinstance(number, int) or not isinstance(merged, str) or not isinstance(
            updated, str):
        raise fail(f"a merged-PR listing node lacks its number, mergedAt or updatedAt; the listing is unreadable: "
                   f"{node!r}"[:300])
    parse_instant(merged)
    parse_instant(updated)
    return number, merged, updated


def _page(ctx: Context, asked: str, after: str | None) -> tuple[int, dict[int, tuple[str, str]], str | None]:
    """One page: how many PRs the search counts, those it serves with their merge and update times, the next cursor."""
    variables: dict[str, str | bool] = {"q": asked, **({"after": after} if after else {})}
    answer = as_object(ctx.gh.graphql_uncached(LISTING, variables), "answer")
    found = as_object(as_object(answer.get("data"), "data").get("search"), "merged-PR search")
    count = found.get("issueCount")
    if type(count) is not int:
        raise fail(f"the merged-PR search carries no integer issueCount ({count!r})")
    nodes, cursor = nodes_and_cursor(found, "merged-PR search")
    return count, {number: (at, updated) for number, at, updated in map(_listed, nodes)}, cursor


def _span(ctx: Context, start: datetime, end: datetime) -> dict[int, tuple[str, str]]:
    """Every PR merged from ``start`` to ``end``, both included, with its merge and update times."""
    first, last = (f"{at:%Y-%m-%dT%H:%M:%SZ}" for at in (start, end))
    asked = f"repo:{ctx.repo} is:pr is:merged merged:{first}..{last} sort:created-asc"
    count, merged, cursor = _page(ctx, asked, None)
    if count > SEARCH_SERVES:
        if end - start <= SHORTEST:
            raise fail(f"{count:,} PRs merged from {first} to {last}, over the {SEARCH_SERVES:,} "
                       "that one search serves")
        middle = start + (end - start) / 2
        halves = _span(ctx, start, middle) | _span(ctx, middle, end)
        if len(halves) < count:  # the PRs, not the two counts: the middle second is in both halves
            raise fail(f"the search counts {count:,} PRs merged from {first} to {last} and its halves served "
                       f"{len(halves):,}; the listing would be partial")
        return halves
    for _ in range(SEARCH_SERVES // 100):
        if cursor is None:
            break
        counted, more, cursor = _page(ctx, asked, cursor)
        count = max(count, counted)
        merged |= more
    if cursor is not None or len(merged) < count:
        raise fail(f"the search counts {count:,} PRs merged from {first} to {last} and served {len(merged):,}"
                   f"{'' if cursor is None else ' without an end'}; the listing would be partial")
    return merged


def _listing(ctx: Context, since: datetime) -> list[list[object]]:
    """Every PR merged since ``since`` as ``[number, mergedAt, updatedAt]``, newest merge first, as JSON the cache
    keeps."""
    merged = _span(ctx, since.astimezone(UTC), ctx.now.astimezone(UTC))
    return [[number, *times] for number, times in sorted(merged.items(), key=lambda item: item[1], reverse=True)]


def merged_since(ctx: Context) -> list[tuple[int, str]]:
    """The PRs merged in the window, newest merge first, each with its ``updatedAt``."""
    since = ctx.now - timedelta(days=WINDOW_DAYS)
    listed = ctx.gh.remember(LISTING_KEY, TTL_SETTLED_SECONDS, partial(_listing, ctx, since))
    if not isinstance(listed, list) or not all(
            isinstance(item, list) and len(item) == 3 and type(item[0]) is int
            and all(isinstance(at, str) for at in item[1:]) for item in listed):
        raise fail(f"the cached merged-PR listing ({LISTING_KEY}) is not a list of [number, mergedAt, updatedAt] "
                   "entries; delete the board's cache.json")
    return [(number, updated) for number, at, updated in listed if parse_instant(at) >= since]
