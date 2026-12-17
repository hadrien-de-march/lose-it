"""The gateway's ``FoodLogEntry`` message (transaction field 7).

Every value here is invented. ``_app_message`` spells the message out field by
field with the raw protobuf helpers, independently of the encoder under test, in
the layout decoded from the change feed (see ``docs/gateway-food-log.md``): the
encoder must reproduce it byte for byte, and must build it from the account
database rows alone.
"""

from __future__ import annotations

import sqlite3
import struct

import pytest

from lose_it.core.food_log import (
    MEASURE_GRAM,
    MEASURE_MILLILITER,
    EntryContext,
    FoodIdentifier,
    FoodLogEntry,
    Serving,
    display_quantity,
    food_log_entries,
)
from lose_it.core.food_log_write import entry_from_account_db
from lose_it.core.gateway import _bytes_field, _fields, _int_field, _key, encode_transaction

ENTRY_ID = bytes.fromhex("0f1e2d3c4b5a49788796a5b4c3d2e1f0")
FOOD_ID = bytes.fromhex("00112233445566778899aabbccddeeff")
DAY_NUM = 9480
UPDATED = 1_797_000_000_000
CREATED = 1_796_999_000_000


def _d(number: int, value: float) -> bytes:
    return _key(number, 1) + struct.pack("<d", value)


def _s(number: int, value: str) -> bytes:
    return _bytes_field(number, value.encode())


def _app_message(*, deleted: int = 0, local_id: int = -1) -> bytes:
    """An invented 150 g entry, laid out exactly as the feed carries one."""
    context = (
        _int_field(1, local_id)
        + _int_field(2, DAY_NUM)
        + _int_field(3, 2)
        + _int_field(4, 4)
        + _bytes_field(5, ENTRY_ID)
        + _int_field(6, deleted)
        + _int_field(7, 0)
        + _int_field(8, UPDATED)
        + _int_field(9, 0)
        + _int_field(12, CREATED)
    )
    food = (
        _int_field(1, -1)
        + _s(2, "Test Lentil Soup")
        + _int_field(3, -1)
        + _int_field(4, 0)
        + _s(5, "Test Brand")
        + _s(6, "Soup")
        + _s(7, "Soup")
        + _bytes_field(8, FOOD_ID)
    )
    size = (
        _s(1, "150  Grams")
        + _d(2, 1.5)
        + _d(3, 150.0)
        + _bytes_field(4, _int_field(1, 8) + _s(2, "Gram") + _s(3, "Grams"))
        + _int_field(5, 0)
    )
    fixed = [1.5, 180.0, 4.5, -1.0, -1.0, 600.0, 27.0, 9.0, 3.0, 12.0]
    nutrients = b"".join(_d(n, v) for n, v in enumerate(fixed, start=1))
    for name, value in (
        ("energy", 180.0),
        ("fat", 4.5),
        ("sodium", 600.0),
        ("carbohydrate", 27.0),
        ("fiber", 9.0),
        ("sugar", 3.0),
        ("protein", 12.0),
        ("iron", 3.3),
    ):
        nutrients += _bytes_field(13, _s(1, name) + _d(2, value))
    serving = _bytes_field(1, size) + _bytes_field(2, nutrients)
    return _bytes_field(2, context) + _bytes_field(3, food) + _bytes_field(4, serving)


def test_decode_reads_every_field_of_an_app_message():
    entry = FoodLogEntry.decode(_app_message())
    assert entry.context == EntryContext(ENTRY_ID, DAY_NUM, 2, 4, UPDATED, CREATED, False, -1)
    assert entry.food == FoodIdentifier(FOOD_ID, "Test Lentil Soup", "Test Brand", "Soup", 0)
    assert entry.serving.quantity == 150.0
    assert entry.serving.base_units == 1.5
    assert entry.serving.measure == MEASURE_GRAM
    assert entry.serving.display == "150  Grams"
    assert entry.serving.nutrients["calories"] == 180.0
    assert entry.serving.nutrients["carbohydrates"] == 27.0
    assert entry.serving.nutrients["iron"] == 3.3
    assert "saturated_fat" not in entry.serving.nutrients  # unknown: -1, absent from the map


@pytest.mark.parametrize("kwargs", [{}, {"deleted": 1}, {"local_id": 4242}])
def test_encode_reproduces_the_app_bytes(kwargs):
    raw = _app_message(**kwargs)
    assert FoodLogEntry.decode(raw).encode() == raw


