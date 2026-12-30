"""The session that wrote a parent repairs its findings first: for a day after the merge nobody else is offered them.

It usually begins within the hour, before any branch, pull request, lease or claim shows it. In the reference consumer,
on 27 and 28 December 2026, all four batches queued for a builder had parents whose authors were already at work.
So a section of a merged parent, with no builder and in no queued batch, stays out of the plan while it is its author's:

* for ``quiet_hours`` nobody is told; then, still without a builder, the author gets one room line, once;
* ``author_hours`` after the merge it is anybody's. A section without a known author is so at once (``pushers.py``), and
  one of the member the drain itself posts as after ``quiet_hours``;
* an author whose session the room calls not reachable for ``gone_hours`` without a break loses its sections early. A
  session between two turns reads so for a moment, so the first such reading only starts the clock and a reachable one
  ends it. A pass that could not read everything, or a room that does not answer, neither ends nor restarts it. When no
  pass wrote the clock for longer than ``gone_hours``, nobody knows whether there was a break: it starts again.

When the room does not answer, or none is configured, the sections stay with their authors and nobody is told: the day
ends it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

from . import render, store
from .config import AuthorFirst
from .model import AUTHOR, DrainError, Key, OpenSection, Reading
from .pushers import Found

#: The sections whose author had its line, and since when each silent author has been silent.
TOLD: Final = "authors_told.json"
SILENT: Final = "authors_silent.json"
#: How the room calls a member whose session gets its lines.
REACHABLE: Final = "reachable"

#: The commits asked for -> who pushed each.
Pushers = Callable[[Collection[str]], Found]


@dataclass(frozen=True)
class Marks:
    """What the passes before wrote down."""

    told: frozenset[Key] = frozenset()
    silent: Mapping[str, datetime] = field(default_factory=dict)


@dataclass(frozen=True)
class Ask:
    """Who pushed each commit, what the room says of each member's session (raises :class:`DrainError` when it does not
    say), and the member the drain posts as."""

    pushers: Pushers
    living: Callable[[], Mapping[str, str]]
    own: str = ""


@dataclass(frozen=True)
class Kept:
    """What stays with its author in this pass, whom to tell, and the marks before and after it."""

    members: Mapping[Key, str] = field(default_factory=dict)
    due: Mapping[str, tuple[OpenSection, ...]] = field(default_factory=dict)
    before: Marks = field(default_factory=Marks)
    after: Marks = field(default_factory=Marks)
    #: The room's word for each author whose session gets no line now.
    states: Mapping[str, str] = field(default_factory=dict)
    fault: str = ""
    notes: tuple[str, ...] = ()

    def over(self, reading: Reading) -> Reading:
        """*reading* with these sections held by their authors."""
        return replace(reading, held={**reading.held, **{key: f"{AUTHOR}{who}" for key, who in self.members.items()}})

    def words(self, zone: ZoneInfo) -> list[str]:
        """What a pass or a plan says of it."""
        names = ", ".join(sorted(set(self.members.values())))
        return [*([f"{len(self.members)} section(s) with their authors ({names})"] if self.members else []),
                *([f"no author can be told: {self.fault}"] if self.fault else []),
                *(f"{who} silent since {render.local(self.after.silent[who], zone)}: {state}"
                  for who, state in sorted(self.states.items())), *self.notes]


def _state(session: Mapping[str, object] | None) -> str:
    if session is None:
        return "no session"
    return REACHABLE if session["state"] == REACHABLE else f"{session['state']} ({session.get('why')})"


def member_states(document: str) -> dict[str, str]:
    """What ``hstack room status <room> --members --json`` says of each member's session: :data:`REACHABLE`, or why
    not."""
    try:
        return {str(one["member"]): _state(one["session"]) for one in json.loads(document)["members"]}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise DrainError(f"the room's member list is unreadable ({type(exc).__name__}: {exc}): "
                         f"{document.strip()[:200]!r}") from exc


def _judged(kept: Kept, mine: Sequence[tuple[OpenSection, str]], room: Mapping[str, str], rule: AuthorFirst,
            now: datetime, whole: bool) -> Kept:
    """*kept* with the sections of *mine* whose author is not gone, by what the room says."""
    before = kept.before.silent
    states = {who: said for _one, who in mine if (said := room.get(who, "not a member")) != REACHABLE}
    # Without a whole reading, a silent author absent from it may own the section that could not be read.
    silent = {} if whole else {who: at for who, at in before.items() if room.get(who) != REACHABLE}
    silent.update({who: before.get(who, now) for who in states})
    gone = {who for who, at in silent.items() if now - at >= timedelta(hours=rule.gone_hours)}
    stays = [(one, who) for one, who in mine if who not in gone]
    due: dict[str, tuple[OpenSection, ...]] = {}
    for one, who in stays:
        if (who not in silent and one.key not in kept.after.told
                and now - one.aged_from >= timedelta(hours=rule.quiet_hours)):
            due[who] = (*due.get(who, ()), one)
    return replace(kept, members={one.key: who for one, who in stays}, due=due, states=states,
                   after=Marks(kept.after.told, silent))


def leave(reading: Reading, taken: Collection[Key], before: Marks, ask: Ask, rule: AuthorFirst, now: datetime) -> Kept:
    """The sections that stay with their authors; *taken* are those with a builder or in a queued or reserved batch. It
    writes nothing. A told mark goes only with a section that is proven closed, never with one that was not read."""
    day, quiet, whole = timedelta(hours=rule.author_hours), timedelta(hours=rule.quiet_hours), not reading.unread
    still_open = {one.key for one in reading.sections}
    told = frozenset(key for key in before.told if key in still_open or reading.is_unread(key))
    young = [one for one in reading.sections
             if one.parent_merged and one.full_sha and one.key not in taken and now - one.aged_from < day]
    found = ask.pushers(frozenset(one.source_sha for one in young)) if young else Found()
    mine = [(one, who) for one in young if (who := found.members.get(one.source_sha))
            and now - one.aged_from < (quiet if who == ask.own else day)]
    kept = Kept(before=before, after=Marks(told, {} if whole else before.silent), notes=found.notes)
    if not mine:
        return kept
    try:
        room = ask.living()
    except DrainError as exc:
        return replace(kept, members={one.key: who for one, who in mine}, after=Marks(told, before.silent),
                       fault=str(exc))
    return _judged(kept, mine, room, rule, now, whole)


def _stored(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _keys(raw: object) -> frozenset[Key]:
    if not isinstance(raw, list):
        raise TypeError(f"it holds a {type(raw).__name__}, not a list")
    return frozenset((int(key[0]), int(key[1]), str(key[2])) for key in raw)


def _time(raw: object) -> datetime:
    at = datetime.fromisoformat(str(raw))
    if at.tzinfo is None:
        raise ValueError(f"the time {raw!r} has no zone")
    return at


def _silences(raw: object, longest: timedelta, now: datetime) -> dict[str, datetime]:
    if not isinstance(raw, dict):
        raise TypeError(f"it holds a {type(raw).__name__}, not an object")
    since = {str(who): _time(at) for who, at in raw["since"].items()}
    return since if now - _time(raw["at"]) <= longest else {}


def load(root: Path, rule: AuthorFirst, now: datetime) -> Marks:
    """The marks on file; an absent file means none, an unreadable one raises naming it. Silences that no pass wrote for
    longer than ``gone_hours`` are not carried on."""
    path = root / TOLD
    try:
        raw = _stored(path)
        told = frozenset[Key]() if raw is None else _keys(raw)
        path = root / SILENT
        raw = _stored(path)
        return Marks(told, {} if raw is None else _silences(raw, timedelta(hours=rule.gone_hours), now))
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
        raise DrainError(f"the state file {path} is unreadable: {type(exc).__name__}: {exc}") from exc


def save_told(root: Path, told: Collection[Key]) -> None:
    store.write_json(root / TOLD, [list(key) for key in sorted(told)])


def save(root: Path, kept: Kept, now: datetime) -> None:
    """Write what the pass changed. While a silence runs every pass writes it, with its own time: that shows the next
    pass how long nobody looked."""
    if kept.after.told != kept.before.told:
        save_told(root, kept.after.told)
    if kept.after.silent or kept.before.silent:
        since = {who: at.isoformat() for who, at in sorted(kept.after.silent.items())}
        store.write_json(root / SILENT, {"at": now.isoformat(), "since": since})
