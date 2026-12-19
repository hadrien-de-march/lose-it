"""The gateway's ``ExerciseLogEntry`` message (transaction field 8) and its database reads.

Every value here is invented. ``app_message`` spells the message out field by
field with the raw protobuf helpers, independently of the encoder under test, in
the layout decoded from the change feed (see ``docs/gateway-exercise-log.md``):
the encoder must reproduce it byte for byte, and must build it from the account
database rows alone.
"""

from __future__ import annotations

import sqlite3
import struct

import pytest

from lose_it.core.exercise_log import (
    EntryProfile,
    Exercise,
    ExerciseCategory,
    ExerciseLogEntry,
    ExerciseLogError,
    exercise_log_entries,
)
from lose_it.core.exercise_log_db import (
    exercise_entry_from_account_db,
    known_exercise,
    known_exercises,
    latest_profile,
)
from lose_it.core.food_log import food_log_entries
from lose_it.core.gateway import _bytes_field, _fields, _int_field, _key, encode_transaction

ENTRY_ID = bytes.fromhex("a0a1a2a3a4a5a6a7a8a9aaabacadaeaf")
EXERCISE_ID = bytes.fromhex("b0b1b2b3b4b5b6b7b8b9babbbcbdbebf")
CATEGORY_ID = bytes.fromhex("c0c1c2c3c4c5c6c7c8c9cacbcccdcecf")
OTHER_EXERCISE_ID = bytes.fromhex("d0" * 16)
DAY_NUM = 9480
UPDATED = 1_797_000_000_000
CATEGORY_UPDATED = 1_700_000_000_000

EXERCISE = Exercise(EXERCISE_ID, "Test Rowing", "Rowing", 7.25, "Brisk")
CATEGORY = ExerciseCategory(CATEGORY_ID, "Test Rowing", "Rowing", CATEGORY_UPDATED, "Pace")
PROFILE = EntryProfile(150.5, 2345.25, 2)


def _d(number: int, value: float) -> bytes:
    return _key(number, 1) + struct.pack("<d", value)


def _s(number: int, value: str) -> bytes:
    return _bytes_field(number, value.encode())


def app_message(
    *, deleted: int = 0, flag_13: int = 0, local_id: int = -1, with_type: bool = True
) -> bytes:
    """An invented 40-minute entry, laid out exactly as the feed carries one."""
    exercise = _int_field(1, local_id) + _s(2, "Test Rowing")
    exercise += (_s(3, "Brisk") if with_type else b"") + _s(5, "Rowing")
    exercise += _d(7, 7.25) + _bytes_field(8, EXERCISE_ID)
    category = _int_field(1, local_id) + _s(2, "Test Rowing") + _s(3, "Rowing")
    category += (_s(5, "Pace") if with_type else b"") + _int_field(6, -1)
    category += _bytes_field(7, CATEGORY_ID) + _int_field(9, CATEGORY_UPDATED)
    profile = _d(1, 150.5) + _d(2, 2345.25) + _int_field(3, 2)
    return (
        _int_field(1, local_id)
        + _int_field(2, DAY_NUM)
        + _bytes_field(3, exercise)
        + _bytes_field(4, category)
        + _bytes_field(5, profile)
        + _int_field(6, 40)
        + _d(7, 321.5)
        + _bytes_field(8, ENTRY_ID)
        + _int_field(9, deleted)
        + _int_field(10, 0)
        + _int_field(11, UPDATED)
        + _int_field(12, 0)
        + _int_field(13, flag_13)
    )


def test_decode_reads_every_field_of_an_app_message():
    entry = ExerciseLogEntry.decode(app_message())
    assert entry.unique_id == ENTRY_ID and entry.day_number == DAY_NUM
    assert entry.exercise == EXERCISE
    assert entry.category == CATEGORY
    assert entry.profile == PROFILE
    assert (entry.minutes, entry.calories, entry.last_updated) == (40, 321.5, UPDATED)
    assert not entry.deleted and entry.flag_13 == 0 and entry.local_id == -1


def test_absent_optional_texts_read_as_none():
    entry = ExerciseLogEntry.decode(app_message(with_type=False))
    assert entry.exercise.type is None and entry.category.type_caption is None


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"deleted": 1}, {"flag_13": 1}, {"local_id": 4242}, {"with_type": False}],
)
def test_encode_reproduces_the_app_bytes(kwargs):
    raw = app_message(**kwargs)
    assert ExerciseLogEntry.decode(raw).encode() == raw


def test_a_new_entry_built_from_values_matches_the_app_bytes():
    entry = ExerciseLogEntry(ENTRY_ID, DAY_NUM, EXERCISE, CATEGORY, PROFILE, 40, 321.5, UPDATED)
    assert entry.encode() == app_message()


def test_deleted_at_flips_only_the_flag_and_the_clock():
    entry = ExerciseLogEntry.decode(app_message())
    gone = entry.deleted_at(UPDATED + 5)
    assert gone.deleted and gone.last_updated == UPDATED + 5
    assert (gone.exercise, gone.minutes, gone.calories) == (EXERCISE, 40, 321.5)


