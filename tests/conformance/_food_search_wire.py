"""Invented ``/foods/search`` responses, built with the SDK's own protobuf encoder.

Nothing here was captured: names, ids and figures are made up, shaped like
the wire model documented in :mod:`lose_it.core.food_search`.
"""

from __future__ import annotations

import struct

from lose_it.core.gateway import _bytes_field, _int_field, _key

#: Database-form uniqueIds of the invented foods.
APPLE_ID = bytes(range(1, 17))
JUICE_ID = bytes(range(101, 117))
TART_ID = bytes(range(201, 217))


def double(number: int, value: float) -> bytes:
    return _key(number, 1) + struct.pack("<d", value)


def text(number: int, value: str) -> bytes:
    return _bytes_field(number, value.encode())


def serving(
    desc: str, base: float, qty: float, measure: tuple[int, str, str], default: bool
) -> bytes:
    unit = _int_field(1, measure[0]) + text(2, measure[1]) + text(3, measure[2])
    body = text(1, desc) + double(2, base) + double(3, qty) + _bytes_field(4, unit)
    return _bytes_field(8, body + _int_field(5, 1 if default else 0))


def nutrients(base: float, fixed: list[float], named: dict[str, float]) -> bytes:
    body = double(1, base) + b"".join(
        double(n, v) for n, v in zip(range(2, 11), fixed, strict=True)
    )
    for name, value in named.items():
        body += _bytes_field(13, text(1, name) + double(2, value))
    return _bytes_field(2, body)


def food(
    unique_id: bytes, name: str, brand: str, nutrient_block: bytes, servings: list[bytes]
) -> bytes:
    ident = (
        _int_field(1, -1)
        + text(2, name)
        + _int_field(3, -1)
        + _int_field(4, 1 if brand else 0)
        + text(5, brand)
        + text(6, "Fruit")
        + text(7, "Fruit")
        + _bytes_field(8, unique_id)
        + text(9, "en-US")
    )
    body = _bytes_field(1, ident) + nutrient_block + _int_field(3, 1_700_000_000_000)
    return _bytes_field(1, body + b"".join(servings))


GRAM = (8, "Gram", "Grams")
ML = (11, "Milliliter", "Milliliters")
EACH = (5, "Each", "Each")
PIECE = (4, "Piece", "Pieces")
CUP = (3, "Cup", "Cups")

#: 1 apple = 1 base = 200 g; 100 kcal.
APPLE = food(
    APPLE_ID,
    "Invented Apple",
    "",
    nutrients(
        1.0,
        [100.0, 0.4, 0.1, 0.0, 2.0, 26.0, 4.0, 20.0, 0.6],
        {"energy": 100.0, "weight": 200.0, "potassium": 210.0},
    ),
    [serving("1  Each", 1.0, 1.0, EACH, True), serving("200  Grams", 1.0, 200.0, GRAM, False)],
)
#: 1 cup = 1 base = 250 mL, no gram serving.
JUICE = food(
    JUICE_ID,
    "Invented Juice",
    "Acme",
    nutrients(1.0, [120.0, 0.0, 0.0, 0.0, 10.0, 29.0, 0.0, 25.0, 1.0], {"volume": 250.0}),
    [serving("1  Cup", 1.0, 1.0, CUP, True), serving("250  Milliliters", 1.0, 250.0, ML, False)],
)
#: nutrients for 2 base units; 1 base = 50 g; 1 piece = 1.5 base.
TART = food(
    TART_ID,
    "Invented Tart",
    "Bakery",
    nutrients(2.0, [300.0, 14.0, 8.0, 40.0, 200.0, 40.0, 2.0, 18.0, 4.0], {}),
    [serving("1  Piece", 1.5, 1.0, PIECE, True), serving("50  Grams", 1.0, 50.0, GRAM, False)],
)

RESPONSE = APPLE + JUICE + TART
