"""Writing a diary food entry in plain SERVINGS through the app's sync gateway.

:mod:`lose_it.core.food_log_write` logs grams or millilitres only, on purpose.
Some foods have no weight: a custom "1 calorie" food (1 kcal per serving),
logged N times to move a day's budget by N calories, is the case this module
exists for. It writes the same ``FoodLogEntry`` message (transaction field 7)
with the app's plain-serving measure (``31 Serving/Servings``), and nothing else:

* the food must be in the account's ``ActiveFoods`` with a plain-serving
  measure (its last-used one, or a stored ``ActiveFoodServings`` row). A food
  the account has never used is acknowledged by the server and then dropped,
  so it is refused before sending; a food sized in grams or millilitres is
  refused too (it goes through the gram writer);
* the serving is sized from the account database the way the app sizes it:
  ``baseUnits`` and the nutrient totals scale with the number of servings.

The send and the checks are the gram writer's own (one transaction, sent once;
the server's acknowledgement and a change-feed read-back are required; never
resent), so a failure raises :class:`~lose_it.core.food_log_write.FoodLogWriteError`
naming the entry. Layout and proof: ``docs/gateway-food-log.md``.
"""

from __future__ import annotations

import math
import sqlite3
import uuid
from datetime import date

from ._dates import day_number_for
from ._gateway_write import now_ms
from ._http import HttpClient
from .food_log import (
    MEASURE_GRAM,
    MEASURE_MILLILITER,
    MEASURE_SERVING,
    EntryContext,
    FoodIdentifier,
    FoodLogEntry,
    FoodLogError,
    Serving,
)
from .food_log_db import COLUMN_NUTRIENTS, _column, _query_one
from .food_log_write import (
    MEALS,
    FoodEntryWrite,
    _check_nutrients,
    _check_rows,
    _read_back,
    _section_row,
    _send,
)

_WEIGHT_MEASURES = frozenset({MEASURE_GRAM[0], MEASURE_MILLILITER[0]})
_FOOD_SQL = "SELECT * FROM ActiveFoods WHERE UniqueId = ?"
_SERVING_SQL = """
SELECT Quantity, BaseMultiplier FROM ActiveFoodServings
WHERE FoodUniqueId = ? AND MeasureId = ? AND (Deleted IS NULL OR Deleted = 0)
"""


def _check_servings(servings: float) -> None:
    if isinstance(servings, bool) or not math.isfinite(servings) or servings <= 0:
        raise ValueError(f"servings must be a finite number > 0, got {servings!r}")


def _base_per_serving(db_bytes: bytes, row: sqlite3.Row, food_id: str) -> float:
    """Base units in ONE plain serving of the food, from its last serving or a stored one."""
    measure_id = row["MeasureId"]
    if measure_id in _WEIGHT_MEASURES:
        raise FoodLogError(
            f"food {food_id} is sized in {row['MeasureNamePlural'] or measure_id}, not plain "
            "servings; log it in grams or millilitres with lose_it.core.food_log_write"
        )
    if measure_id == MEASURE_SERVING[0] and (row["LastServingQuantity"] or 0) > 0:
        return float(row["LastServingBaseUnits"] / row["LastServingQuantity"])
    stored = _query_one(db_bytes, _SERVING_SQL, (row["UniqueId"], MEASURE_SERVING[0]))
    if stored is None or not stored["Quantity"] or not stored["BaseMultiplier"]:
        raise FoodLogError(
            f"food {food_id} has no plain-serving measure in the account database "
            f"(last used in measure {measure_id}); nothing sent"
        )
    return float(stored["BaseMultiplier"] / stored["Quantity"])


