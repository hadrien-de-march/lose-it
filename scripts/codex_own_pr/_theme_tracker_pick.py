"""Bounded reads for the theme tracker append path (hstack#6659).

Measured in QTP on 2026-12-17: 112 open trackers of one theme. The append path read EVERY open tracker, with its
comments and its closing PRs, and every exact-title tracker again, open or closed, to find a round already posted.
All of it ran under the theme lock, at about 2-3 s per ``gh`` call, so one deferral held the lock for over 20 minutes.
Every other deferral of the theme queued behind it, money-at-risk fixes included.

This module keeps those reads bounded, whatever the number of trackers:

* :func:`holder_numbers` finds the trackers already holding a parent's section with ONE search. The search is of
  the comments, for the section heading ``## Parent #<pr>``, in every state; the exact title is filtered here.
  It replaces the full read of every tracker of the title. The newest-first pick then re-reads the chosen tracker,
  which covers a round posted after the search index was last updated.
* :data:`PICK_READS` bounds the newest-first pick: the section joins the newest open, unsealed tracker with room
  among the newest few. When none of them has room, a new tracker is filed, as the 16 KB cap rules.
* :func:`any_older_sealed` answers ``link_seals``'s one question, "is any older open tracker sealed?". It reads the
  older trackers oldest first, where the seal order puts a seal, and stops at the first sealed one.
* :class:`AppendPlan` carries the reads made BEFORE the theme lock, so the locked pass re-reads only the chosen
  tracker.

Stdlib only, like its siblings.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from _deferral_theme_sections import open_titled_numbers, tracker_sealers

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

GhRunner = Callable[[Sequence[str]], str]

#: How many open trackers the newest-first pick reads at most, newest first. A theme past the 16 KB cap rolls to a
#: new tracker, so the newest few are the only ones that can still have room; reading all of them was the 20-minute
#: hold of hstack#6659.
PICK_READS = 4
#: One search page of trackers holding a parent's section; a full page is refused, never read as complete.
HOLDER_SEARCH_LIMIT = 100


@dataclass(frozen=True)
class AppendPlan:
    """What the reads before the theme lock found: the round already *recorded* on a tracker, else the tracker
    *chosen* for it (``None`` files one) and the *newest* open tracker listed then, which the locked pass compares
    against its own listing. :data:`REPICK` makes the locked pass pick again from the listing."""

    recorded: int | None
    chosen: int | None
    newest: int | None


#: A plan no listing matches: the locked pass picks again, newest first (after a post that did not count).
REPICK = AppendPlan(recorded=None, chosen=None, newest=-1)


def holder_query(parent: int) -> str:
    """The search for the trackers holding a ``## Parent #<parent>`` section, in their comments."""
    return f'"Parent #{parent}" in:comments'


def holder_numbers(run_gh: GhRunner, *, repo: str, title: str, parent: int) -> list[int]:
    """The issues titled exactly *title*, OPEN or CLOSED, whose comments name parent #*parent*, newest first: ONE
    search, never a read of every tracker. An unreadable, malformed or full answer raises
    :class:`OrchestrateDeferError` naming the query: "could not search" is never read as "not posted", which would
    post the round twice."""
    query = holder_query(parent)
    where = f"the search {query!r} of {repo}"
    raw = run_gh(["issue", "list", "--repo", repo, "--state", "all", "--search", query,
                  "--json", "number,state,title", "--limit", str(HOLDER_SEARCH_LIMIT)])
    try:
        rows = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(f"{where} answered no JSON: {raw[:160]!r}") from exc
    if not isinstance(rows, list):
        raise OrchestrateDeferError(f"{where} answered {str(rows)[:160]!r}, not a list")
    if len(rows) >= HOLDER_SEARCH_LIMIT:
        raise OrchestrateDeferError(f"{where} filled its {HOLDER_SEARCH_LIMIT}-row page: the answer may be incomplete")
    numbers = (_titled_number(row, title, where) for row in rows)
    return sorted({number for number in numbers if number is not None}, reverse=True)


def _titled_number(row: object, title: str, where: str) -> int | None:
    """A search row's number when it is titled exactly *title*; a row with no integer number or title is refused."""
    number = row.get("number") if isinstance(row, Mapping) else None
    if not isinstance(row, Mapping) or isinstance(number, bool) or not isinstance(number, int):
        raise OrchestrateDeferError(f"{where} returned a row with no integer number: {row!r:.160}")
    if not isinstance(row.get("title"), str):
        raise OrchestrateDeferError(f"{where} returned #{number} with no title: {row!r:.160}")
    return number if row["title"] == title else None


def any_older_sealed(
    run_gh: GhRunner, *, repo: str, title: str, tracker: int, permission_for: Callable[[str], str],
    void_of: Callable[[int, Sequence[Mapping[str, object]]], frozenset[int]],
) -> bool:
    """Whether an OPEN tracker titled *title* older than *tracker* is sealed: ``link_seals``'s question
    (``successor_holders(older_sealed(...))`` is not empty), read oldest first and stopping at the first sealed one,
    since seals land oldest first. The answer is the same; only the number of trackers read changes."""
    for number in open_titled_numbers(run_gh, repo=repo, title=title):
        if number >= tracker:
            return False
        if tracker_sealers(run_gh, repo=repo, number=number, permission_for=permission_for, void_of=void_of):
            return True
    return False
