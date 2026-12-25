"""How the open sections moved over a week: the snapshots the board keeps, and what opened and closed over them."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from .model import DrainError, Key, Reading
from .store import write_text

WINDOW: Final = timedelta(days=7)
KEPT: Final = timedelta(days=35)
#: The board may run every few minutes; a snapshot this often is enough for a baseline a week old.
EVERY: Final = timedelta(hours=6)


@dataclass(frozen=True)
class Snapshot:
    at: datetime
    keys: frozenset[Key]


@dataclass(frozen=True)
class Flow:
    since: datetime
    days: float
    opened: int
    closed: int

    @property
    def net_per_day(self) -> float:
        return (self.opened - self.closed) / self.days


def load(path: Path) -> list[Snapshot]:
    """The snapshots on file, oldest first; a line that cannot be read raises naming it."""
    if not path.exists():
        return []
    found: list[Snapshot] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            raw = json.loads(line)
            keys = frozenset((int(key[0]), int(key[1]), str(key[2])) for key in raw["keys"])
            found.append(Snapshot(datetime.fromisoformat(raw["at"]), keys))
        except (KeyError, TypeError, ValueError, IndexError) as exc:
            raise DrainError(f"section snapshots {path}, line {number} is unreadable: {exc}; remove that line") from exc
    return sorted(found, key=lambda one: one.at)


def baseline(snapshots: Sequence[Snapshot], now: datetime) -> Snapshot | None:
    """The newest snapshot at least a week old."""
    return next((one for one in reversed(snapshots) if now - one.at >= WINDOW), None)


def record(path: Path, snapshots: Sequence[Snapshot], reading: Reading, now: datetime) -> bool:
    """Add *reading*, unless it is partial or the last one is recent; the lines past their keep leave."""
    if reading.unread or (snapshots and now - snapshots[-1].at < EVERY):
        return False
    kept = [one for one in snapshots if now - one.at < KEPT]
    kept.append(Snapshot(now, frozenset(section.key for section in reading.sections)))
    lines = [json.dumps({"at": one.at.isoformat(), "keys": sorted(map(list, one.keys))}) for one in kept]
    write_text(path, "\n".join(lines) + "\n")
    return True


def _corrected(readings: Sequence[frozenset[Key]]) -> list[frozenset[Key]]:
    """The same readings with each malformed Source SHA replaced by the whole one its section had in another of them:
    a section whose SHA was corrected stays one section."""
    whole = {key[:2]: key for keys in readings for key in sorted(keys) if len(key[2]) == 40}
    return [frozenset(key if len(key[2]) == 40 else whole.get(key[:2], key) for key in keys) for keys in readings]


def flow(snapshots: Sequence[Snapshot], reading: Reading, now: datetime) -> Flow | None:
    """What opened and closed since the baseline, also a section that did both in between and shows only in a later
    snapshot; ``None`` without a baseline. A section counts once each way. One that could not be read this time did
    not close, unless the last snapshot had it closed already."""
    base = baseline(snapshots, now)
    if base is None:
        return None
    since = [one.keys for one in snapshots if base.at < one.at < now]
    first, *later, present = _corrected([base.keys, *since, frozenset(section.key for section in reading.sections)])
    seen, last = first.union(*later), later[-1] if later else first
    closed = [key for key in seen - present if key not in last or not reading.is_unread(key)]
    return Flow(base.at, (now - base.at).total_seconds() / 86400, len((seen | present) - first), len(closed))


def ages_by_theme(reading: Reading, now: datetime) -> Mapping[str, list[float]]:
    """The age in days of each open section, youngest first."""
    ages: dict[str, list[float]] = {}
    for section in reading.sections:
        ages.setdefault(section.theme, []).append((now - section.aged_from).total_seconds() / 86400)
    return {theme: sorted(found) for theme, found in sorted(ages.items())}


def percentile(ordered: Sequence[float], share: float) -> float:
    """The nearest-rank percentile of a sorted, non-empty list."""
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]
