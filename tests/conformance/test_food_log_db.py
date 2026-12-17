"""Sizing a food from the account database. Every value is invented."""

from __future__ import annotations

import sqlite3

import pytest

from lose_it.core.food_log import MEASURE_GRAM, MEASURE_MILLILITER, FoodLogError
from lose_it.core.food_log_db import COLUMN_NUTRIENTS, _column, food_serving_from_account_db

GRAM_FOOD = bytes.fromhex("10" * 16)
CUP_FOOD = bytes.fromhex("20" * 16)
BARE_FOOD = bytes.fromhex("30" * 16)


def _database() -> bytes:
    columns = ", ".join(f"LastServing{_column(n)} REAL" for n in COLUMN_NUTRIENTS)
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            "CREATE TABLE ActiveFoods (UniqueId BLOB, Name TEXT, ProductName TEXT,"
            " ProductType INTEGER, Image TEXT, MeasureId INTEGER, LastServingQuantity REAL,"
            f" LastServingBaseUnits REAL, {columns});"
            "CREATE TABLE ActiveFoodServings (FoodUniqueId BLOB, MeasureId INTEGER,"
            " Quantity REAL, BaseMultiplier REAL, Deleted INTEGER);"
        )
        insert = (
            "INSERT INTO ActiveFoods (UniqueId, Name, ProductName, ProductType, Image, MeasureId,"
            " LastServingQuantity, LastServingBaseUnits, LastServingCalories, LastServingProtein,"
            " LastServingSaturatedFat) VALUES (?, ?, 'Test Brand', 0, 'Img', ?, ?, ?, ?, ?, -1)"
        )
        # last used as 200 g = 2 base units (a food described per 100 g)
        connection.execute(insert, (GRAM_FOOD, "Test Oats", 8, 200.0, 2.0, 760.0, 26.0))
        # last used as 1 cup = 1 base unit; a stored serving says 240 ml = 1 base unit
        connection.execute(insert, (CUP_FOOD, "Test Milk", 3, 1.0, 1.0, 120.0, 8.0))
        connection.execute(
            "INSERT INTO ActiveFoodServings VALUES (?, 11, 240.0, 1.0, 0)", (CUP_FOOD,)
        )
        connection.execute(insert, (BARE_FOOD, "Test Bar", 31, 1.0, 1.0, 200.0, 10.0))
        connection.commit()
        return connection.serialize()
    finally:
        connection.close()


def test_a_gram_food_scales_from_its_last_serving():
    food, serving = food_serving_from_account_db(_database(), GRAM_FOOD.hex(), 50.0, "g")
    assert food.unique_id == GRAM_FOOD and food.name == "Test Oats" and food.brand == "Test Brand"
    assert serving.measure == MEASURE_GRAM and serving.quantity == 50.0
    assert serving.base_units == pytest.approx(0.5)
    assert serving.nutrients == pytest.approx({"calories": 190.0, "protein": 6.5})


def test_another_measure_uses_the_stored_millilitre_serving():
    _, serving = food_serving_from_account_db(_database(), CUP_FOOD.hex(), 120.0, "ml")
    assert serving.measure == MEASURE_MILLILITER
    assert serving.base_units == pytest.approx(0.5)
    assert serving.nutrients["calories"] == pytest.approx(60.0)


def test_a_food_with_no_gram_serving_is_refused_by_name():
    with pytest.raises(FoodLogError, match=BARE_FOOD.hex()):
        food_serving_from_account_db(_database(), BARE_FOOD.hex(), 30.0, "g")


def test_unknown_food_and_unit_are_refused():
    with pytest.raises(FoodLogError, match="not in the account database"):
        food_serving_from_account_db(_database(), "ab" * 16, 30.0, "g")
    with pytest.raises(ValueError, match="grams or millilitres"):
        food_serving_from_account_db(_database(), GRAM_FOOD.hex(), 1.0, "oz")
