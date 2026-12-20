"""A diary food entry as the app's sync gateway carries it (transaction field 7).

Decoded on 2026-12-17 by matching every field-7 message of a 4-day change feed
(148 entries) against the same entries in the account database
(``FoodLogEntries`` joined to ``ActiveFoods``/``CustomFoods``): every leaf below
equals its column on every entry. Re-encoding an entry from the database rows
alone reproduces the feed bytes exactly (the check in ``docs/gateway-food-log.md``).

Wire model (proto2, field numbers; the names are the database columns they equal)::

    LoseItGatewayTransaction.foodLogEntries = 7        (repeated FoodLogEntry)
    FoodLogEntry   { context=2, foodIdentifier=3, foodServing=4 }
    context        { id=1 (FoodLogEntries.Id, -1 for a new entry), date=2 (day number),
                     mealType=3, entryOrder=4, uniqueId=5 (16 bytes, database order),
                     deleted=6, 7=0, lastUpdated=8 (epoch ms), 9=0, created=12 (epoch ms) }
    foodIdentifier { foodId=1 (-1), name=2, usdaNum=3 (-1), productType=4 (0),
                     productName=5 (brand), image=6, image=7 (same text twice), uniqueId=8 }
    foodServing    { servingSize=1, nutrients=2 }
    servingSize    { display=1 ("45  Grams"), baseUnits=2 (double), quantity=3 (double),
                     measure=4 { id=1, name=2, namePlural=3 }, 5=0 }
    nutrients      { baseUnits=1, calories=2, fat=3, saturatedFat=4, cholesterol=5,
                     sodium=6, carbohydrates=7, fiber=8, sugars=9, protein=10 (doubles,
                     -1 = unknown), values=13 (map<string,double>, known values only) }

The nutrient values are the entry's totals (the food's per-base-unit values times
``baseUnits``), as ``FoodLogEntries`` stores them. Transaction field 8 is an
exercise log entry, not a companion of field 7.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field, replace

from .gateway import GatewayError, _bytes_field, _fields, _int_field, _key

#: ``LoseItGatewayTransaction`` field that carries food log entries.
TRANSACTION_FOOD_LOG_ENTRIES = 7

#: Measures an SDK write may use (``FoodLogEntries.MeasureId``/``MeasureName``).
MEASURE_GRAM = (8, "Gram", "Grams")
MEASURE_MILLILITER = (11, "Milliliter", "Milliliters")
#: The plain-serving measure, written only by :mod:`lose_it.core.food_log_servings`.
MEASURE_SERVING = (31, "Serving", "Servings")

#: The ten fixed nutrient fields, in wire order 2..10 (field 1 is ``baseUnits``).
FIXED_NUTRIENTS = (
    "calories",
    "fat",
    "saturated_fat",
    "cholesterol",
    "sodium",
    "carbohydrates",
    "fiber",
    "sugars",
    "protein",
)

#: Nutrient map keys in the order the server writes them, with the column each
#: one equals. ``weight`` has no column and is only ever echoed back.
NUTRIENT_MAP_ORDER = (
    ("energy", "calories"),
    ("weight", "weight"),
    ("fat", "fat"),
    ("saturated_fat", "saturated_fat"),
    ("monounsaturated_fat", "monounsaturated_fat"),
    ("polyunsaturated_fat", "polyunsaturated_fat"),
    ("trans_fat", "trans_fat"),
    ("cholesterol", "cholesterol"),
    ("sodium", "sodium"),
    ("carbohydrate", "carbohydrates"),
    ("fiber", "fiber"),
    ("sugar", "sugars"),
    ("protein", "protein"),
    ("vitamin_a", "vitamin_a"),
    ("vitamin_b6", "vitamin_b6"),
    ("vitamin_b12", "vitamin_b12"),
    ("vitamin_c", "vitamin_c"),
    ("calcium", "calcium"),
    ("iron", "iron"),
    ("magnesium", "magnesium"),
    ("phosphorus", "phosphorus"),
    ("potassium", "potassium"),
    ("zinc", "zinc"),
    ("thiamin", "thiamin"),
    ("riboflavin", "riboflavin"),
    ("niacin", "niacin"),
    ("folate", "folate"),
)
_WIRE_TO_NAME = dict(NUTRIENT_MAP_ORDER)
_NAME_TO_WIRE = {name: wire for wire, name in NUTRIENT_MAP_ORDER}

Fields = list[tuple[int, int, int | bytes]]


class FoodLogError(GatewayError):
    """A food log entry or food that cannot be read, built or written."""


def _double_field(number: int, value: float) -> bytes:
    return _key(number, 1) + struct.pack("<d", value)


def _text_field(number: int, value: str) -> bytes:
    return _bytes_field(number, value.encode("utf-8"))


def _signed(value: int) -> int:
    return value - (1 << 64) if value >= 1 << 63 else value


def _first(fields: Fields, number: int) -> int | bytes | None:
    return next((value for n, _, value in fields if n == number), None)


def _int(fields: Fields, number: int, default: int = 0) -> int:
    value = _first(fields, number)
    return _signed(value) if isinstance(value, int) else default


def _blob(fields: Fields, number: int) -> bytes:
    value = _first(fields, number)
    return value if isinstance(value, bytes) else b""


def _text(fields: Fields, number: int) -> str:
    return _blob(fields, number).decode("utf-8")


def _double(fields: Fields, number: int) -> float:
    raw = _blob(fields, number)
    if len(raw) != 8:
        raise ValueError(f"field {number} is not a double")
    return float(struct.unpack("<d", raw)[0])


@dataclass(frozen=True)
class EntryContext:
    """Where and when the entry sits in the diary (``FoodLogEntry.context``)."""

    unique_id: bytes
    day_number: int
    meal: int
    entry_order: int
    last_updated: int
    created: int | None
    deleted: bool = False
    local_id: int = -1

    def encode(self) -> bytes:
        out = _int_field(1, self.local_id) + _int_field(2, self.day_number)
        out += _int_field(3, self.meal) + _int_field(4, self.entry_order)
        out += _bytes_field(5, self.unique_id) + _int_field(6, 1 if self.deleted else 0)
        out += _int_field(7, 0) + _int_field(8, self.last_updated) + _int_field(9, 0)
        return out + (_int_field(12, self.created) if self.created is not None else b"")

    @classmethod
    def decode(cls, buf: bytes) -> EntryContext:
        fields = _fields(buf)
        return cls(
            unique_id=_blob(fields, 5),
            day_number=_int(fields, 2),
            meal=_int(fields, 3),
            entry_order=_int(fields, 4),
            last_updated=_int(fields, 8),
            created=_int(fields, 12) if _first(fields, 12) is not None else None,
            deleted=bool(_int(fields, 6)),
            local_id=_int(fields, 1, -1),
        )


@dataclass(frozen=True)
class FoodIdentifier:
    """The food the entry logs (``FoodLogEntry.foodIdentifier``)."""

    unique_id: bytes
    name: str
    brand: str = ""
    image: str = ""
    product_type: int = 0

    def encode(self) -> bytes:
        out = _int_field(1, -1) + _text_field(2, self.name) + _int_field(3, -1)
        out += _int_field(4, self.product_type) + _text_field(5, self.brand)
        out += _text_field(6, self.image) + _text_field(7, self.image)
        return out + _bytes_field(8, self.unique_id)

    @classmethod
    def decode(cls, buf: bytes) -> FoodIdentifier:
        fields = _fields(buf)
        return cls(
            unique_id=_blob(fields, 8),
            name=_text(fields, 2),
            brand=_text(fields, 5),
            image=_text(fields, 6),
            product_type=_int(fields, 4),
        )


@dataclass(frozen=True)
class Serving:
    """How much was eaten and what it carries (``FoodLogEntry.foodServing``).

    ``nutrients`` holds the entry's totals keyed by :data:`FIXED_NUTRIENTS` and
    the other names of :data:`NUTRIENT_MAP_ORDER`; a missing or negative value
    is unknown (``-1`` in a fixed field, absent from the map).
    """

    quantity: float
    base_units: float
    measure: tuple[int, str, str]
    nutrients: dict[str, float] = field(default_factory=dict)
    display: str = ""

    def encode(self, *, size_flag: int = 0) -> bytes:
        """``size_flag`` is servingSize field 5: 0 in an entry, 1 in an ``ActiveFoods`` row."""
        measure_id, name, plural = self.measure
        measure = _int_field(1, measure_id) + _text_field(2, name) + _text_field(3, plural)
        size = _text_field(1, self.display or display_quantity(self.quantity, self.measure))
        size += _double_field(2, self.base_units) + _double_field(3, self.quantity)
        size += _bytes_field(4, measure) + _int_field(5, size_flag)
        return _bytes_field(1, size) + _bytes_field(2, self._encode_nutrients())

    def _encode_nutrients(self) -> bytes:
        out = _double_field(1, self.base_units)
        for number, name in enumerate(FIXED_NUTRIENTS, start=2):
            value = self.nutrients.get(name)
            out += _double_field(number, value if value is not None and value >= 0 else -1.0)
        for wire, name in NUTRIENT_MAP_ORDER:
            value = self.nutrients.get(name)
            if value is not None and value >= 0:
                out += _bytes_field(13, _text_field(1, wire) + _double_field(2, value))
        return out

    @classmethod
    def decode(cls, buf: bytes) -> Serving:
        top = _fields(buf)
        size, values = _fields(_blob(top, 1)), _fields(_blob(top, 2))
        measure = _fields(_blob(size, 4))
        nutrients: dict[str, float] = {}
        for number, wire, raw in values:
            if number == 13 and wire == 2 and isinstance(raw, bytes):
                pair = _fields(raw)
                key = _text(pair, 1)
                nutrients[_WIRE_TO_NAME.get(key, key)] = _double(pair, 2)
        return cls(
            quantity=_double(size, 3),
            base_units=_double(size, 2),
            measure=(_int(measure, 1), _text(measure, 2), _text(measure, 3)),
            nutrients=nutrients,
            display=_text(size, 1),
        )


@dataclass(frozen=True)
class FoodLogEntry:
    """One ``FoodLogEntry`` message, as the app and the change feed carry it."""

    context: EntryContext
    food: FoodIdentifier
    serving: Serving

    def encode(self) -> bytes:
        return (
            _bytes_field(2, self.context.encode())
            + _bytes_field(3, self.food.encode())
            + _bytes_field(4, self.serving.encode())
        )

    @classmethod
    def decode(cls, buf: bytes) -> FoodLogEntry:
        fields = _fields(buf)
        return cls(
            context=EntryContext.decode(_blob(fields, 2)),
            food=FoodIdentifier.decode(_blob(fields, 3)),
            serving=Serving.decode(_blob(fields, 4)),
        )

    def deleted_at(self, now_ms: int) -> FoodLogEntry:
        """The same entry marked deleted, as the app sends a removal."""
        return replace(self, context=replace(self.context, deleted=True, last_updated=now_ms))


def food_log_entries(transaction: bytes) -> list[FoodLogEntry]:
    """Every food log entry a gateway transaction carries."""
    return [
        FoodLogEntry.decode(value)
        for number, wire, value in _fields(transaction)
        if number == TRANSACTION_FOOD_LOG_ENTRIES and wire == 2 and isinstance(value, bytes)
    ]


def display_quantity(quantity: float, measure: tuple[int, str, str]) -> str:
    """The serving label the app shows ("45  Grams", "12 1/2 Grams", "1/3 Gram").

    The app writes whole amounts with two spaces and fractions with one, rounded
    to a kitchen fraction; the server keeps the label as sent and the numbers
    decide everything else.
    """
    _, name, plural = measure
    whole = int(quantity)
    if quantity == whole:
        return f"{whole}  {name if whole == 1 else plural}"
    numerator, denominator = _nearest_fraction(quantity - whole)
    if whole == 0:
        return f"{numerator}/{denominator} {name}"
    return f"{whole} {numerator}/{denominator} {plural}"


#: The kitchen fractions the app's label rounds to (every label seen used one).
_LABEL_FRACTIONS = ((1, 8), (1, 4), (1, 3), (1, 2), (2, 3), (3, 4))


def _nearest_fraction(part: float) -> tuple[int, int]:
    return min(_LABEL_FRACTIONS, key=lambda pair: abs(part - pair[0] / pair[1]))
