"""What a tick decides, over what it read: which queued batches leave, which come back, which new ones are queued.

Two limits: at most ``capacity`` builders in flight, and at most ``ready`` prompts that wait for a launch. A waiting
prompt is no builder: counted as one, two prompts nobody launches stop the whole drain. A TAKEN prompt is one, until its
branch or pull request shows.

When a builder picks up only some sections of its batch, the others stay out of the plan for ``hold_hours``
(:func:`reserve`): that builder may still be on them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from .config import Settings
from .model import Batch, DrainError, Key, Reading

#: How a finding that names no class is read, first match wins; the ids are ``review.medium_classes``' defaults.
#: PROVENANCE: the reference consumer's census expressions of 2026-12-18. A finding none of them matches is heavy.
CLASS_EXPRESSIONS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = tuple((name, re.compile(text)) for name, text in (
    ("C1", r"Previous-round (MEDIUM|HIGH|item)|is unresolved on this head|Original MEDIUM .* unresolved"),
    ("C2", r"\bPR (body|description|title|text|summary)\b|The PR (promises|claims|says|states|advertis)"
           r"|PR.s (promise|claim|description|body)|claimed (by|in) the PR|Files not touched"),
    ("C7", r"would still pass|still pass(es)? if|untested|no test|not (exercised|covered|tested)"
           r"|never (exercises|asserts)|does not (exercise|assert|test)|guard test|vacuous"),
    ("C3", r"misstat|overstat|contradict|README|report (says|states|claims)|docstring|comment (says|claims|states)"
           r"|the (note|ledger|results?|summary|table|title|plan|runbook|doc) (says|states|claims|still|names|repeats)"
           r"|stale (text|figure|number|wording)|documented"),
    ("C6", r"except |swallow|silently|discard|ignor(es|ed) (the )?(return|exit|error|failure)|\|\| true|2>/dev/null"
           r"|returncode|exit(s)? (0|code)|fail(s)? open|fall(s)? back|masks? the|suppresses"),
    ("C4", r"stale|freshness|older than|timestamp|timeout|unbounded|expired|out[- ]of[- ]date|age "),
    ("C5", r"race|concurrent|atomic|truncat|SIGTERM|interrupt|lock|partial(ly)? writ|overwrit"),
    ("C9", r"omits|does not name|without naming|unnamed|generic|unlabel|not name the|no (cause|reason) "),
))
_DECLARED_CLASS: Final = re.compile(r"\bclass: ?`?(C\d+|pr-description)\b")
#: Wording and tests: a batch of nothing else launches at medium effort.
LIGHT_CLASSES: Final = frozenset({"C2", "C3", "C7", "C9", "pr-description"})


@dataclass(frozen=True)
class Queued:
    """One batch with a prompt; it waits for a launch until somebody takes it."""

    batch_id: str
    owner: str
    theme: str
    keys: tuple[Key, ...]
    queued_at: datetime
    prompt: str
    effort: str
    taken_by: str = ""
    taken_at: datetime | None = None


@dataclass(frozen=True)
class Reconciled:
    """The ledger against a reading: what stays, and what leaves with its reason."""

    kept: tuple[Queued, ...]
    gone: tuple[tuple[Queued, str], ...]


@dataclass(frozen=True)
class Choice:
    batches: tuple[Batch, ...]
    reason: str = ""


def batch_id(batch: Batch) -> str:
    """The same sections give the same id on every tick."""
    keys = sorted("/".join(map(str, key)) for key in batch.keys)
    return hashlib.sha256("\n".join(keys).encode()).hexdigest()[:12]


def _entry(raw: object, where: Path) -> Queued:
    if not isinstance(raw, dict):
        raise DrainError(f"queue ledger {where}: an entry is not an object: {raw!r}")
    try:
        taken = raw.get("taken_at")
        return Queued(str(raw["batch_id"]), str(raw["owner"]), str(raw["theme"]),
                      tuple((int(key[0]), int(key[1]), str(key[2])) for key in raw["keys"]),
                      datetime.fromisoformat(str(raw["queued_at"])), str(raw["prompt"]), str(raw["effort"]),
                      str(raw.get("taken_by") or ""), datetime.fromisoformat(taken) if taken else None)
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise DrainError(f"queue ledger {where}: unreadable entry {raw!r}: {exc}") from exc


def load(path: Path) -> list[Queued]:
    """The ledger; absent means empty, anything unreadable raises naming the file."""
    if not path.exists():
        return []
    try:
        document: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DrainError(f"queue ledger {path} is unreadable: {exc}") from exc
    if not isinstance(document, list):
        raise DrainError(f"queue ledger {path} is not a list")
    return [_entry(raw, path) for raw in document]


def document(entries: Iterable[Queued]) -> list[dict[str, object]]:
    return [{"batch_id": q.batch_id, "owner": q.owner, "theme": q.theme, "keys": [list(key) for key in q.keys],
             "queued_at": q.queued_at.isoformat(), "prompt": q.prompt, "effort": q.effort, "taken_by": q.taken_by,
             "taken_at": q.taken_at.isoformat() if q.taken_at else None} for q in entries]


def _grown(entry: Queued, reading: Reading) -> list[int]:
    """The trackers of a waiting *entry* with an open section it does not name: a taken one is its builder's to extend,
    as the prompt says."""
    trackers = set() if entry.taken_by else {key[0] for key in entry.keys}
    return sorted({one.tracker for one in reading.sections if one.tracker in trackers and one.key not in entry.keys})


def gone_reason(entry: Queued, reading: Reading, settings: Settings) -> str | None:
    """Why *entry* leaves the queue: a section picked up or closed or, under ``whole_trackers``, one posted since on
    its tracker. ``None`` keeps it, also when a section is absent only because it could not be read this time."""
    holders = sorted({reading.held[key] for key in entry.keys if key in reading.held})
    if holders:
        return f"picked up by {', '.join(holders)}"
    still_open = {section.key for section in reading.sections}
    closed = [key for key in entry.keys if key not in still_open and not reading.is_unread(key)]
    if closed:
        return "closed: " + ", ".join(f"tracker #{key[0]} parent #{key[1]}" for key in closed)
    grown = _grown(entry, reading) if settings.whole_trackers else []
    return "it no longer names every open section of " + ", ".join(f"#{one}" for one in grown) if grown else None


def released(entry: Queued, now: datetime, hold: timedelta) -> Queued:
    """*entry*, waiting again when it was taken *hold* ago or earlier."""
    expired = entry.taken_at is not None and now - entry.taken_at >= hold
    return replace(entry, taken_by="", taken_at=None, queued_at=now) if expired else entry


def reconcile(entries: Iterable[Queued], reading: Reading, now: datetime, settings: Settings) -> Reconciled:
    """What stays queued. A batch taken longer than ``hold_hours`` ago that shows no branch and no pull request waits
    again, and is judged as a waiting one: it leaves when its tracker grew meanwhile."""
    hold = timedelta(hours=settings.hold_hours)
    kept: list[Queued] = []
    gone: list[tuple[Queued, str]] = []
    for listed in entries:
        entry = released(listed, now, hold)
        reason = gone_reason(entry, reading, settings)
        if reason is not None:
            gone.append((entry, reason))
        else:
            kept.append(entry)
    return Reconciled(tuple(kept), tuple(gone))


def with_takers(reading: Reading, entries: Iterable[Queued], now: datetime, settings: Settings) -> Reading:
    """*reading* with who took each batch from this host's queue, for the sections nothing else shows a builder for."""
    still_open = {section.key for section in reading.sections}
    takers = {key: f"batch {entry.batch_id}, taken by {entry.taken_by}"
              for entry in reconcile(entries, reading, now, settings).kept if entry.taken_by
              for key in entry.keys if key in still_open}
    return replace(reading, held={**takers, **reading.held})


