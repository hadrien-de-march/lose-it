"""Writing and deleting diary exercise entries through the app's sync gateway.

Lose It ended web tracking on 2026-12-17, so the web RPC writer is gone. The
app writes an exercise as an ``ExerciseLogEntry`` message in transaction field 8
(:mod:`lose_it.core.exercise_log`) and deletes one by sending the same message
with ``deleted = 1``. This module does the same, with the calories burnt and the
minutes given by the caller (the SDK never computes a burn).

Log an exercise the account already has (:func:`lose_it.core.exercise_log_db.known_exercises`):
every entry the change feed carried used one, and a food the account had never
used was acknowledged by the server and then dropped.

Every call follows :mod:`lose_it.core._gateway_write`: the server must echo the
transaction id, and a fresh change-feed read must carry the entry as sent (or as
deleted); otherwise it raises :class:`ExerciseLogWriteError` naming the entry.
A write is never retried.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import date

from ._dates import day_number_for
from ._gateway_write import latest_in_feed, read_back, send_once
from ._gateway_write import now_ms as _now_ms
from ._http import HttpClient
from .exercise_log import (
    EntryProfile,
    Exercise,
    ExerciseCategory,
    ExerciseLogEntry,
    ExerciseLogError,
    exercise_log_entries,
)
from .exercise_log_db import exercise_entry_from_account_db

#: Change-feed reads after a write, and the pause between them (read-only).
READBACK_ATTEMPTS = 3
READBACK_PAUSE_S = 2.0
_DAY_MS = 24 * 3600_000


class ExerciseLogWriteError(ExerciseLogError):
    """An exercise entry write or delete the server did not confirm. Never retried."""


@dataclass(frozen=True)
class ExerciseEntryWrite:
    """A confirmed write: the entry as the change feed carries it afterwards."""

    entry_id: str
    transaction_id: int
    entry: ExerciseLogEntry


def _key(entry: ExerciseLogEntry) -> bytes:
    return entry.unique_id


def _updated(entry: ExerciseLogEntry) -> int:
    return entry.last_updated


def _matches(sent: ExerciseLogEntry, stored: ExerciseLogEntry) -> bool:
    return (
        stored.deleted == sent.deleted
        and stored.day_number == sent.day_number
        and stored.exercise.unique_id == sent.exercise.unique_id
        and stored.minutes == sent.minutes
        and abs(stored.calories - sent.calories) < 1e-6
    )


def _check(exercise: Exercise, category: ExerciseCategory, minutes: int, calories: float) -> None:
    if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
        raise ValueError(f"minutes must be a whole number >= 0, got {minutes!r}")
    if not math.isfinite(calories) or calories < 0:
        raise ValueError(f"calories burnt must be a finite number >= 0, got {calories!r}")
    for label, unique_id in (("exercise", exercise.unique_id), ("category", category.unique_id)):
        if len(unique_id) != 16:
            raise ValueError(f"{label} unique id must be 16 bytes, got {len(unique_id)}")


def new_exercise_entry(
    *,
    exercise: Exercise,
    category: ExerciseCategory,
    day: date,
    minutes: int,
    calories: float,
    profile: EntryProfile,
) -> ExerciseLogEntry:
    """A new entry, shaped like the app's: a fresh uuid4 id, device ids ``-1``."""
    _check(exercise, category, minutes, calories)
    if not math.isfinite(profile.weight) or profile.weight <= 0:
        raise ValueError(
            f"profile weight must be a finite positive number (pounds), got {profile.weight}"
        )
    return ExerciseLogEntry(
        unique_id=uuid.uuid4().bytes,
        day_number=day_number_for(day),
        exercise=exercise,
        category=category,
        profile=profile,
        minutes=minutes,
        calories=float(calories),
        last_updated=_now_ms(),
    )


def _send_and_confirm(http: HttpClient, entry: ExerciseLogEntry) -> tuple[int, ExerciseLogEntry]:
    transaction_id, started = send_once(
        http,
        ids=entry.unique_id.hex(),
        rows=[],
        error=ExerciseLogWriteError,
        exercise_log_entries=(entry.encode(),),
    )
    stored = read_back(
        http,
        [entry],
        started,
        decode=exercise_log_entries,
        key=_key,
        updated=_updated,
        matches=_matches,
        error=ExerciseLogWriteError,
        attempts=READBACK_ATTEMPTS,
        pause_s=READBACK_PAUSE_S,
    )
    return transaction_id, stored[0]


def add_exercise_entry(
    http: HttpClient,
    *,
    exercise: Exercise,
    category: ExerciseCategory,
    day: date,
    minutes: int,
    calories: float,
    profile: EntryProfile,
) -> ExerciseEntryWrite:
    """Write one exercise entry (see :func:`new_exercise_entry`) and read it back.

    Take ``exercise`` and ``category`` from
    :func:`lose_it.core.exercise_log_db.known_exercise`, and ``profile`` from
    :func:`lose_it.core.exercise_log_db.latest_profile` unless the caller knows better.
    """
    entry = new_exercise_entry(
        exercise=exercise,
        category=category,
        day=day,
        minutes=minutes,
        calories=calories,
        profile=profile,
    )
    transaction_id, stored = _send_and_confirm(http, entry)
    return ExerciseEntryWrite(entry.unique_id.hex(), transaction_id, stored)


def delete_exercise_entry(
    http: HttpClient, entry_id: str, *, db_bytes: bytes | None = None
) -> ExerciseEntryWrite:
    """Delete the entry ``entry_id`` (``ExerciseLogEntries.UniqueId`` hex) and read it back.

    The entry is re-sent whole with ``deleted = 1``, as the app removes one. Its
    current copy comes from the last day of the change feed, else from the
    account database (``db_bytes``, or a fresh download: ~14 MB, slow).
    """
    unique_id = bytes.fromhex(entry_id)
    feed = latest_in_feed(http, _now_ms() - _DAY_MS, exercise_log_entries, _key, _updated)
    current = feed.get(unique_id)
    if current is None:
        current = exercise_entry_from_account_db(db_bytes or http.fetch_user_database(), entry_id)
    if current.deleted:
        raise ExerciseLogWriteError(f"exercise entry {entry_id} is already deleted; nothing sent")
    transaction_id, stored = _send_and_confirm(http, current.deleted_at(_now_ms()))
    return ExerciseEntryWrite(entry_id, transaction_id, stored)
