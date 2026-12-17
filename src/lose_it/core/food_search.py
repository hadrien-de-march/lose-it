"""Food search through the app's gateway: ``GET gateway.loseit.com/foods/search?q=<text>``.

Lose It ended web tracking on 2026-12-17, and with it the GWT ``searchFoods``
and ``getUnsavedFoodLogEntry`` RPCs. The Android app searches here instead.
The response is protobuf: a list of foods, each with its identifier, its
nutrients and every serving it can be logged in, with gram and millilitre
weights. One call therefore carries what the web needed two RPCs for.

Wire model (field numbers as observed on 2026-12-17, app 18.4.600)::

    SearchResponse { food=1 (repeated) }
    Food           { identifier=1, nutrients=2, lastUpdated=3 (epoch ms), serving=8 (repeated) }
    Identifier     { name=2, usdaNum=3 (-1 = none), productType=4, brand=5, category=6,
                     image=7, uniqueId=8 (16 bytes), locale=9 }
    Nutrients      { baseUnits=1 (double), calories=2, fat=3, saturatedFat=4, cholesterol=5,
                     sodium=6, carbohydrate=7, fiber=8, sugar=9, protein=10 (doubles),
                     named=13 (repeated {name=1, value=2}) }
    Serving        { description=1, baseUnits=2 (double), quantity=3 (double),
                     measure=4 {id=1, name=2, plural=3}, isDefault=5 }

Nutrient values are for ``Nutrients.baseUnits`` base units of the food; a
serving of ``quantity`` measures is ``baseUnits`` base units. The ``named``
list repeats the fixed fields under the app's own names and adds the rest
(``trans_fat``, ``potassium``...), plus ``weight`` and ``volume``: grams and
millilitres per base unit, the same figures the ``Gram`` and ``Milliliter``
servings carry.

Identifiers: ``uniqueId`` is byte for byte the account database's
``ActiveFoods.UniqueId`` / ``FoodLogEntries.FoodUniqueId``. The web API's food
key (``food_id`` everywhere else in this SDK) is the same 16 bytes **reversed**,
as for entries (see :func:`lose_it.core.gateway.gateway_entity_id`).

There is no single-food lookup: every ``/foods/<id>`` shape answers 404, so
:func:`describe_food` searches by name and keeps the food with that id. The
server returns at most 200 foods and ignores paging parameters; ``locale`` is
honoured. Measure ids are the gateway's own enum: they agree with the web's
``FoodMeasurement`` for grams (8) and millilitres (11) only.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .._logging import logger
from .gateway import GatewayError, _fields

if TYPE_CHECKING:
    from ._http import HttpClient

FOODS_SEARCH_URL = "https://gateway.loseit.com/foods/search"

#: Gateway measure ids a gram or millilitre serving carries.
MEASURE_GRAM = 8
MEASURE_MILLILITER = 11

#: The fixed ``Nutrients`` fields, under the labels the web describe used.
FIXED_NUTRIENTS = {
    2: "calories",
    3: "total_fat_g",
    4: "saturated_fat_g",
    5: "cholesterol_mg",
    6: "sodium_mg",
    7: "carb_g",
    8: "fiber_g",
    9: "sugar_g",
    10: "protein_g",
}
#: Named nutrients the fixed fields already carry, or that are sizes, not nutrients.
_NAMED_SKIPPED = {
    "energy", "fat", "saturated_fat", "cholesterol", "sodium", "carbohydrate", "fiber", "sugar", "protein",
    "weight", "volume",
}  # fmt: skip

Fields = dict[int, list[int | bytes]]


# ── wire helpers ────────────────────────────────────────────────────────────


def _message(buf: bytes, what: str) -> Fields:
    """One message level, every field number to its values, fixed widths checked."""
    try:
        parsed = _fields(buf)
    except (ValueError, IndexError) as exc:
        raise GatewayError(f"{what}: not protobuf ({exc})") from exc
    out: Fields = {}
    for number, wire, value in parsed:
        if wire in (1, 5) and len(value) != (8 if wire == 1 else 4):  # type: ignore[arg-type]
            raise GatewayError(f"{what}: field {number} is a truncated fixed-width value")
        out.setdefault(number, []).append(value)
    return out


def _bytes(msg: Fields, number: int, what: str) -> bytes:
    value = msg.get(number, [b""])[0]
    if not isinstance(value, bytes):
        raise GatewayError(f"{what}: field {number} is a varint, expected bytes")
    return value


def _text(msg: Fields, number: int, what: str) -> str:
    return _bytes(msg, number, what).decode("utf-8", "replace")


def _double(msg: Fields, number: int, what: str) -> float | None:
    value = msg.get(number, [None])[0]
    if value is None:
        return None
    if not isinstance(value, bytes) or len(value) != 8:
        raise GatewayError(f"{what}: field {number} is not a double")
    return float(struct.unpack("<d", value)[0])


def _int64(msg: Fields, number: int, default: int = 0) -> int:
    value = msg.get(number, [default])[0]
    if isinstance(value, bytes):
        raise GatewayError(f"field {number} is length-delimited, expected a varint")
    return value - (1 << 64) if value >= 1 << 63 else value


# ── models ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AppServing:
    """One way to log a food: ``quantity`` ``measure`` = ``base_units`` base units."""

    description: str
    base_units: float
    quantity: float
    measure_id: int
    measure: str
    measure_plural: str
    is_default: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "description": self.description,
            "quantity": self.quantity,
            "measure": self.measure,
            "measure_plural": self.measure_plural,
            "measure_id": self.measure_id,
            "base_units": self.base_units,
            "is_default": self.is_default,
        }


@dataclass(frozen=True)
class AppFood:
    """A food as the app's search returns it."""

    unique_id: bytes
    name: str
    brand: str
    category: str
    image: str
    locale: str
    usda_num: int | None
    product_type: int
    last_updated_ms: int
    base_units: float
    nutrients: dict[str, float] = field(default_factory=dict)
    servings: tuple[AppServing, ...] = ()

    @property
    def food_id(self) -> str:
        """The web-form key (``uniqueId`` reversed), as ``search``/``log`` have always shown it."""
        return bytes(reversed(self.unique_id)).hex()

    @property
    def grams_per_base_unit(self) -> float | None:
        return self._per_base_unit(MEASURE_GRAM)

    @property
    def ml_per_base_unit(self) -> float | None:
        return self._per_base_unit(MEASURE_MILLILITER)

    @property
    def default_serving(self) -> AppServing | None:
        return next(
            (s for s in self.servings if s.is_default), self.servings[0] if self.servings else None
        )

    def _per_base_unit(self, measure_id: int) -> float | None:
        for serving in self.servings:
            if serving.measure_id == measure_id and serving.base_units > 0:
                return serving.quantity / serving.base_units
        return None

    def has_id(self, key: bytes) -> bool:
        """Whether key names this food, in web form or database form."""
        return key in (self.unique_id, bytes(reversed(self.unique_id)))

    def nutrients_for(self, base_units: float) -> dict[str, float]:
        """Every nutrient for ``base_units`` base units of the food."""
        scale = base_units / self.base_units if self.base_units else 0.0
        return {name: value * scale for name, value in self.nutrients.items()}

    def nutrients_per_100(self, measure_id: int) -> dict[str, float] | None:
        """Nutrients per 100 g (``MEASURE_GRAM``) or 100 mL; None when the food has no such serving."""
        per_base = self._per_base_unit(measure_id)
        return self.nutrients_for(100.0 / per_base) if per_base else None

    def to_dict(self, *, verbose: bool = False) -> dict[str, Any]:
        return food_to_dict(self, verbose=verbose)


