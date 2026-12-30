"""The remaining-scope rule: a task or a finding open past ``remaining_scope_days`` says what is left to do.

Its owner posts one comment a reader (and this module) can find:

* a line that opens with ``Remaining scope`` (a heading mark or emphasis before it is fine), then numbered items
  (``1.`` or ``1)``), inline on that line or one per line up to the next bold or heading line, each naming its PR
  (``#N``, a pull URL, ``PR 2``, ``planned PR``) on the item or before the first one (``Remaining scope, one PR
  each:``); "No PR open" names none; or
* a line that opens with ``Resolution evidence``, the comment naming the merged PR (``#N`` or a pull URL) and its SHA.

Alarms, outages and trackers are not bound: they close through their channel or their follow-up PR.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from . import gh_read
from .model import Issue, Kind, Source, classify

SCOPE_KINDS: Final = frozenset({Kind.TASK, Kind.FINDING})
_HEADING: Final = re.compile(r"^[\s>*_#]*(remaining scope|resolution evidence)\b", re.IGNORECASE)
_SECTION_END: Final = re.compile(r"^\s*(\*\*|#)")
_ITEM: Final = re.compile(r"^\s*(\d+)[.)]\s+\S")
#: An item numbered inline, after a space, ``:`` or ``;`` (``1. x; 2. y``); ``re.split`` keeps its number.
_INLINE_ITEM: Final = re.compile(r"(?:^|(?<=[\s;:]))(\d+)[.)]\s+")
_PR: Final = re.compile(r"#\d+|/pull/\d+|\bPRs?\s+\d+\b|\b(?:planned|one|own|its|a|new|follow-up|separate)\s+PRs?\b",
                        re.IGNORECASE)
#: A whole number: the digits that open a commit (``#1234567abcdef0``) name no PR.
_MERGED_PR: Final = re.compile(r"(?:#|/pull/)\d+(?![0-9A-Za-z])")
_SHA: Final = re.compile(r"\b[0-9a-f]{7,40}\b")
NO_HEADING: Final = "no comment opens a `Remaining scope` or `Resolution evidence` line"


@dataclass(frozen=True)
class ScopeReading:
    issue: Issue
    source: Source
    age_days: float
    #: ``None``: the scope is stated; else why it is not.
    problem: str | None


def _items(lines: list[str], heading: int) -> tuple[str, list[tuple[str, str]]]:
    """The heading's own text and the numbered items of its section, inline ones first."""
    parts = _INLINE_ITEM.split(lines[heading])
    items = list(zip(parts[1::2], parts[2::2], strict=True))
    for line in lines[heading + 1:]:
        found = _ITEM.match(line)
        if found:
            items.append((found.group(1), line))
        elif _SECTION_END.match(line):
            break
    return parts[0], items


def _remaining_scope(lines: list[str], heading: int) -> str | None:
    head, items = _items(lines, heading)
    if not items:
        return "its `Remaining scope` line is followed by no numbered item"
    if _PR.search(head):
        return None
    bare = [number for number, text in items if not _PR.search(text)]
    return f"its `Remaining scope` item(s) {', '.join(bare)} name no PR" if bare else None


def _resolution(text: str) -> str | None:
    """A PR reference's own digits are never read as the SHA beside it."""
    refs = [found.span() for found in _MERGED_PR.finditer(text)]
    shas = [found.span() for found in _SHA.finditer(text)]
    if refs and any(all(end <= start or stop <= begin for start, stop in refs) for begin, end in shas):
        return None
    return "its `Resolution evidence` names no merged PR (#N) and SHA"


def comment_problem(body: str) -> str | None:
    """``None`` when this comment states the remaining scope or the resolution evidence; else why it does not."""
    lines, problem = body.splitlines(), NO_HEADING
    for index, line in enumerate(lines):
        found = _HEADING.match(line)
        if found is None:
            continue
        remaining = found.group(1).lower() == "remaining scope"
        answer = _remaining_scope(lines, index) if remaining else _resolution("\n".join(lines[index:]))
        if answer is None:
            return None
        problem = answer
    return problem


def thread_problem(issue: Issue) -> str | None:
    """``None`` when any comment read states it; else the newest attempt's problem, or that there was none."""
    problems = [comment_problem(comment.body) for comment in reversed(issue.comments)]
    if None in problems:
        return None
    return next((problem for problem in problems if problem != NO_HEADING), NO_HEADING)


def bound(open_now: list[Issue], sources: tuple[Source, ...], now: datetime, days: int) -> list[tuple[Issue, Source]]:
    """The open tasks and findings older than ``days``, oldest first, each with its source."""
    old = [issue for issue in open_now if now - issue.created_at > timedelta(days=days)]
    pairs = [(issue, classify(issue, sources)) for issue in sorted(old, key=lambda row: (row.created_at, row.number))]
    return [(issue, source) for issue, source in pairs if source is not None and source.kind in SCOPE_KINDS]


def readings(pairs: list[tuple[Issue, Source]], now: datetime, whole: Callable[[Issue], Issue]) -> list[ScopeReading]:
    """One reading per bound issue. ``whole`` re-reads a thread whose newest comments alone do not state the scope."""
    found = []
    for issue, source in pairs:
        problem = thread_problem(issue)
        if problem is not None and issue.comment_count > len(issue.comments):
            problem = thread_problem(whole(issue))
        found.append(ScopeReading(issue, source, (now - issue.created_at).total_seconds() / 86400, problem))
    return found


def measure(repo: str, pairs: list[tuple[Issue, Source]], graphql: gh_read.GraphQL,
            now: datetime) -> list[ScopeReading]:
    """:func:`readings` of the ``bound`` pairs, their comments read from GitHub now."""
    talked = gh_read.with_comments(repo, [issue for issue, _source in pairs], graphql)
    return readings([(issue, source) for issue, (_unread, source) in zip(talked, pairs, strict=True)], now,
                    lambda issue: gh_read.with_whole_thread(repo, issue, graphql))
