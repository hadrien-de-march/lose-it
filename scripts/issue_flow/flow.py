"""Inflow, outflow and stock per source, measured from issues already read (``gh_read``): pure, no GitHub.

An issue no source claims counts in a row of its own, :data:`UNREGISTERED`, so no total ever loses one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, tzinfo
from statistics import median
from typing import Final

from .model import WORKFLOW_ACTOR, Issue, Source, classify

UNREGISTERED: Final = "unregistered"


def close_path(closer: str) -> str:
    """How one close event closed (``CloseEvent.closer``); a ``docs(...)`` PR title reads as a ledger PR."""
    if closer.startswith("pr:"):
        title = closer[3:]
        if title.startswith("docs("):
            return "ledger PR"
        return "follow-up PR" if title.startswith("Follow-up ") else "code PR"
    if closer == "commit":
        return "squash commit"
    return "channel workflow" if closer == f"actor:{WORKFLOW_ACTOR}" else "direct close"


def window_start(now: datetime, days: int, zone: tzinfo) -> datetime:
    """Midnight in ``zone`` that opens the ``days`` calendar days ending today, so every past day is whole."""
    first = now.astimezone(zone).date() - timedelta(days=days - 1)
    return datetime(first.year, first.month, first.day, tzinfo=zone)


@dataclass
class DayRow:
    day: str
    opened: int = 0
    closed: int = 0


@dataclass
class FlowRow:
    source: str
    opened: int = 0
    open_now: int = 0
    close_hours: list[float] = field(default_factory=list)
    paths: Counter[str] = field(default_factory=Counter)

    @property
    def closed(self) -> int:
        return len(self.close_hours)

    @property
    def median_close_hours(self) -> float | None:
        return median(self.close_hours) if self.close_hours else None


@dataclass(frozen=True)
class Flow:
    days: list[DayRow]
    rows: list[FlowRow]


def measure(touched: list[Issue], open_now: list[Issue], sources: tuple[Source, ...], since: datetime,
            now: datetime) -> Flow:
    """Opened issues and close EVENTS from ``since`` (a midnight of its zone) to ``now``, per day and per source."""
    zone = since.tzinfo
    first, last = since.date(), now.astimezone(zone).date()
    days = {(first + timedelta(days=n)).isoformat(): DayRow((first + timedelta(days=n)).isoformat())
            for n in range((last - first).days + 1)}
    rows = {name: FlowRow(name) for name in (*(source.id for source in sources), UNREGISTERED)}
    for issue in touched:
        row = rows[_name(issue, sources)]
        if since <= issue.created_at <= now:
            row.opened += 1
            days[issue.created_at.astimezone(zone).date().isoformat()].opened += 1
        # Each close EVENT counts, not the current state: a reopened issue's close happened too.
        for event in issue.close_events:
            if since <= event.at <= now:
                row.close_hours.append((event.at - issue.created_at).total_seconds() / 3600)
                row.paths[close_path(event.closer)] += 1
                days[event.at.astimezone(zone).date().isoformat()].closed += 1
    for issue in open_now:
        rows[_name(issue, sources)].open_now += 1
    return Flow(list(days.values()), list(rows.values()))


def _name(issue: Issue, sources: tuple[Source, ...]) -> str:
    source = classify(issue, sources)
    return UNREGISTERED if source is None else source.id


@dataclass(frozen=True)
class BoardRow:
    source: Source
    open_now: int
    oldest_days: float | None
    #: Dedup keys two or more OPEN issues carry, each with its issue numbers.
    duplicates: dict[str, list[int]]

    @property
    def failures(self) -> list[str]:
        found = [f"key `{key}` is open {len(numbers)} times: {', '.join(f'#{n}' for n in numbers)}"
                 for key, numbers in self.duplicates.items()]
        if self.source.cap is not None and self.open_now > self.source.cap:
            found.append(f"{self.open_now} open, over its cap of {self.source.cap} ({self.source.basis})")
        return found


def board_rows(open_now: Sequence[Issue], sources: tuple[Source, ...], now: datetime,
               sealed: frozenset[int] = frozenset()) -> list[BoardRow]:
    """One row per declared source: its stock, the age of its oldest issue, and its duplicated keys. A ``sealed``
    theme tracker counts in the stock and duplicates nothing: its successor carries the same key."""
    rows = []
    for source in sources:
        mine = [issue for issue in open_now if classify(issue, sources) is source]
        oldest = max(((now - issue.created_at).total_seconds() / 86400 for issue in mine), default=None)
        rows.append(BoardRow(source, len(mine), oldest,
                             _twins([issue for issue in mine if issue.number not in sealed], source.key_of)))
    return rows


def board_twins(open_now: Sequence[Issue], sources: tuple[Source, ...]) -> frozenset[int]:
    """Every open issue that shares its key with another one of its source."""
    found: set[int] = set()
    for source in sources:
        mine = [issue for issue in open_now if classify(issue, sources) is source]
        found.update(*_twins(mine, source.key_of).values())
    return frozenset(found)


def _twins(issues: list[Issue], key_of: Callable[[Issue], str | None]) -> dict[str, list[int]]:
    keys: dict[str, list[int]] = {}
    for issue in issues:
        key = key_of(issue)
        if key is not None:
            keys.setdefault(key, []).append(issue.number)
    return {key: numbers for key, numbers in keys.items() if len(numbers) > 1}


def unregistered(open_now: list[Issue], sources: tuple[Source, ...]) -> list[Issue]:
    """The open issues no declared source claims."""
    return [issue for issue in open_now if classify(issue, sources) is None]