def test_transaction_carries_exercise_entries_in_field_8_only():
    transaction = encode_transaction(7, [], exercise_log_entries=(app_message(),))
    assert [n for n, _, _ in _fields(transaction)] == [1, 8, 16]
    assert exercise_log_entries(transaction) == [ExerciseLogEntry.decode(app_message())]
    assert food_log_entries(transaction) == []


_SCHEMA = """
CREATE TABLE ExerciseLogEntries (
    Id INTEGER, Date INTEGER, ExerciseName VARCHAR(60), ExerciseId INTEGER,
    ExerciseCategoryId INTEGER, CurrentWeight FLOAT, CurrentEER FLOAT,
    CurrentActivityLevel INTEGER, Minutes INTEGER, CaloriesBurned FLOAT, UniqueId BLOB,
    ExerciseUniqueId BLOB, Deleted INTEGER, LocallyMigratedRecord INTEGER, LastUpdated INTEGER
);
CREATE TABLE ActiveExercises (
    Id INTEGER, Name VARCHAR(60), Type VARCHAR(60), Image VARCHAR(25), Mets FLOAT,
    LastUsed INTEGER, LastMinutes INTEGER, LastCalories FLOAT, Visible INTEGER, UniqueId BLOB,
    ExerciseCategoryUniqueId BLOB, LocallyMigratedRecord INTEGER, LastUpdated INTEGER
);
CREATE TABLE ActiveExerciseCategories (
    Id INTEGER, Name VARCHAR(30), Image VARCHAR(20), TypeCaption VARCHAR(20),
    DefaultExerciseId INTEGER, DefaultExerciseUniqueId BLOB, UniqueId BLOB,
    LocallyMigratedRecord INTEGER, LastUpdated INTEGER
);
"""


def tiny_database(*, deleted: int = 0) -> bytes:
    """An invented account database holding the entry of ``app_message``."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(_SCHEMA)
        connection.execute(
            "INSERT INTO ActiveExerciseCategories VALUES (-1, 'Test Rowing', 'Rowing', 'Pace',"
            " -1, ?, ?, 0, ?)",
            (EXERCISE_ID, CATEGORY_ID, CATEGORY_UPDATED),
        )
        exercise_row = "INSERT INTO ActiveExercises VALUES (-1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1)"
        connection.execute(
            exercise_row,
            ("Test Rowing", "Brisk", "Rowing", 7.25, 20, 40, 321.5, 1, EXERCISE_ID, CATEGORY_ID),
        )
        connection.execute(
            exercise_row,
            (
                "Test Skipping",
                None,
                "Rowing",
                9.0,
                10,
                15,
                120.0,
                0,
                OTHER_EXERCISE_ID,
                CATEGORY_ID,
            ),
        )
        connection.execute(
            "INSERT INTO ExerciseLogEntries VALUES (-1, ?, 'Test Rowing', -1, -1, 150.5, 2345.25,"
            " 2, 40, 321.5, ?, ?, ?, 0, ?)",
            (DAY_NUM, ENTRY_ID, EXERCISE_ID, deleted, UPDATED),
        )
        connection.commit()
        return connection.serialize()
    finally:
        connection.close()


@pytest.mark.parametrize(("deleted", "kwargs"), [(0, {}), (1, {"deleted": 1}), (4, {"flag_13": 1})])
def test_the_account_database_rows_rebuild_the_app_bytes(deleted, kwargs):
    entry = exercise_entry_from_account_db(tiny_database(deleted=deleted), ENTRY_ID.hex())
    assert entry.encode() == app_message(**kwargs)


def test_an_entry_missing_from_the_database_is_named():
    with pytest.raises(ExerciseLogError, match="ee" * 16):
        exercise_entry_from_account_db(tiny_database(), "ee" * 16)


def test_known_exercises_lists_the_account_exercises_last_used_first():
    known = known_exercises(tiny_database())
    assert [k.exercise.name for k in known] == ["Test Rowing", "Test Skipping"]
    first = known[0]
    assert (first.exercise, first.category) == (EXERCISE, CATEGORY)
    assert (first.visible, first.last_used, first.last_minutes, first.last_calories) == (
        True,
        20,
        40,
        321.5,
    )
    assert known[1].exercise.type is None and not known[1].visible


def test_known_exercise_looks_one_up_by_id_and_names_a_missing_one():
    assert known_exercise(tiny_database(), EXERCISE_ID.hex()).exercise_id == EXERCISE_ID.hex()
    with pytest.raises(ExerciseLogError, match="not in the account database"):
        known_exercise(tiny_database(), "ee" * 16)


def test_latest_profile_comes_from_the_latest_live_entry():
    assert latest_profile(tiny_database()) == PROFILE
    with pytest.raises(ExerciseLogError, match="no live exercise entry"):
        latest_profile(tiny_database(deleted=1))