def _serving_dict(food: AppFood, serving: AppServing | None) -> dict[str, Any] | None:
    if serving is None:
        return None
    grams, ml = food.grams_per_base_unit, food.ml_per_base_unit
    return serving.to_dict() | {
        "grams": grams * serving.base_units if grams else None,
        "ml": ml * serving.base_units if ml else None,
    }


def food_to_dict(food: AppFood, *, verbose: bool = False) -> dict[str, Any]:
    """JSON shape of ``loseit search``/``describe-food``; the first four keys are the old search row's."""
    default = food.default_serving
    out: dict[str, Any] = {
        "name": food.name,
        "brand": food.brand,
        "category": food.category,
        "food_id": food.food_id,
        "unique_id": food.unique_id.hex(),
        "product_type": food.product_type,
        "usda_num": food.usda_num,
        "loggable_in_grams": food.grams_per_base_unit is not None,
        "loggable_in_ml": food.ml_per_base_unit is not None,
        "grams_per_base_unit": food.grams_per_base_unit,
        "ml_per_base_unit": food.ml_per_base_unit,
        "default_serving": _serving_dict(food, default),
        "nutrients_per_serving": food.nutrients_for(default.base_units) if default else {},
        "nutrients_per_100g": food.nutrients_per_100(MEASURE_GRAM),
        "nutrients_per_100ml": food.nutrients_per_100(MEASURE_MILLILITER),
        "servings": [_serving_dict(food, s) for s in food.servings],
    }
    if verbose:
        out["pk_bytes"] = [b - 256 if b >= 128 else b for b in bytes.fromhex(food.food_id)]
        out["base_units"] = food.base_units
        out["nutrients_per_base"] = dict(food.nutrients)
        out["last_updated_ms"] = food.last_updated_ms
    return out