def food_servings_from_account_db(
    db_bytes: bytes, food_id: str, servings: float
) -> tuple[FoodIdentifier, Serving]:
    """The food ``food_id`` (``ActiveFoods.UniqueId`` hex) sized to ``servings`` plain servings.

    The serving's nutrients are the entry totals the app would send: the food's
    last serving per base unit, times the new ``baseUnits``. Unknown nutrients
    (``-1`` or empty) stay out.
    """
    _check_servings(servings)
    row = _query_one(db_bytes, _FOOD_SQL, (bytes.fromhex(food_id),))
    if row is None:
        raise FoodLogError(
            f"food {food_id} is not in the account database (ActiveFoods); the gateway drops an "
            "entry for a food the account has never used, so nothing is sent"
        )
    last_base = row["LastServingBaseUnits"]
    if not last_base or last_base <= 0:
        raise FoodLogError(f"food {food_id} has no last serving to take its nutrients from")
    base_units = servings * _base_per_serving(db_bytes, row, food_id)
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
    return food, Serving(float(servings), base_units, MEASURE_SERVING, nutrients)


def new_food_servings_entry(
    *, food: FoodIdentifier, serving: Serving, day: date, meal: int, entry_order: int
) -> FoodLogEntry:
    """A new plain-serving entry, shaped like the app's (fresh uuid4 id, ``context.id = -1``).

    ``serving`` comes from :func:`food_servings_from_account_db`; any other
    measure is refused.
    """
    if serving.measure != MEASURE_SERVING:
        raise ValueError(
            f"serving must be in plain servings {MEASURE_SERVING}, got {serving.measure}"
        )
    _check_servings(serving.quantity)
    if not math.isfinite(serving.base_units) or serving.base_units <= 0:
        raise ValueError(f"base_units must be a finite number > 0, got {serving.base_units}")
    if meal not in MEALS:
        raise ValueError(f"meal must be one of {MEALS}, got {meal}")
    if len(food.unique_id) != 16:
        raise ValueError(f"food unique id must be 16 bytes, got {len(food.unique_id)}")
    _check_nutrients(serving.nutrients)
    now = now_ms()
    context = EntryContext(
        unique_id=uuid.uuid4().bytes,
        day_number=day_number_for(day),
        meal=meal,
        entry_order=entry_order,
        last_updated=now,
        created=now,
    )
    return FoodLogEntry(context, food, serving)


def add_food_servings_entry(
    http: HttpClient,
    *,
    food_id: str,
    servings: float,
    day: date,
    meal: int,
    entry_order: int,
    section: int | None = None,
    db_bytes: bytes | None = None,
) -> FoodEntryWrite:
    """Log ``servings`` plain servings of the account's food ``food_id`` and read the entry back.

    ``db_bytes`` is the account database (``http.fetch_user_database()``,
    ~14 MB: give the client a 180 s timeout); it is downloaded when absent.
    ``section`` files a snacks (``meal = 3``) entry under 1 morning,
    2 afternoon or 3 plain snacks, in the same transaction.
    """
    food, serving = food_servings_from_account_db(
        db_bytes or http.fetch_user_database(), food_id, servings
    )
    entry = new_food_servings_entry(
        food=food, serving=serving, day=day, meal=meal, entry_order=entry_order
    )
    return send_food_servings_entry(http, entry, section=section)


def send_food_servings_entry(
    http: HttpClient, entry: FoodLogEntry, *, section: int | None = None
) -> FoodEntryWrite:
    """Send ONE plain-serving entry built by :func:`new_food_servings_entry` and read it back.

    For a caller that records the entry id before sending: build the entry,
    store ``entry.context.unique_id.hex()`` (or set your own 16-byte id with
    ``dataclasses.replace``), then send it here. Sent once, never resent.
    """
    if entry.context.deleted or entry.serving.measure != MEASURE_SERVING:
        raise ValueError(
            f"entry {entry.context.unique_id.hex()} is deleted or not in plain servings; "
            "grams and millilitres go through lose_it.core.food_log_write"
        )
    if entry.context.meal not in MEALS or len(entry.context.unique_id) != 16:
        raise ValueError(f"entry {entry.context.unique_id.hex()} has a bad meal or id length")
    rows = _section_row(entry, section)
    transaction_id, started = _send(http, [entry], rows)
    stored = _read_back(http, [entry], started)[0]
    _check_rows(http, rows, started)
    return FoodEntryWrite(entry.context.unique_id.hex(), transaction_id, stored)
