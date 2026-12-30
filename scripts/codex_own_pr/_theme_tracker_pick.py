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
* :data:`PICK_READS` bounds the newest-first pick: the section joins the newest open, unsealed tracker with room, and
  the pick stops after that many FULL ones: a new tracker is then filed, as the 16 KB cap rules. A sealed tracker, or
  one a closing PR is linked to, does not count among them: the trackers of a theme seal in any order (founders'
  decision, 2026-12-22, hstack#5728), so several of the newest can be sealed at once while an older one has room.
  :data:`PICK_LISTED` bounds the trackers read in all.
* :func:`closed_to_sections` judges a tracker from its own row alone; no other tracker is read for it.
* :class:`AppendPlan` carries the reads made BEFORE the theme lock, so the locked pass re-reads only the chosen
  tracker while none was filed since, else a bounded list of candidates (:func:`lock_candidates`).
* :class:`FiledRecord` names the tracker this host filed last for a theme, which GitHub's listing can still lack.

Stdlib only, like its siblings.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from _deferral_theme_sections import ThemeSectionError, closing_prs, link_seals, open_titled_numbers

from codex_own_pr._closing_refs_row import view_issue_with_closing_refs
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._tracker_listing import parent_references, refusals_as

GhRunner = Callable[[Sequence[str]], str]

#: How many FULL trackers the newest-first pick reads before it files a new one. A theme past the 16 KB cap rolls to a
#: new tracker, so an older one rarely has room; reading all of them was the 20-minute hold of hstack#6659.
PICK_READS = 4
#: How many trackers that pick reads in all, sealed ones included: the bound of one deferral.
PICK_LISTED = 16
#: Seconds a tracker this host filed is remembered: the listing asked meanwhile can lack it.
FILED_SECONDS = 900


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


@dataclass(frozen=True)
class FiledRecord:
    """The tracker this host filed last for a theme, on disk beside the theme lock and used under it. The listing of
    open issues can lack one filed seconds before, and the next parent of the theme then filed its own: five of the
    nine pairs of trackers the reference consumer filed 4 to 11 s apart (24 to 29 December 2026). All the record
    saves is that second tracker, so one that cannot be read or written is said and never stops a deferral."""

    path: Path

    @classmethod
    def of(cls, root: Path, *, repo: str, theme: str) -> FiledRecord:
        return cls(root / f"filed-{hashlib.sha256(f'{repo.lower()}|{theme}'.encode()).hexdigest()[:24]}.json")

    def number(self) -> int | None:
        """The tracker filed within :data:`FILED_SECONDS`, for the caller to read before it files another."""
        try:
            row = json.loads(self.path.read_text(encoding="utf-8"))
            number, filed_at = int(row["tracker"]), float(row["filed_at"])
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            print(f"the record of the tracker filed last, {self.path}, cannot be read ({exc!r}); GitHub's listing "
                  "alone decides", file=sys.stderr)
            return None
        return number if 0 <= time.time() - filed_at <= FILED_SECONDS else None

    def write(self, number: int) -> int:
        """Tracker *number* was filed just now; the number again. Replaced whole, never half written."""
        draft = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            draft.write_text(json.dumps({"tracker": number, "filed_at": time.time()}) + "\n", encoding="utf-8")
            os.replace(draft, self.path)
        except OSError as exc:
            print(f"tracker #{number} is filed, but {self.path} cannot be written ({exc}): another parent of its theme "
                  "may file a second one", file=sys.stderr)
        return number


def open_numbers(run_gh: GhRunner, *, repo: str, title: str) -> list[int]:
    """Every OPEN tracker titled ``title``, oldest first, by REST (hstack#5721); unreadable refuses."""
    try:
        return open_titled_numbers(run_gh, repo=repo, title=title)
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(f"cannot list the open '{title}' trackers, so none is filed: {exc}") from exc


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


def lock_candidates(
    run_gh: GhRunner, *, repo: str, title: str, parent: int, numbers: Sequence[int], plan: AppendPlan
) -> tuple[list[int], int]:
    """The trackers the locked pass asks whether they HOLD the round, in reading order, and how many it leaves unread.

    The *plan*'s choice alone while no newer tracker was filed since. Else also the newest filed since and, past
    those, the ones the parent's timeline names, :data:`PICK_READS` of each at most; then the :data:`PICK_LISTED`
    newest of the plan's own listing: a writer ahead in the queue whose choice a closing link took away landed on one
    of them, past any number of sealed ones, because its own pick reads no further (hstack#6660, hstack#7179)."""
    chosen = [n for n in numbers if n == plan.chosen]
    filed = sorted((n for n in numbers if plan.newest is None or n > plan.newest), reverse=True)
    if not filed:
        return chosen, 0
    known = sorted((n for n in numbers if n not in filed), reverse=True)
    late = [] if len(filed) <= PICK_READS else [
        n for n in holder_numbers(run_gh, repo=repo, title=title, parent=parent) if n in filed[PICK_READS:]]
    asked = [*chosen, *filed[:PICK_READS], *late[:PICK_READS], *known[:PICK_LISTED]]
    return list(dict.fromkeys(asked)), max(0, len(late) - PICK_READS)


def closed_to_sections(*, repo: str, number: int, row: Mapping[str, object]) -> bool:
    """Whether tracker *number* (its *row*) takes no section: closed, or linked to a closing PR (``link_seals``). The
    follow-up behind that link names the sections open when it was written, and its merge closes the tracker."""
    try:
        links = closing_prs(row, f"theme tracker {repo}#{number}")
    except ThemeSectionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc
    return row.get("state") != "OPEN" or link_seals({}, links)


def refuse_closed_since(run_gh: GhRunner, *, repo: str, title: str, parent: int, plan: AppendPlan) -> None:
    """Under the theme lock: refuse a *plan* whose recorded tracker is no longer an OPEN one titled *title*. For a
    caller that lands its round on an open tracker only; a re-run plans again, and finds or files one."""
    if plan.recorded is None:
        return
    row = view_issue_with_closing_refs(run_gh, repo=repo, number=plan.recorded)
    if row.get("state") != "OPEN" or row.get("title") != title:
        raise OrchestrateDeferError(
            f"{repo} parent #{parent}: tracker #{plan.recorded} held this round, open, before the lock and is now "
            f"{row.get('state')}, titled {row.get('title')!r}; nothing was posted, re-run")


def refuse_other_choice(only: int | None, found: int | None, *, repo: str, parent: int) -> None:
    """Before anything is filed or posted: refuse the tracker *found* for the round (``None``: a new one) when the
    caller takes *only* one, which it checked before the theme lock."""
    if only is not None and found != only:
        raise OrchestrateDeferError(
            f"{repo} parent #{parent}: destination #{only} no longer takes this section, the writer's choice is now "
            f"{'a new tracker' if found is None else f'#{found}'}; nothing was posted there, re-run")


def refuse_unread(unread: int, *, repo: str, title: str, parent: int) -> None:
    """Refuse when *unread* trackers that may hold the parent's round were left out by a bound of the locked reads:
    "not read" is never "not posted", which would post the round twice."""
    if unread > 0:
        raise OrchestrateDeferError(
            f"{repo} parent #{parent}: {unread} more tracker(s) {title!r} may hold this round, so nothing was posted; "
            "re-run with its reads made before the theme lock (plan_append)")