# ── decoding ────────────────────────────────────────────────────────────────


def _decode_nutrients(buf: bytes, what: str) -> tuple[float, dict[str, float]]:
    msg = _message(buf, f"{what} nutrients")
    base = _double(msg, 1, what)
    if base is None or base <= 0:
        raise GatewayError(f"{what}: nutrients carry no positive baseUnits")
    out: dict[str, float] = {}
    for number, label in FIXED_NUTRIENTS.items():
        value = _double(msg, number, what)
        if value is not None:
            out[label] = value
    for raw in msg.get(13, []):
        pair = _message(raw, f"{what} named nutrient")  # type: ignore[arg-type]
        name, value = _text(pair, 1, what), _double(pair, 2, what)
        if name and name not in _NAMED_SKIPPED and value is not None:
            out[name] = value
    return base, out


def _decode_serving(buf: bytes, what: str) -> AppServing:
    msg = _message(buf, f"{what} serving")
    measure = _message(_bytes(msg, 4, what), f"{what} measure")
    base, quantity = _double(msg, 2, what), _double(msg, 3, what)
    if base is None or quantity is None:
        raise GatewayError(f"{what}: a serving has no baseUnits or quantity")
    return AppServing(
        description=" ".join(_text(msg, 1, what).split()),
        base_units=base,
        quantity=quantity,
        measure_id=_int64(measure, 1),
        measure=_text(measure, 2, what),
        measure_plural=_text(measure, 3, what),
        is_default=bool(_int64(msg, 5)),
    )


def decode_food(buf: bytes) -> AppFood:
    """One ``Food`` message of a search response."""
    msg = _message(buf, "food")
    ident = _message(_bytes(msg, 1, "food"), "food identifier")
    unique_id = _bytes(ident, 8, "food identifier")
    if len(unique_id) != 16:
        raise GatewayError(f"food identifier: uniqueId is {len(unique_id)} bytes, expected 16")
    what = f"food {unique_id.hex()}"
    base, nutrients = _decode_nutrients(_bytes(msg, 2, what), what)
    usda = _int64(ident, 3, -1)
    return AppFood(
        unique_id=unique_id,
        name=_text(ident, 2, what),
        brand=_text(ident, 5, what),
        category=_text(ident, 6, what),
        image=_text(ident, 7, what),
        locale=_text(ident, 9, what),
        usda_num=usda if usda >= 0 else None,
        product_type=_int64(ident, 4),
        last_updated_ms=_int64(msg, 3),
        base_units=base,
        nutrients=nutrients,
        servings=tuple(_decode_serving(raw, what) for raw in msg.get(8, [])),  # type: ignore[arg-type]
    )


def decode_search_response(buf: bytes) -> list[AppFood]:
    """Every food of a ``/foods/search`` response, in the server's order."""
    msg = _message(buf, "search response")
    unknown = sorted(set(msg) - {1})
    if unknown:
        raise GatewayError(f"search response: unexpected top-level fields {unknown}")
    return [decode_food(raw) for raw in msg.get(1, [])]  # type: ignore[arg-type]


def parse_food_id(food_id: str) -> bytes:
    """The 16 bytes of a 32-char hex food id; ValueError names the bad id."""
    try:
        key = bytes.fromhex(food_id.strip())
    except ValueError:
        key = b""
    if len(key) != 16:
        raise ValueError(f"food id must be 32 hex chars; got {food_id!r}")
    return key


# ── calls ───────────────────────────────────────────────────────────────────


def search_foods(http: HttpClient, query: str, *, locale: str | None = None) -> list[AppFood]:
    """Search the food database through the app's gateway. Read-only; at most 200 foods."""
    if not query.strip():
        raise ValueError("search query is empty")
    params = {"q": query} | ({"locale": locale} if locale else {})
    foods = decode_search_response(http.get_gateway(FOODS_SEARCH_URL, params))
    logger.info("food_search.search_foods: query={q!r} foods={n}", q=query, n=len(foods))
    return foods


def describe_food(
    http: HttpClient, food_id: str, *, query: str, locale: str | None = None
) -> AppFood:
    """The food whose web-form ``food_id`` (or database ``uniqueId``) is given, found by searching ``query``.

    The gateway has no lookup by id, so ``query`` (the food's name is best)
    must bring the food back among the search's 200 results.
    """
    wanted = parse_food_id(food_id)
    for food in search_foods(http, query, locale=locale):
        if food.has_id(wanted):
            return food
    raise LookupError(f"food {food_id} is not among the results of searching {query!r}")
