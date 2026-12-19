"""Bounded reads for the theme tracker append path (hstack#6659).

Measured in QTP on 2026-12-17: 112 open trackers of one theme. The append path read EVERY open tracker, with its
comments and its closing PRs, and every exact-title tracker again, open or closed, to find a round already posted.
All of it ran under the theme lock, at about 2-3 s per ``gh`` call, so one deferral held the lock for over 20 minutes.
Every other deferral of the theme queued behind it, money-at-risk fixes included.

This module keeps those reads bounded, whatever the number of trackers:

* :func:`holder_numbers` finds the trackers already holding a parent's section with ONE read of the parent's
  timeline: a section's ``## Parent #<pr>`` heading cross-references the parent, in every state; the exact title is
  filtered here. It replaces the full read of every tracker of the title, and GitHub's issue search, whose
  30-a-minute limit starved every deferral of a consumer on 2026-12-19. The newest-first pick then re-reads the
  chosen tracker, which covers a round whose reference GitHub has not recorded yet.
* :data:`PICK_READS` bounds the newest-first pick: the section joins the newest open, unsealed tracker with room
  among the newest few. When none of them has room, a new tracker is filed, as the 16 KB cap rules.
* :func:`any_older_sealed` answers ``link_seals``'s one question, "is any older open tracker sealed?". It reads the
  older trackers oldest first, where the seal order puts a seal, and stops at the first sealed one.
* :class:`AppendPlan` carries the reads made BEFORE the theme lock, so the locked pass re-reads only the chosen
  tracker.

Stdlib only, like its siblings.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from _deferral_theme_sections import open_titled_numbers, tracker_sealers

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._tracker_listing import parent_references, refusals_as

GhRunner = Callable[[Sequence[str]], str]

#: How many open trackers the newest-first pick reads at most, newest first. A theme past the 16 KB cap rolls to a
#: new tracker, so the newest few are the only ones that can still have room; reading all of them was the 20-minute
#: hold of hstack#6659.
PICK_READS = 4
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


def holder_rows(run_gh: GhRunner, *, repo: str, title: str, parent: int) -> list[tuple[int, str]]:
    """``(number, state)`` of every issue titled exactly *title*, OPEN or CLOSED, that references parent #*parent*,
    newest first: ONE read of the parent's timeline (``_tracker_listing.parent_references``), never a search (search
    has its own 30-a-minute limit and a lagging index). A section comment's ``## Parent #<pr>`` heading is such a
    reference. An unreadable or malformed answer raises :class:`OrchestrateDeferError`: "could not read" is never
    "not posted", which would post the round twice."""
    with refusals_as(OrchestrateDeferError):
        return parent_references(run_gh, repo=repo, title=title, parent=parent)


def holder_numbers(run_gh: GhRunner, *, repo: str, title: str, parent: int) -> list[int]:
    """The issues of :func:`holder_rows`, newest first."""
    return [number for number, _state in holder_rows(run_gh, repo=repo, title=title, parent=parent)]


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
