"""Board pages through check-platform's counted, cached GitHub reader; no issue fallback."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import board_page

from check_platform.context import TTL_LIVE_SECONDS, Context
from check_platform.rows import MeasureError

WEEKLY_WITH_GRACE = timedelta(days=8)


def read(ctx: Context, name: str) -> board_page.BoardPage:
    """Read and validate a page, naming the board on missing or unreadable evidence."""
    where = board_page.page_url(ctx.repo, name)
    try:
        payload = ctx.gh.json(board_page.contents_endpoint(ctx.repo, name), ttl=TTL_LIVE_SECONDS)
        return replace(board_page.parse_contents(name, payload), html_url=where)
    except (MeasureError, board_page.BoardPageError) as exc:
        raise MeasureError(where, f"board page {board_page.page_path(name)} is missing or unreadable: {exc}") from exc


def published_line(ctx: Context, page: board_page.BoardPage) -> tuple[bool, str]:
    """A weekly page is fresh for seven days plus one day of scheduling grace."""
    age = ctx.now - page.published_at
    if age < timedelta(0):
        raise MeasureError(page.html_url, f"board page {page.name}: published_at is in the future")
    return age <= WEEKLY_WITH_GRACE, f"page published {ctx.when(page.published_at)} ({age.total_seconds() / 86400:.1f} d ago)"
