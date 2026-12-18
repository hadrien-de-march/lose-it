"""Exercise log entries and the account's known exercises, read from the account database.

Three reads feed the exercise write path:

* :func:`known_exercises` lists the exercises the account already has
  (``ActiveExercises``, each with its ``ActiveExerciseCategories`` row). Every
  exercise entry in the change feed checked on 2026-12-18 (576 of 576) logged
  one of them, custom exercises included. A write should log one of these:
  a food the account had never used was acknowledged by the server and then
  dropped, and an exercise is expected to behave the same.
* :func:`latest_profile` is the weight, energy requirement and activity level
  of the account's most recent exercise entry, which a new entry repeats.
* :func:`exercise_entry_from_account_db` rebuilds an existing entry exactly as
  the gateway carries it. The database does not keep the sending device's row
  ids (entry, exercise and category ``id``): they read ``-1``, which is what
  non-app writers send.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .account_db import connect
from .exercise_log import (
    EntryProfile,
    Exercise,
    ExerciseCategory,
    ExerciseLogEntry,
    ExerciseLogError,
)

#: ``ExerciseLogEntries.Deleted`` values: 1 is a deletion (wire field 9); 4 is
#: wire field 13 set, with field 9 clear.
_DELETED_FLAG13 = 4

_EXERCISE_SQL = """
SELECT x.UniqueId AS x_id, x.Name AS x_name, x.Type AS x_type, x.Image AS x_image,
       x.Mets AS x_mets, x.Visible AS x_visible, x.LastUsed AS x_last_used,
       x.LastMinutes AS x_last_minutes, x.LastCalories AS x_last_calories,
       c.UniqueId AS c_id, c.Name AS c_name, c.Image AS c_image,
       c.TypeCaption AS c_caption, c.LastUpdated AS c_updated
FROM ActiveExercises x
JOIN ActiveExerciseCategories c ON c.UniqueId = x.ExerciseCategoryUniqueId
"""

_ENTRY_SQL = (
    "SELECT e.*, k.* FROM ExerciseLogEntries e"
    " JOIN (" + _EXERCISE_SQL + ") k ON k.x_id = e.ExerciseUniqueId"
    " WHERE e.UniqueId = ?"
)

_PROFILE_SQL = """
SELECT CurrentWeight, CurrentEER, CurrentActivityLevel FROM ExerciseLogEntries
WHERE (Deleted IS NULL OR Deleted = 0) AND CurrentWeight > 0
ORDER BY LastUpdated DESC LIMIT 1
"""


@dataclass(frozen=True)
class KnownExercise:
    """An exercise the account has, with what the app last logged for it."""

    exercise: Exercise
    category: ExerciseCategory
    visible: bool
    last_used: int | None
    last_minutes: int | None
    last_calories: float | None

    @property
    def exercise_id(self) -> str:
        """``ActiveExercises.UniqueId`` hex, the id :func:`known_exercise` takes."""
        return self.exercise.unique_id.hex()


def _exercise(row: sqlite3.Row) -> tuple[Exercise, ExerciseCategory]:
    exercise = Exercise(
        unique_id=bytes(row["x_id"]),
        name=row["x_name"] or "",
        image=row["x_image"] or "",
        mets=float(row["x_mets"] or 0.0),
        type=row["x_type"],
    )
    category = ExerciseCategory(
        unique_id=bytes(row["c_id"]),
        name=row["c_name"] or "",
        image=row["c_image"] or "",
        last_updated=int(row["c_updated"] or 0),
        type_caption=row["c_caption"] or None,
    )
    return exercise, category


def _known(row: sqlite3.Row) -> KnownExercise:
    exercise, category = _exercise(row)
    return KnownExercise(
        exercise,
        category,
        bool(row["x_visible"]),
        row["x_last_used"],
        row["x_last_minutes"],
        row["x_last_calories"],
    )


def _rows(db_bytes: bytes, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
    connection = connect(db_bytes)
    try:
        return list(connection.execute(sql, params))
    finally:
        connection.close()


def known_exercises(db_bytes: bytes) -> list[KnownExercise]:
    """Every exercise the account has, most recently used first."""
    rows = _rows(db_bytes, _EXERCISE_SQL + " ORDER BY x.LastUsed DESC, x.Name")
    return [_known(row) for row in rows]


def known_exercise(db_bytes: bytes, exercise_id: str) -> KnownExercise:
    """The account's exercise ``exercise_id`` (``ActiveExercises.UniqueId`` hex)."""
    rows = _rows(db_bytes, _EXERCISE_SQL + " WHERE x.UniqueId = ?", (bytes.fromhex(exercise_id),))
    if not rows:
        raise ExerciseLogError(
            f"exercise {exercise_id} is not in the account database (ActiveExercises); "
            "pick one from known_exercises()"
        )
    return _known(rows[0])


def latest_profile(db_bytes: bytes) -> EntryProfile:
    """Weight (pounds), EER and activity level of the account's latest exercise entry."""
    rows = _rows(db_bytes, _PROFILE_SQL)
    if not rows:
        raise ExerciseLogError(
            "the account database has no live exercise entry to take the weight, EER and "
            "activity level from; pass an EntryProfile instead"
        )
    row = rows[0]
    return EntryProfile(
        float(row["CurrentWeight"]), float(row["CurrentEER"]), int(row["CurrentActivityLevel"])
    )


def exercise_entry_from_account_db(db_bytes: bytes, entry_id: str) -> ExerciseLogEntry:
    """The entry ``entry_id`` (``ExerciseLogEntries.UniqueId`` hex) as the gateway carries it."""
    rows = _rows(db_bytes, _ENTRY_SQL, (bytes.fromhex(entry_id),))
    if not rows:
        raise ExerciseLogError(f"exercise entry {entry_id} is not in the account database")
    row = rows[0]
    exercise, category = _exercise(row)
    deleted = int(row["Deleted"] or 0)
    return ExerciseLogEntry(
        unique_id=bytes(row["UniqueId"]),
        day_number=int(row["Date"]),
        exercise=exercise,
        category=category,
        profile=EntryProfile(
            float(row["CurrentWeight"]), float(row["CurrentEER"]), int(row["CurrentActivityLevel"])
        ),
        minutes=int(row["Minutes"]),
        calories=float(row["CaloriesBurned"]),
        last_updated=int(row["LastUpdated"]),
        deleted=deleted == 1,
        flag_13=1 if deleted == _DELETED_FLAG13 else 0,
        local_id=int(row["Id"]),
    )
