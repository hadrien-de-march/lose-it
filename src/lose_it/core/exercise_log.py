"""A diary exercise entry as the app's sync gateway carries it (transaction field 8).

Decoded on 2026-12-18 by matching every field-8 message of a 200-day change
feed (576 entries) against the same entries in the account database
(``ExerciseLogEntries`` joined to ``ActiveExercises`` and
``ActiveExerciseCategories``): every leaf below equals its column on every
entry, and every message decodes and re-encodes to the same bytes (the check in
``docs/gateway-exercise-log.md``).

Wire model (proto2, field numbers; the names are the database columns they equal)::

    LoseItGatewayTransaction.exerciseLogEntries = 8   (repeated ExerciseLogEntry)
    ExerciseLogEntry { id=1 (device row id, -1 from non-app writers), date=2 (day number),
                       exercise=3, exerciseCategory=4, profile=5, minutes=6,
                       caloriesBurned=7 (double), uniqueId=8 (16 bytes), deleted=9,
                       10=0, lastUpdated=11 (epoch ms), 12=0, 13 (1 where the database
                       reads Deleted = 4) }
    exercise         { id=1 (-1), name=2, type=3 (absent when NULL), image=5,
                       mets=7 (double), uniqueId=8 }                  (ActiveExercises)
    exerciseCategory { id=1 (-1), name=2, image=3, typeCaption=5 (absent when empty),
                       defaultExerciseId=6 (-1), uniqueId=7, lastUpdated=9 }
                                                                       (ActiveExerciseCategories)
    profile          { currentWeight=1 (double, pounds), currentEER=2 (double),
                       currentActivityLevel=3 }

The same category message travels alone in transaction field 13 (an
``ActiveExerciseCategories`` row), and transaction field 3 carries the
``ActiveExercises`` usage row the app sends beside a log entry; this SDK sends
neither.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from .food_log import (
    FoodLogError,
    _blob,
    _double,
    _double_field,
    _first,
    _int,
    _text,
    _text_field,
)
from .gateway import _bytes_field, _fields, _int_field

#: ``LoseItGatewayTransaction`` field that carries exercise log entries.
TRANSACTION_EXERCISE_LOG_ENTRIES = 8


class ExerciseLogError(FoodLogError):
    """An exercise log entry or exercise that cannot be read, built or written."""


def _optional_text(fields: list[tuple[int, int, int | bytes]], number: int) -> str | None:
    return _text(fields, number) if _first(fields, number) is not None else None


def _optional_text_field(number: int, value: str | None) -> bytes:
    return _text_field(number, value) if value is not None else b""


@dataclass(frozen=True)
class Exercise:
    """The exercise logged (``ExerciseLogEntry.exercise``, an ``ActiveExercises`` row)."""

    unique_id: bytes
    name: str
    image: str
    mets: float
    type: str | None = None
    local_id: int = -1

    def encode(self) -> bytes:
        out = _int_field(1, self.local_id) + _text_field(2, self.name)
        out += _optional_text_field(3, self.type) + _text_field(5, self.image)
        return out + _double_field(7, self.mets) + _bytes_field(8, self.unique_id)

    @classmethod
    def decode(cls, buf: bytes) -> Exercise:
        fields = _fields(buf)
        return cls(
            unique_id=_blob(fields, 8),
            name=_text(fields, 2),
            image=_text(fields, 5),
            mets=_double(fields, 7),
            type=_optional_text(fields, 3),
            local_id=_int(fields, 1, -1),
        )


@dataclass(frozen=True)
class ExerciseCategory:
    """The exercise's category (``ExerciseLogEntry.exerciseCategory``)."""

    unique_id: bytes
    name: str
    image: str
    last_updated: int
    type_caption: str | None = None
    default_exercise_id: int = -1
    local_id: int = -1

    def encode(self) -> bytes:
        out = _int_field(1, self.local_id) + _text_field(2, self.name)
        out += _text_field(3, self.image) + _optional_text_field(5, self.type_caption)
        out += _int_field(6, self.default_exercise_id) + _bytes_field(7, self.unique_id)
        return out + _int_field(9, self.last_updated)

    @classmethod
    def decode(cls, buf: bytes) -> ExerciseCategory:
        fields = _fields(buf)
        return cls(
            unique_id=_blob(fields, 7),
            name=_text(fields, 2),
            image=_text(fields, 3),
            last_updated=_int(fields, 9),
            type_caption=_optional_text(fields, 5),
            default_exercise_id=_int(fields, 6, -1),
            local_id=_int(fields, 1, -1),
        )


@dataclass(frozen=True)
class EntryProfile:
    """The body the burn was computed for (``ExerciseLogEntries.Current*``).

    ``weight`` is in pounds, as the database stores it; ``eer`` is the
    estimated energy requirement (kcal/day) and ``activity_level`` the app's
    activity level, both as of the entry.
    """

    weight: float
    eer: float
    activity_level: int

    def encode(self) -> bytes:
        return (
            _double_field(1, self.weight)
            + _double_field(2, self.eer)
            + _int_field(3, self.activity_level)
        )

    @classmethod
    def decode(cls, buf: bytes) -> EntryProfile:
        fields = _fields(buf)
        return cls(_double(fields, 1), _double(fields, 2), _int(fields, 3))


@dataclass(frozen=True)
class ExerciseLogEntry:
    """One ``ExerciseLogEntry`` message, as the app and the change feed carry it."""

    unique_id: bytes
    day_number: int
    exercise: Exercise
    category: ExerciseCategory
    profile: EntryProfile
    minutes: int
    calories: float
    last_updated: int
    deleted: bool = False
    flag_13: int = 0
    local_id: int = -1

    def encode(self) -> bytes:
        out = _int_field(1, self.local_id) + _int_field(2, self.day_number)
        out += _bytes_field(3, self.exercise.encode()) + _bytes_field(4, self.category.encode())
        out += _bytes_field(5, self.profile.encode()) + _int_field(6, self.minutes)
        out += _double_field(7, self.calories) + _bytes_field(8, self.unique_id)
        out += _int_field(9, 1 if self.deleted else 0) + _int_field(10, 0)
        out += _int_field(11, self.last_updated) + _int_field(12, 0)
        return out + _int_field(13, self.flag_13)

    @classmethod
    def decode(cls, buf: bytes) -> ExerciseLogEntry:
        fields = _fields(buf)
        return cls(
            unique_id=_blob(fields, 8),
            day_number=_int(fields, 2),
            exercise=Exercise.decode(_blob(fields, 3)),
            category=ExerciseCategory.decode(_blob(fields, 4)),
            profile=EntryProfile.decode(_blob(fields, 5)),
            minutes=_int(fields, 6),
            calories=_double(fields, 7),
            last_updated=_int(fields, 11),
            deleted=bool(_int(fields, 9)),
            flag_13=_int(fields, 13),
            local_id=_int(fields, 1, -1),
        )

    def deleted_at(self, now_ms: int) -> ExerciseLogEntry:
        """The same entry marked deleted, as the app sends a removal."""
        return replace(self, deleted=True, last_updated=now_ms)


def exercise_log_entries(transaction: bytes) -> list[ExerciseLogEntry]:
    """Every exercise log entry a gateway transaction carries."""
    return [
        ExerciseLogEntry.decode(value)
        for number, wire, value in _fields(transaction)
        if number == TRANSACTION_EXERCISE_LOG_ENTRIES and wire == 2 and isinstance(value, bytes)
    ]
