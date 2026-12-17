"""Food log entries and foods read from the account database, in gateway shape.

The account database (``GET /user/database``) is the app's own view. Two reads
feed the write path:

* :func:`entry_from_account_db` rebuilds an existing entry exactly as the
  gateway carries it (byte for byte for 129 of 148 feed entries checked on
  2026-12-17; the rest only add the server's own ``weight`` map key). The one
  field the database does not keep is the sending device's local row id
  (``context.id``): it reads ``-1``, which is what non-app writers send.
* :func:`food_serving_from_account_db` sizes a food the account already used,
  in grams or millilitres, from its ``ActiveFoods`` row: ``baseUnits`` scale
  with the amount in the food's last-used measure (held for 2,903 of 2,999
  recent gram/millilitre entries), and the nutrients are the last serving's
  totals per base unit (2,968 of 3,000).
"""

from __future__ import annotations

import sqlite3

from .account_db import connect
from .food_log import (
    FIXED_NUTRIENTS,
    MEASURE_GRAM,
    MEASURE_MILLILITER,
    NUTRIENT_MAP_ORDER,
    EntryContext,
    FoodIdentifier,
    FoodLogEntry,
    FoodLogError,
    Serving,
)

_UNITS = {"g": MEASURE_GRAM, "ml": MEASURE_MILLILITER}

#: Nutrient names that have a ``FoodLogEntries`` column (``weight`` has none).
COLUMN_NUTRIENTS = tuple(
    dict.fromkeys([*FIXED_NUTRIENTS, *(name for _, name in NUTRIENT_MAP_ORDER if name != "weight")])
)


def _column(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


_ENTRY_SQL = """
SELECT f.*, a.Name AS food_name, a.ProductName AS brand, a.Image AS image,
       a.ProductType AS product_type, c.Name AS custom_name
FROM FoodLogEntries f
LEFT JOIN ActiveFoods a ON a.UniqueId = f.FoodUniqueId
LEFT JOIN CustomFoods c ON c.UniqueId = f.FoodUniqueId
WHERE f.UniqueId = ?
"""

_FOOD_SQL = "SELECT * FROM ActiveFoods WHERE UniqueId = ?"
_FOOD_SERVING_SQL = """
SELECT Quantity, BaseMultiplier FROM ActiveFoodServings
WHERE FoodUniqueId = ? AND MeasureId = ? AND (Deleted IS NULL OR Deleted = 0)
"""


def _query_one(db_bytes: bytes, sql: str, params: tuple[object, ...]) -> sqlite3.Row | None:
    connection = connect(db_bytes)
    try:
        row: sqlite3.Row | None = connection.execute(sql, params).fetchone()
        return row
    finally:
        connection.close()


def _entry_from_row(row: sqlite3.Row) -> FoodLogEntry:
    context = EntryContext(
        unique_id=row["UniqueId"],
        day_number=row["Date"],
        meal=row["MealType"],
        entry_order=row["EntryOrder"],
        last_updated=row["LastUpdated"],
        created=row["Created"],
        deleted=bool(row["Deleted"]),
        local_id=row["Id"],
    )
    food = FoodIdentifier(
        unique_id=row["FoodUniqueId"],
        name=row["food_name"] or row["custom_name"] or "",
        brand=row["brand"] or "",
        image=row["image"] or "",
        product_type=row["product_type"] or 0,
    )
    nutrients = {n: float(row[_column(n)]) for n in COLUMN_NUTRIENTS if row[_column(n)] is not None}
    measure = (row["MeasureId"], row["MeasureName"], row["MeasureNamePlural"])
    serving = Serving(row["Quantity"], row["BaseUnits"], measure, nutrients)
    return FoodLogEntry(context, food, serving)


def entry_from_account_db(db_bytes: bytes, entry_id: str) -> FoodLogEntry:
    """The entry ``entry_id`` (``UniqueId`` hex) as the gateway carries it."""
    row = _query_one(db_bytes, _ENTRY_SQL, (bytes.fromhex(entry_id),))
    if row is None:
        raise FoodLogError(f"entry {entry_id} is not in the account database")
    return _entry_from_row(row)


def _base_units(db_bytes: bytes, row: sqlite3.Row, amount: float, unit: str) -> float:
    """``amount`` of ``unit`` in the food's base units, from the last-used or a stored serving."""
    measure_id = _UNITS[unit][0]
    if row["MeasureId"] == measure_id and (row["LastServingQuantity"] or 0) > 0:
        return amount * row["LastServingBaseUnits"] / row["LastServingQuantity"]
    serving = _query_one(db_bytes, _FOOD_SERVING_SQL, (row["UniqueId"], measure_id))
    if serving is None or not serving["Quantity"]:
        raise FoodLogError(
            f"food {row['UniqueId'].hex()} has no {unit} serving in the account database "
            f"(last used in measure {row['MeasureId']}); size it from a food search instead"
        )
    return float(amount * serving["BaseMultiplier"] / serving["Quantity"])


def food_serving_from_account_db(
    db_bytes: bytes, food_id: str, amount: float, unit: str
) -> tuple[FoodIdentifier, Serving]:
    """The food ``food_id`` (``ActiveFoods.UniqueId`` hex) sized to ``amount`` g or ml.

    The returned serving's nutrients are the entry totals the app would send.
    """
    if unit not in _UNITS:
        raise ValueError(f"unit must be 'g' or 'ml' (grams or millilitres only), got {unit!r}")
    row = _query_one(db_bytes, _FOOD_SQL, (bytes.fromhex(food_id),))
    if row is None:
        raise FoodLogError(f"food {food_id} is not in the account database (ActiveFoods)")
    last_base = row["LastServingBaseUnits"]
    if not last_base or last_base <= 0:
        raise FoodLogError(f"food {food_id} has no last serving to take its nutrients from")
    base_units = _base_units(db_bytes, row, amount, unit)
    nutrients: dict[str, float] = {}
    for name in COLUMN_NUTRIENTS:
        value = row[f"LastServing{_column(name)}"]
        if value is not None and value >= 0:
            nutrients[name] = value / last_base * base_units
    food = FoodIdentifier(
        bytes(row["UniqueId"]),
        row["Name"] or "",
        row["ProductName"] or "",
        row["Image"] or "",
        int(row["ProductType"] or 0),
    )
    return food, Serving(amount, base_units, _UNITS[unit], nutrients)
