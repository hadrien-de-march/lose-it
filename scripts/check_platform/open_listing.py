"""The board's ONE listing of the repository's open pull requests, read once per run for ``programmes``,
``merge_flow_open_prs`` and ``github_branches``: one GraphQL page per 100 open PRs, one point each. (The open ISSUES
have theirs in ``issue_flow_rows``.)

A listing that holds fewer or more PRs than GitHub's own ``totalCount`` is read again, :data:`READS` times in all, then
refused: a PR closed between two pages is still among those read. No failure is kept, so the next section asks for
itself. ``merge_flow_dirty`` keeps its own read: GitHub computes a conflict after
each push, so an answer from earlier in the run would be an older one.
"""

from __future__ import annotations

from typing import Final

from check_platform.context import TTL_LIVE_SECONDS, Context, as_list
from check_platform.reviews_listing import as_object, fail, nodes_and_cursor
from check_platform.rows import MeasureError

KEY: Final = "open-prs:v2"
PAGE: Final = 100
MAX_PAGES: Final = 20
#: Times a listing that disagrees with its own total is read whole: PRs open and close while its pages are read.
READS: Final = 3
QUERY: Final = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $after, orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount
      nodes { number title body createdAt isDraft headRefName baseRefName }
      pageInfo { hasNextPage endCursor }
    }
    newest: pullRequests(last: 1) { nodes { number } }
  }
}
"""
PR = dict[str, object]


def _whole(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise fail(f"{what} is {value!r}, not an integer")
    return value


def _page(ctx: Context, after: str | None) -> dict[str, object]:
    owner, name = ctx.repo.split("/", 1)
    answer = as_object(ctx.gh.graphql_uncached(QUERY, {"owner": owner, "name": name,
                                                       **({"after": after} if after else {})}), "the open PR listing")
    if answer.get("errors"):
        raise fail(f"the open PR listing answered errors: {str(answer['errors'])[:200]}")
    return as_object(as_object(answer.get("data"), "data").get("repository"), "data.repository")


def _too_many(pages: int) -> MeasureError:
    return fail(f"the open PR listing takes more than {pages} page(s) of {PAGE}; it is refused, never cut")


def _pass(ctx: Context, pages: int) -> tuple[dict[int, PR], int, int, int]:
    """The PRs by number, the total given with the last page, the newest PR's number (open or not) at the first, and
    how many pages were read."""
    found: dict[int, PR] = {}
    newest, after = 0, None
    for page in range(pages):
        repository = _page(ctx, after)
        listing = as_object(repository.get("pullRequests"), "open PR listing")
        nodes, after = nodes_and_cursor(listing, "open PR listing")
        found |= {_whole(node.get("number"), "an open PR's number"): node for node in nodes}
        if page == 0:
            last = as_list(as_object(repository.get("newest"), "newest PR").get("nodes"), "newest PR")
            newest = max((_whole(node.get("number"), "the newest PR's number") for node in last), default=0)
        if after is None:
            return found, _whole(listing.get("totalCount"), "the open PR listing's totalCount"), newest, page + 1
    raise _too_many(pages)


def _read(ctx: Context, pages: int) -> dict[str, object]:
    for _ in range(READS):
        found, total, newest, read = _pass(ctx, pages)
        if len(found) == total:
            return {"prs": list(found.values()), "newest": max([newest, *found]), "pages": read}
    raise fail(f"the open PR listing disagreed with GitHub's own count {READS} times in a row, last with {len(found)} "
               f"PRs read and {total} counted; it is refused, never used")


def _kept(ctx: Context, pages: int) -> tuple[list[PR], int]:
    kept = as_object(ctx.gh.remember(KEY, TTL_LIVE_SECONDS, lambda: _read(ctx, pages)), "the kept open PR listing")
    # Kept by a reader that takes more pages than this one: refused as this reader's own read would have been.
    if _whole(kept.get("pages"), "the kept open PR listing's page count") > pages:
        raise _too_many(pages)
    return as_list(kept.get("prs"), "the kept open PR listing"), _whole(kept.get("newest"), "the kept newest PR")


def open_prs(ctx: Context) -> list[PR]:
    """Every open PR, oldest first: ``number title body createdAt isDraft headRefName baseRefName``."""
    return _kept(ctx, MAX_PAGES)[0]


def open_prs_and_newest(ctx: Context, pages: int) -> tuple[list[PR], int]:
    """:func:`open_prs`, refused past ``pages`` pages of 100, and the repository's newest PR number at that read."""
    return _kept(ctx, pages)
