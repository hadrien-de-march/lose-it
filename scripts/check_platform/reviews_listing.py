"""The ``reviews`` section's merged-PR listing (hstack#5237) and the GraphQL connection readers its reader shares.

Until hstack#5237 the window was ONE GitHub search (``is:merged merged:>=<day>``), and a search serves at most 1,000
results: a consumer merging more than 1,000 PRs a week (QTP merged 967 in the week to 2026-11-27) could never list
its window. The listing now pages ``repository.pullRequests(states: MERGED)`` by update time, newest first, which has
no such cap, until a page reaches a PR last updated before the window opened: a PR's merge updates it, so every PR
merged since then was updated since then too.

A walk over several pages is no snapshot: a PR updated while it runs moves above the cursor and is never served. So a
walk of more than one page is followed by another from the top, down to the newest update its own first page served,
until one walk fits in a single page, which is one consistent answer. Every walk counts against one budget of
:data:`LISTING_MAX_PAGES` pages, and a listing that would pass it is refused naming the cap, never cut.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from functools import partial

from check_platform.context import TTL_SETTLED_SECONDS, Context, parse_instant
from check_platform.rows import MeasureError

COMMAND = "gh api graphql"
WINDOW_DAYS = 7
#: Pages followed per PR's comments (100 each); more is refused as partial.
MAX_PAGES = 10
#: Pages of 100 PRs one listing may read, every walk included: 5,000 PRs updated in the window, at 1 point each.
LISTING_MAX_PAGES = 50
#: The listing's cache key: the window's merged PRs with their merge and update times, kept
#: :data:`TTL_SETTLED_SECONDS`. v1 carried no update time, which a PR's kept record is keyed by (hstack#6447).
LISTING_KEY = f"reviews-merged:v2:{WINDOW_DAYS}d"
LISTING = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: MERGED, orderBy: {field: UPDATED_AT, direction: DESC}, first: 100, after: $after) {
      nodes { number mergedAt updatedAt }
      pageInfo { hasNextPage endCursor }
    }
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


def _walk(ctx: Context, floor: datetime, budget: int) -> tuple[dict[int, tuple[str, str]], datetime | None, int]:
    """One walk down to the first page reaching a PR updated before ``floor``: every PR it served with its merge and
    update times, the newest update its first page served (None when nothing is merged), and the pages it read."""
    owner, _, name = ctx.repo.partition("/")
    variables: dict[str, str | bool] = {"owner": owner, "name": name}
    merged: dict[int, tuple[str, str]] = {}
    top: datetime | None = None
    for page in range(1, budget + 1):
        answer = as_object(ctx.gh.graphql_uncached(LISTING, variables), "answer")
        repo = as_object(as_object(answer.get("data"), "data").get("repository"), "repository")
        nodes, cursor = nodes_and_cursor(repo.get("pullRequests"), "merged pullRequests")
        listed = [_listed(node) for node in nodes]
        merged.update((number, (at, updated)) for number, at, updated in listed)
        times = [parse_instant(updated) for _, _, updated in listed]
        top = top or max(times, default=None)
        if cursor is None or any(at < floor for at in times):
            return merged, top, page
        variables["after"] = cursor
    raise fail(f"the merged-PR listing reached its cap of {LISTING_MAX_PAGES} pages ({LISTING_MAX_PAGES * 100} PRs) "
               f"before the PRs last updated before {floor:%Y-%m-%dT%H:%M:%SZ}; it would be partial")


def _listing(ctx: Context, since: datetime) -> list[list[object]]:
    """Every PR merged since ``since`` as ``[number, mergedAt, updatedAt]``, newest merge first, as JSON the cache
    keeps; a PR two walks served keeps the later walk's update time."""
    merged, top, pages = _walk(ctx, since, LISTING_MAX_PAGES)
    spent = pages
    while pages > 1 and top is not None:  # a PR updated during that walk sits above its newest update
        more, newer, pages = _walk(ctx, top, LISTING_MAX_PAGES - spent)
        merged.update(more)
        spent, top = spent + pages, newer or top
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
