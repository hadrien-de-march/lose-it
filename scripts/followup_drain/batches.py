"""Open sections in, ranked batches out: no read, no write.

Sections of one theme and one owner are packed place by place, oldest first. The batches are ranked by the declared
theme order, then findings per estimated AI %, then the oldest section.

Under ``whole_trackers`` a tracker is taken whole or not at all. Where the review grades no original finding
(``review.grades_originals: false``), a follow-up that names some sections of a tracker ticks none of them: only one
that names every open section closes them, so a smaller batch would cost a launch and leave the stock as it was.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Final

from .config import Settings
from .model import Batch, DrainError, Key, OpenSection, Reading

#: Parents one follow-up covered on average in the reference consumer, 2026-12-18: 120 parents over 87 follow-ups.
SECTIONS_PER_LAUNCH: Final = 1.38
NO_FOLDER: Final = "(no folder)"
UNREADABLE: Final = "(unreadable findings)"
#: Sections no batch separates.
Unit = tuple[OpenSection, ...]


def folder_of(path: str, deep_roots: Sequence[str]) -> str:
    """A finding's folder, two levels deep, three under a deep root; a bare file name has none."""
    parts = path.strip().split("/")[:-1]
    return "/".join(parts[:3 if parts[0] in deep_roots else 2]) if parts else NO_FOLDER


def _most(names: Iterable[str]) -> str:
    """The most frequent name; on a tie the first by name."""
    counts = Counter(names)
    return min(counts, key=lambda name: (-counts[name], name)) if counts else NO_FOLDER


def place_of(files: Iterable[str], deep_roots: Sequence[str]) -> str:
    """The folder most findings of a section sit in."""
    return _most(folder_of(path, deep_roots) for path in files)


def batch_place(batch: Batch) -> str:
    """The longest folder every section shares, else each one's place."""
    places = sorted({section.place for section in batch.sections})
    shared: list[str] = []
    for parts in zip(*(place.split("/") for place in places)):
        if len(set(parts)) != 1:
            break
        shared.append(parts[0])
    return "/".join(shared) or " + ".join(places)


def estimate(batch: Batch, launch_percent: float) -> float:
    """AI % of the weekly limit: one launch, scaled past the sections one launch covers on average."""
    return launch_percent * max(1.0, len(batch.sections) / SECTIONS_PER_LAUNCH)


def density(batch: Batch, launch_percent: float) -> float:
    return batch.findings / estimate(batch, launch_percent)


def _units(sections: Iterable[OpenSection], settings: Settings) -> list[Unit]:
    """What a batch takes or leaves as one piece: a section, or under ``whole_trackers`` a tracker's sections."""
    if not settings.whole_trackers:
        return [(section,) for section in sections]
    trackers: dict[int, list[OpenSection]] = {}
    for section in sections:
        trackers.setdefault(section.tracker, []).append(section)
    return [tuple(members) for members in trackers.values()]


def _place(unit: Unit) -> str:
    return _most(section.place for section in unit)


def _order(unit: Unit) -> tuple[str, datetime, int, int]:
    return _place(unit), min(section.aged_from for section in unit), unit[0].tracker, unit[0].parent


def _fits(current: Sequence[Unit], unit: Unit, settings: Settings) -> bool:
    if not current:
        return True
    together = [section for one in (*current, unit) for section in one]
    return (len(together) <= settings.max_sections
            and sum(section.size for section in together) <= settings.max_bytes
            and _place(current[0]).split("/")[0] == _place(unit).split("/")[0])


def pack(sections: Iterable[OpenSection], settings: Settings) -> list[Batch]:
    """Batches cut at a cap or at a new top folder; one section, or one whole tracker, over a cap is a batch of its
    own. A tracker whose sections have several owners goes to the one with the most of them."""
    groups: dict[tuple[str, str], list[Unit]] = {}
    for unit in _units(sections, settings):
        groups.setdefault((unit[0].theme, _most(section.owner for section in unit)), []).append(unit)
    found: list[Batch] = []
    for (theme, owner), members in sorted(groups.items()):
        current: list[Unit] = []
        for unit in sorted(members, key=_order):
            if not _fits(current, unit, settings):
                found.append(Batch(theme, owner, tuple(section for one in current for section in one)))
                current = []
            current.append(unit)
        found.append(Batch(theme, owner, tuple(section for one in current for section in one)))
    return found


def _why_not_whole(reading: Reading, tracker: int, free: frozenset[Key]) -> list[str]:
    """What keeps a follow-up from naming every open section of *tracker*; empty when nothing does."""
    why = [f"section #{one.parent} has {reading.held[one.key]}" if one.key in reading.held
           else f"section #{one.parent} has a cut Source SHA" if not one.full_sha
           else f"section #{one.parent} is in a queued batch, or was left by a builder that took part of its batch"
           for one in reading.sections if one.tracker == tracker and one.key not in free]
    return [*why, "a section of it cannot be read"] if reading.tracker_unread(tracker) else why


def whole_only(reading: Reading, free: Sequence[OpenSection], settings: Settings
               ) -> tuple[list[OpenSection], list[str]]:
    """The sections of *free* a batch may take, and a line per tracker that ``whole_trackers`` keeps out and why."""
    if not settings.whole_trackers:
        return list(free), []
    keys = frozenset(section.key for section in free)
    taken: list[OpenSection] = []
    waits: list[str] = []
    for unit in _units(free, settings):
        why = _why_not_whole(reading, unit[0].tracker, keys)
        if not why:
            taken += unit
            continue
        parents = ", ".join(f"#{one.parent}" for one in unit)
        waits.append(f"tracker #{unit[0].tracker}: free section(s) {parents} wait: only a follow-up that names every "
                     f"open section of a tracker closes them here, and {'; '.join(why)}")
    return taken, waits


def check_plan(sections: Sequence[OpenSection], batches: Sequence[Batch], settings: Settings) -> None:
    """Every section in exactly one batch and every batch within the caps, else :class:`DrainError` naming it."""
    placed = Counter(key for batch in batches for key in batch.keys)
    wanted = Counter(section.key for section in sections)
    if placed != wanted:
        wrong = sorted((placed - wanted) + (wanted - placed))
        raise DrainError(f"the plan does not cover each section once: {wrong[:10]}")
    for batch in batches:
        over = len(batch.sections) > settings.max_sections or batch.size > settings.max_bytes
        if over and len(_units(batch.sections, settings)) > 1:
            raise DrainError(f"batch {batch.theme}/{batch.owner} holds {len(batch.sections)} sections and {batch.size} "
                             f"bytes: over the caps {settings.max_sections} and {settings.max_bytes}")


def plan(sections: Sequence[OpenSection], settings: Settings) -> list[Batch]:
    """The ranked batches of *sections*, proven to cover each once."""
    batches = pack(sections, settings)
    check_plan(sections, batches, settings)
    return sorted(batches, key=lambda b: (settings.rank(b.theme), -density(b, settings.launch_percent), b.oldest,
                                          b.sections[0].key))
