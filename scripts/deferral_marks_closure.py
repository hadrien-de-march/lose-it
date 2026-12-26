#!/usr/bin/env python3
"""Whether a closed THEME tracker's own done marks account for its closure, for ``audit_deferral_trackers``.

Medium Defer Watchdog marks a tracker's sections done when the follow-up that fixed them merges, and closes the
tracker itself once every section is marked. GitHub records no closing reference for that, so the audit reported it
as a dropped deferral. The marks are read here with the watchdog's own reader (``void_checked_section_state``): a mark
counts only under the watchdog's token, for exactly the section it names, and a section posted after it stays open.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable

from _deferral_theme_sections import ThemeSectionError, is_theme_tracker, repo_permission
from _theme_void_bodies import void_checked_section_state
from deferral_audit_fields import AuditError

#: One permission reader per repository, so an audit of many trackers asks about each author once.
_permission_on = functools.lru_cache(maxsize=None)(repo_permission)


def every_section_marked_done(run_gh: Callable[[list[str]], str], repo: str, number: int) -> str | None:
    """What the marks prove when they cover every counted section of theme tracker ``repo#number``, else ``None``.

    ``None`` too for a tracker of one pull request and for one with no counted section: neither has marks to read.
    An answer that cannot be read, or a section by an author who may not write, is an ``AuditError``.
    """
    title, body, comments = _tracker(run_gh, repo, number)
    if not is_theme_tracker(title, body):
        return None
    try:
        state = void_checked_section_state(comments, _permission_on(repo), run_gh=run_gh, repo=repo, tracker=number)
    except ThemeSectionError as exc:
        raise AuditError(f"{repo}#{number}: its done marks cannot be read: {exc}") from exc
    if not state.counted or state.open_sections:
        return None
    return f"all {len(state.counted)} counted section(s) marked done"


def _tracker(run_gh: Callable[[list[str]], str], repo: str, number: int) -> tuple[str, str, list[dict[str, object]]]:
    """The tracker's title, body and every comment, or an ``AuditError`` naming what came back instead."""
    raw = run_gh(["issue", "view", str(number), "--repo", repo, "--json", "number,title,body,comments"])
    try:
        row = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise AuditError(f"{repo}#{number}: `gh issue view` printed no JSON: {raw[:160]!r}") from exc
    found = row if isinstance(row, dict) and row.get("number") == number else {}
    title, body, comments = found.get("title"), found.get("body"), found.get("comments")
    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(comments, list) \
            or not all(isinstance(comment, dict) for comment in comments):
        raise AuditError(f"{repo}#{number}: `gh issue view` gave no readable title, body and comment list: "
                         f"{raw[:160]!r}")
    return title, body, comments
