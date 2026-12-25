"""The food rows the app sends with the first entry of a food new to the account.

The gateway acknowledges, then drops, an entry whose food the account has
never logged, and the app does not show an entry whose food has no
``ActiveFoods`` row it received. When the app logs a search result for the
first time, its transaction carries, besides the entry (field 7):

* field 2, the food's ``ActiveFoods`` row::

      ActiveFood { id=1 (-1), foodIdentifier=2 (the entry's), lastServing=3 (the
                   entry's foodServing, servingSize field 5 = 1), visible=4 (1),
                   lastUsed=5 (hours since 2001-01-01, local time), totalUsages=6,
                   visibleInMyFoods=7 (1), 8=0, lastUpdated=9 (the entry's) }

* field 29, one ``ActiveFoodServings`` row per measure::

      ActiveFoodServing { foodUniqueId=1, measureId=2, quantity=3 (double),
                          baseMultiplier=4 (double), created=5, lastUpdated=6, deleted=7 }

  a row for the measure logged (the entry's quantity and base units), plus one
  for the food's default serving when its measure differs, per one base unit.

Read from the change feed of an account on 2026-12-20: 75 of 75 first logs by
the app carry exactly these rows (see ``docs/gateway-food-log.md``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from ._http import HttpClient
from .food_log import (
    _WIRE_TO_NAME,
    FoodIdentifier,
    FoodLogEntry,
    FoodLogError,
    Serving,
    _blob,
    _double,
    _double_field,
    _int,
)
from .food_search import AppFood
from .gateway import _bytes_field, _fields, _int_field, fetch_changes

TRANSACTION_ACTIVE_FOODS = 2
TRANSACTION_FOOD_SERVINGS = 29
#: 2001-01-01T00:00:00Z, the origin of ``ActiveFoods.LastUsed`` (hours).
_EPOCH_2001_S = 978_307_200

#: Search nutrient labels (:mod:`lose_it.core.food_search`) to entry nutrient names.
_SEARCH_FIXED = {
    "calories": "calories",
    "total_fat_g": "fat",
    "saturated_fat_g": "saturated_fat",
    "cholesterol_mg": "cholesterol",
    "sodium_mg": "sodium",
    "carb_g": "carbohydrates",
    "fiber_g": "fiber",
    "sugar_g": "sugars",
    "protein_g": "protein",
}


@dataclass(frozen=True)
class FoodServingRow:
    """An ``ActiveFoodServings`` row (transaction field 29)."""

    food_id: bytes
    measure_id: int
    quantity: float
    base_multiplier: float
    created: int
    last_updated: int
    deleted: bool = False

    def encode(self) -> bytes:
        out = _bytes_field(1, self.food_id) + _int_field(2, self.measure_id)
        out += _double_field(3, self.quantity) + _double_field(4, self.base_multiplier)
        out += _int_field(5, self.created) + _int_field(6, self.last_updated)
        return out + _int_field(7, 1 if self.deleted else 0)

    @classmethod
    def decode(cls, buf: bytes) -> FoodServingRow:
        f = _fields(buf)
        return cls(
            _blob(f, 1),
            _int(f, 2),
            _double(f, 3),
            _double(f, 4),
            _int(f, 5),
            _int(f, 6),
            bool(_int(f, 7)),
        )


@dataclass(frozen=True)
class ActiveFoodRow:
    """An ``ActiveFoods`` row (transaction field 2)."""

    food: FoodIdentifier
    serving: Serving
    last_used: int
    total_usages: int
    last_updated: int
    visible: bool = True
    visible_in_my_foods: bool = True

    def encode(self) -> bytes:
        out = _int_field(1, -1) + _bytes_field(2, self.food.encode())
        out += _bytes_field(3, self.serving.encode(size_flag=1))
        out += _int_field(4, int(self.visible)) + _int_field(5, self.last_used)
        out += _int_field(6, self.total_usages) + _int_field(7, int(self.visible_in_my_foods))
        return out + _int_field(8, 0) + _int_field(9, self.last_updated)

    @classmethod
    def decode(cls, buf: bytes) -> ActiveFoodRow:
        f = _fields(buf)
        return cls(
            food=FoodIdentifier.decode(_blob(f, 2)),
            serving=Serving.decode(_blob(f, 3)),
            last_used=_int(f, 5),
            total_usages=_int(f, 6),
            last_updated=_int(f, 9),
            visible=bool(_int(f, 4)),
            visible_in_my_foods=bool(_int(f, 7)),
        )


@dataclass(frozen=True)
class NewFoodRows:
    """Everything a first entry of a new food carries besides the entry itself."""

    active_food: ActiveFoodRow
    servings: tuple[FoodServingRow, ...]


def last_used_hour(epoch_ms: int, hours_from_gmt: float) -> int:
    """``ActiveFoods.LastUsed``: whole hours since 2001-01-01, in the account's local time."""
    return math.floor((epoch_ms / 1000 - _EPOCH_2001_S) / 3600 + hours_from_gmt)


def food_identifier(food: AppFood) -> FoodIdentifier:
    """The entry's ``foodIdentifier`` for a search result, as the app fills it."""
    return FoodIdentifier(food.unique_id, food.name, food.brand, food.image, food.product_type)