def reserve(entries: Iterable[Queued], gone: Iterable[tuple[Queued, str]], reading: Reading, now: datetime,
            hold: timedelta) -> tuple[Queued, ...]:
    """The sections a partial pickup left out of its batch, until *hold* after that pickup. *entries* are the
    reservations on file; of each only the sections still open and without a builder stay."""
    fresh = [replace(entry, queued_at=now) for entry, _why in gone if any(key in reading.held for key in entry.keys)]
    still_open = {section.key for section in reading.sections}
    kept: dict[str, Queued] = {}
    for entry in [*entries, *fresh]:
        keys = tuple(key for key in entry.keys
                     if key not in reading.held and (key in still_open or reading.is_unread(key)))
        if keys and now - entry.queued_at < hold:
            kept.setdefault(entry.batch_id, replace(entry, keys=keys))
    return tuple(kept.values())


def in_flight(reading: Reading, queue: Iterable[Queued]) -> int:
    """The distinct builders that hold sections, and the taken batches none of them shows for yet."""
    return len(set(reading.held.values())) + sum(1 for entry in queue if entry.taken_by)


def at_capacity(running: int, settings: Settings) -> str:
    """Why no further builder may start; empty while one may."""
    full = running >= settings.capacity
    return f"at capacity ({running} of {settings.capacity} builders in flight)" if full else ""


def choose(batches: Sequence[Batch], running: int, queue: Sequence[Queued], settings: Settings, now: datetime
           ) -> Choice:
    """The first ranked batches that fill the ready queue, or none and why."""
    waiting = [entry for entry in queue if not entry.taken_by]
    full = [why] if (why := at_capacity(running, settings)) else []
    if len(waiting) >= settings.ready:
        full.append(f"the ready queue is full ({len(waiting)} of {settings.ready} prompts wait for a launch)")
    if full:
        return Choice((), "; ".join(full))
    if not batches:
        return Choice((), "no open section without a builder or a waiting prompt can be batched")
    first = [batch for batch in batches if batch.theme not in settings.last_themes]
    hold = timedelta(hours=settings.hold_hours)
    ahead = [q.batch_id for q in waiting if q.theme not in settings.last_themes and now - q.queued_at < hold]
    if not first and ahead:
        return Choice((), f"only last themes are left, and batch(es) {', '.join(ahead)} wait for a launch")
    return Choice(tuple((first or list(batches))[:settings.ready - len(waiting)]))


def class_of(text: str) -> str:
    """The class a finding declares, else the one its words match; ``C0`` for neither."""
    declared = _DECLARED_CLASS.search(text)
    if declared is not None:
        return declared.group(1)
    return next((name for name, expression in CLASS_EXPRESSIONS if expression.search(text)), "C0")


def effort(batch: Batch) -> str:
    """``medium`` when every finding is about wording or a test, else ``high``; unread findings are ``high``."""
    light = all(section.findings and all(class_of(text) in LIGHT_CLASSES for text in section.findings)
                for section in batch.sections)
    return "medium" if light else "high"