def test_a_new_entry_built_from_values_matches_the_app_bytes():
    nutrients = {
        "calories": 180.0,
        "fat": 4.5,
        "sodium": 600.0,
        "carbohydrates": 27.0,
        "fiber": 9.0,
        "sugars": 3.0,
        "protein": 12.0,
        "iron": 3.3,
    }
    entry = FoodLogEntry(
        EntryContext(ENTRY_ID, DAY_NUM, 2, 4, UPDATED, CREATED),
        FoodIdentifier(FOOD_ID, "Test Lentil Soup", "Test Brand", "Soup"),
        Serving(150.0, 1.5, MEASURE_GRAM, nutrients),
    )
    assert entry.encode() == _app_message()


def test_deleted_at_flips_only_the_flag_and_the_clock():
    entry = FoodLogEntry.decode(_app_message())
    gone = entry.deleted_at(UPDATED + 5)
    assert gone.context.deleted and gone.context.last_updated == UPDATED + 5
    assert gone.food == entry.food and gone.serving == entry.serving


_SCHEMA = """
CREATE TABLE FoodLogEntries (
    Id INTEGER, Date INTEGER, MealType INTEGER, EntryOrder INTEGER, BaseUnits REAL,
    Quantity REAL, MeasureId INTEGER, MeasureName TEXT, MeasureNamePlural TEXT,
    Calories REAL, Fat REAL, SaturatedFat REAL, Cholesterol REAL, Sodium REAL,
    Carbohydrates REAL, Fiber REAL, Sugars REAL, Protein REAL,
    MonounsaturatedFat REAL, PolyunsaturatedFat REAL, TransFat REAL,
    Calcium REAL, Iron REAL, Magnesium REAL, Phosphorus REAL, Potassium REAL,
    Zinc REAL, VitaminA REAL, VitaminC REAL, Thiamin REAL, Riboflavin REAL,
    Niacin REAL, Folate REAL, VitaminB6 REAL, VitaminB12 REAL, Caffeine REAL,
    UniqueId BLOB, FoodUniqueId BLOB, Deleted INTEGER, Created INTEGER, LastUpdated INTEGER
);
CREATE TABLE ActiveFoods (
    UniqueId BLOB, Name TEXT, ProductName TEXT, ProductType INTEGER, Image TEXT
);
CREATE TABLE CustomFoods (UniqueId BLOB, Name TEXT);
"""


def tiny_database() -> bytes:
    """An invented account database holding the entry of ``_app_message``."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(_SCHEMA)
        connection.execute(
            "INSERT INTO ActiveFoods VALUES (?, 'Test Lentil Soup', 'Test Brand', 0, 'Soup')",
            (FOOD_ID,),
        )
        connection.execute(
            "INSERT INTO FoodLogEntries (Id, Date, MealType, EntryOrder, BaseUnits, Quantity,"
            " MeasureId, MeasureName, MeasureNamePlural, Calories, Fat, SaturatedFat,"
            " Cholesterol, Sodium, Carbohydrates, Fiber, Sugars, Protein, Iron, Caffeine,"
            " UniqueId, FoodUniqueId, Deleted, Created, LastUpdated)"
            " VALUES (-1, ?, 2, 4, 1.5, 150.0, 8, 'Gram', 'Grams', 180.0, 4.5, -1.0, NULL,"
            " 600.0, 27.0, 9.0, 3.0, 12.0, 3.3, 0.0, ?, ?, 0, ?, ?)",
            (DAY_NUM, ENTRY_ID, FOOD_ID, CREATED, UPDATED),
        )
        connection.commit()
        return connection.serialize()
    finally:
        connection.close()


def test_the_account_database_rows_rebuild_the_app_bytes():
    entry = entry_from_account_db(tiny_database(), ENTRY_ID.hex())
    assert entry.encode() == _app_message()


def test_transaction_carries_food_entries_in_field_7():
    transaction = encode_transaction(7, [], food_log_entries=(_app_message(),))
    assert [n for n, _, _ in _fields(transaction)] == [1, 7, 16]
    exercise = _bytes_field(8, _int_field(1, 1))
    assert food_log_entries(transaction + exercise) == [FoodLogEntry.decode(_app_message())]


@pytest.mark.parametrize(
    ("quantity", "measure", "label"),
    [
        (45.0, MEASURE_GRAM, "45  Grams"),
        (1.0, MEASURE_GRAM, "1  Gram"),
        (250.0, MEASURE_MILLILITER, "250  Milliliters"),
        (12.5, MEASURE_GRAM, "12 1/2 Grams"),
        (3.8, MEASURE_GRAM, "3 3/4 Grams"),
        (0.41, MEASURE_GRAM, "1/3 Gram"),
        (0.09, MEASURE_GRAM, "1/8 Gram"),
    ],
)
def test_display_quantity_follows_the_app_label(quantity, measure, label):
    assert display_quantity(quantity, measure) == label