def entry_nutrients(food: AppFood, base_units: float) -> dict[str, float]:
    """The entry's nutrient totals for ``base_units`` of a search result, under entry names.

    Unknown values (negative) are left out; a named nutrient the entry does not
    know is dropped, and ``weight`` is never sent.
    """
    out: dict[str, float] = {}
    for label, value in food.nutrients_for(base_units).items():
        name = _SEARCH_FIXED.get(label) or _WIRE_TO_NAME.get(label)
        if name and name != "weight" and value >= 0 and name not in out:
            out[name] = value
    return out


def base_units_for(food: AppFood, amount: float, unit: str) -> float:
    """``amount`` grams (``unit`` "g") or millilitres ("ml") of a search result, in its base units."""
    per_base = {"g": food.grams_per_base_unit, "ml": food.ml_per_base_unit}.get(unit)
    if per_base is None or per_base <= 0:
        raise FoodLogError(
            f"food {food.unique_id.hex()} ({food.name!r}) has no {unit!r} serving in the search result; "
            "an SDK write is in grams or millilitres only"
        )
    return amount / per_base


def _serving_rows(entry: FoodLogEntry, food: AppFood) -> tuple[FoodServingRow, ...]:
    uid, created = entry.food.unique_id, entry.context.created or entry.context.last_updated
    updated, measure = entry.context.last_updated, entry.serving.measure[0]
    rows = [
        FoodServingRow(
            uid, measure, entry.serving.quantity, entry.serving.base_units, created, updated
        )
    ]
    default = food.default_serving
    if default is not None and default.measure_id != measure and default.base_units > 0:
        per_base = default.quantity / default.base_units
        rows.append(FoodServingRow(uid, default.measure_id, per_base, 1.0, created, updated))
    return tuple(rows)


def new_food_rows(
    entries: Sequence[FoodLogEntry], food: AppFood, *, hours_from_gmt: float
) -> NewFoodRows:
    """The rows the app sends with the first entries (``entries``) of ``food``, new to the account."""
    mine = [e for e in entries if e.food.unique_id == food.unique_id]
    if not mine:
        raise ValueError(
            f"no entry logs the new food {food.unique_id.hex()}; its rows would be orphans"
        )
    first = mine[0]
    active = ActiveFoodRow(
        food=first.food,
        serving=first.serving,
        last_used=last_used_hour(first.context.last_updated, hours_from_gmt),
        total_usages=len(mine),
        last_updated=first.context.last_updated,
    )
    # Every measure the batch logs gets its row, then the food's default one;
    # a logged measure wins over the same measure derived as the default.
    servings: dict[int, FoodServingRow] = {}
    for entry in mine:
        logged = _serving_rows(entry, food)[0]
        servings.setdefault(logged.measure_id, logged)
    for default in _serving_rows(first, food)[1:]:
        servings.setdefault(default.measure_id, default)
    return NewFoodRows(active, tuple(servings.values()))


def feed_food_rows(
    transactions: Sequence[bytes],
) -> tuple[dict[bytes, ActiveFoodRow], set[tuple[bytes, int]]]:
    """The latest ``ActiveFoods`` row per food, and the (food, measure) serving rows, in feed transactions."""
    foods: dict[bytes, ActiveFoodRow] = {}
    servings: set[tuple[bytes, int]] = set()
    for transaction in transactions:
        for number, wire, value in _fields(transaction):
            if wire != 2 or not isinstance(value, bytes):
                continue
            if number == TRANSACTION_ACTIVE_FOODS:
                row = ActiveFoodRow.decode(value)
                seen = foods.get(row.food.unique_id)
                if seen is None or row.last_updated >= seen.last_updated:
                    foods[row.food.unique_id] = row
            elif number == TRANSACTION_FOOD_SERVINGS:
                serving = FoodServingRow.decode(value)
                if not serving.deleted:
                    servings.add((serving.food_id, serving.measure_id))
    return foods, servings


def stored_second(epoch_ms: int) -> int:
    """``epoch_ms`` as the server keeps a ``lastUpdated``: cut to the whole second.

    Since Lose It's build of 2026-12-24 the change feed carries every row's
    ``lastUpdated`` without its milliseconds (sent ``...828276``, stored
    ``...828000``), while ``created`` keeps them.
    """
    return epoch_ms - epoch_ms % 1000


def missing_food_rows(http: HttpClient, sent: Sequence[NewFoodRows], since_ms: int) -> list[str]:
    """The foods of ``sent`` whose rows the change feed (read-only) does not carry as sent."""
    foods, servings = feed_food_rows(fetch_changes(http, since_ms).transactions)
    missing: list[str] = []
    for rows in sent:
        uid = rows.active_food.food.unique_id
        stored = foods.get(uid)
        sent_at = stored_second(rows.active_food.last_updated)
        ok = stored is not None and stored_second(stored.last_updated) >= sent_at
        if not ok or any((uid, s.measure_id) not in servings for s in rows.servings):
            missing.append(uid.hex())
    return missing
