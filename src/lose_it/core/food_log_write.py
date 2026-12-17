"""Writing and deleting diary food entries through the app's sync gateway.

Lose It ended web tracking on 2026-12-17, so the web RPC writer is gone. The
Android app writes an entry as a ``FoodLogEntry`` message in transaction field 7
(:mod:`lose_it.core.food_log`) and deletes one by sending the same message with
``context.deleted = 1``. This module does the same, in grams or millilitres only.

Every call checks two things before it returns, and raises
:class:`FoodLogWriteError` naming the entry otherwise:

1. the server echoed the transaction id (its own acknowledgement), and
2. a fresh change-feed read carries the entry as sent (or as deleted).

A write is never retried here: an unacknowledged or unconfirmed write may still
have landed, so the caller reads the day before deciding anything.
"""

from __future__ import annotations

import sqlite3
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from .._logging import logger
from ._dates import day_number_for
from ._http import HttpClient
from .account_db import connect
from .food_log import (
    FIXED_NUTRIENTS,
    MEASURE_GRAM,
    MEASURE_MILLILITER,
    NUTRIENT_MAP_ORDER,
    EntryContext,
    FoodIdentifier,
    FoodLogEntry,
    Serving,
    food_log_entries,
)
from .gateway import (
    EntityValue,
    GatewayError,
    GatewayResponse,
    _user_id,
    current_sync_token,
    encode_bundle,
    encode_transaction,
    fetch_changes,
    next_transaction_id,
)
from .sections import ENTITY_TYPE_FOOD_LOG_ENTRY, FOOD_LOG_TYPE_EXTRA, section_value

UNITS = {"g": MEASURE_GRAM, "ml": MEASURE_MILLILITER}
MEALS = {0: "breakfast", 1: "lunch", 2: "dinner", 3: "snacks"}
KNOWN_NUTRIENTS = frozenset(FIXED_NUTRIENTS) | {name for _, name in NUTRIENT_MAP_ORDER}

#: Change-feed reads after a write, and the pause between them (read-only).
READBACK_ATTEMPTS = 3
READBACK_PAUSE_S = 2.0
_FEED_MARGIN_MS = 60_000
_DAY_MS = 24 * 3600_000


class FoodLogWriteError(GatewayError):
    """A food entry write or delete the server did not confirm. Never retried."""


@dataclass(frozen=True)
class FoodEntryWrite:
    """A confirmed write: the entry as the change feed carries it afterwards."""

    entry_id: str
    transaction_id: int
    entry: FoodLogEntry


def _now_ms() -> int:
    return int(time.time() * 1000)


def _check_nutrients(nutrients: Mapping[str, float]) -> None:
    unknown = sorted(set(nutrients) - KNOWN_NUTRIENTS)
    if unknown:
        raise ValueError(f"unknown nutrient names {unknown}; known: {sorted(KNOWN_NUTRIENTS)}")
    if nutrients.get("calories") is None or nutrients["calories"] < 0:
        raise ValueError("nutrients must carry a non-negative 'calories' total")


def new_food_entry(
    *,
    food: FoodIdentifier,
    day: date,
    meal: int,
    amount: float,
    unit: str,
    base_units: float,
    nutrients: Mapping[str, float],
    entry_order: int,
) -> FoodLogEntry:
    """A new entry, shaped like the app's: ``nutrients`` are the ENTRY's totals.

    ``unit`` is ``"g"`` or ``"ml"``; ``base_units`` is ``amount`` in the food's
    base serving (100 g of a food described per 100 g is 1.0).
    """
    if unit not in UNITS:
        raise ValueError(f"unit must be 'g' or 'ml' (grams or millilitres only), got {unit!r}")
    if meal not in MEALS:
        raise ValueError(f"meal must be one of {MEALS}, got {meal}")
    if amount <= 0 or base_units <= 0:
        raise ValueError(f"amount and base_units must be positive, got {amount} and {base_units}")
    if len(food.unique_id) != 16:
        raise ValueError(f"food unique id must be 16 bytes, got {len(food.unique_id)}")
    _check_nutrients(nutrients)
    now = _now_ms()
    context = EntryContext(
        unique_id=uuid.uuid4().bytes,
        day_number=day_number_for(day),
        meal=meal,
        entry_order=entry_order,
        last_updated=now,
        created=now,
    )
    serving = Serving(amount, base_units, UNITS[unit], dict(nutrients))
    return FoodLogEntry(context, food, serving)


def scaled_serving(previous: Serving, amount: float) -> Serving:
    """``previous`` (an earlier entry of the same food, same measure) scaled to ``amount``."""
    if previous.measure not in UNITS.values():
        raise ValueError(
            f"previous serving is in {previous.measure[1]!r}, not grams or millilitres"
        )
    if previous.quantity <= 0:
        raise ValueError("previous serving has no quantity to scale from")
    ratio = amount / previous.quantity
    nutrients = {k: v * ratio if v >= 0 else v for k, v in previous.nutrients.items()}
    nutrients.pop("weight", None)
    return Serving(amount, previous.base_units * ratio, previous.measure, nutrients)


# ── sending ─────────────────────────────────────────────────────────────────


def _send(
    http: HttpClient, entries: list[FoodLogEntry], rows: list[EntityValue]
) -> tuple[int, int]:
    """Send one transaction; return its id and when it left. Raises if not acknowledged."""
    token = current_sync_token(http)
    transaction_id = next_transaction_id()
    transaction = encode_transaction(
        transaction_id, rows, food_log_entries=tuple(entry.encode() for entry in entries)
    )
    body = encode_bundle([transaction], sync_token=token, database_user_id=_user_id(http))
    started = _now_ms()
    response = GatewayResponse.decode(http.post_gateway(body))
    ids = ", ".join(entry.context.unique_id.hex() for entry in entries)
    logger.info("food_log_write: tx={tx} entries={n}", tx=transaction_id, n=len(entries))
    if transaction_id not in response.acked_transaction_ids:
        raise FoodLogWriteError(
            f"transaction {transaction_id} for entries {ids} was not acknowledged; it may still "
            "have landed: read the day before writing again (never resend blindly)"
        )
    return transaction_id, started


def _feed_entries(http: HttpClient, since_ms: int) -> dict[bytes, FoodLogEntry]:
    """The latest copy of every food entry in the change feed since ``since_ms``."""
    latest: dict[bytes, FoodLogEntry] = {}
    for transaction in fetch_changes(http, since_ms).transactions:
        for entry in food_log_entries(transaction):
            seen = latest.get(entry.context.unique_id)
            if seen is None or entry.context.last_updated >= seen.context.last_updated:
                latest[entry.context.unique_id] = entry
    return latest


def _matches(sent: FoodLogEntry, stored: FoodLogEntry) -> bool:
    a, b = sent.serving, stored.serving
    return (
        stored.context.deleted == sent.context.deleted
        and stored.context.day_number == sent.context.day_number
        and stored.context.meal == sent.context.meal
        and stored.food.unique_id == sent.food.unique_id
        and a.measure[0] == b.measure[0]
        and abs(a.quantity - b.quantity) < 1e-6
        and abs(a.nutrients.get("calories", -1) - b.nutrients.get("calories", -1)) < 1e-6
    )


def _read_back(http: HttpClient, sent: list[FoodLogEntry], since_ms: int) -> list[FoodLogEntry]:
    """Poll the change feed (read-only) until every sent entry is stored as sent."""
    stored: dict[bytes, FoodLogEntry] = {}
    for attempt in range(READBACK_ATTEMPTS):
        if attempt:
            time.sleep(READBACK_PAUSE_S)
        feed = _feed_entries(http, since_ms - _FEED_MARGIN_MS)
        stored = {
            e.context.unique_id: feed[e.context.unique_id]
            for e in sent
            if e.context.unique_id in feed
        }
        if all(
            e.context.unique_id in stored and _matches(e, stored[e.context.unique_id]) for e in sent
        ):
            return [stored[e.context.unique_id] for e in sent]
    missing = [e.context.unique_id.hex() for e in sent if e.context.unique_id not in stored]
    differ = [
        e.context.unique_id.hex()
        for e in sent
        if e.context.unique_id in stored and not _matches(e, stored[e.context.unique_id])
    ]
    raise FoodLogWriteError(
        f"acknowledged, but the change feed does not carry the entries as sent: missing {missing}, "
        f"different {differ}; read the day before writing again (never resend blindly)"
    )


def _section_row(entry: FoodLogEntry, section: int | None) -> list[EntityValue]:
    if section is None:
        return []
    if entry.context.meal != 3:
        raise ValueError(f"a snack section needs meal 3 (snacks), got meal {entry.context.meal}")
    value = section_value(section)
    return [
        EntityValue(
            entry.context.unique_id,
            ENTITY_TYPE_FOOD_LOG_ENTRY,
            FOOD_LOG_TYPE_EXTRA,
            value,
            False,
            entry.context.last_updated,
        )
    ]


def add_food_entries(
    http: HttpClient, entries: list[FoodLogEntry], *, sections: Mapping[bytes, int] | None = None
) -> list[FoodEntryWrite]:
    """Write new entries in ONE transaction and read every one back from the feed.

    ``sections`` maps an entry's unique id to a snack section (1 morning,
    2 afternoon, 3 plain) for entries in meal 3; the row rides in the same
    transaction, as :mod:`lose_it.core.sections` describes it.
    """
    if not entries:
        raise ValueError("nothing to write")
    for entry in entries:
        if entry.context.deleted or entry.serving.measure not in UNITS.values():
            raise ValueError(f"entry {entry.context.unique_id.hex()} is deleted or not in g/ml")
    rows = [
        row for e in entries for row in _section_row(e, (sections or {}).get(e.context.unique_id))
    ]
    transaction_id, started = _send(http, entries, rows)
    stored = _read_back(http, entries, started)
    return [FoodEntryWrite(e.context.unique_id.hex(), transaction_id, e) for e in stored]


def add_food_entry(
    http: HttpClient,
    *,
    food: FoodIdentifier,
    day: date,
    meal: int,
    amount: float,
    unit: str,
    base_units: float,
    nutrients: Mapping[str, float],
    entry_order: int,
    section: int | None = None,
) -> FoodEntryWrite:
    """Write one entry (see :func:`new_food_entry`) and read it back."""
    entry = new_food_entry(
        food=food,
        day=day,
        meal=meal,
        amount=amount,
        unit=unit,
        base_units=base_units,
        nutrients=nutrients,
        entry_order=entry_order,
    )
    sections = {entry.context.unique_id: section} if section is not None else None
    return add_food_entries(http, [entry], sections=sections)[0]


def delete_food_entry(
    http: HttpClient, entry_id: str, *, db_bytes: bytes | None = None
) -> FoodEntryWrite:
    """Delete the entry ``entry_id`` (account-database ``UniqueId`` hex) and read it back.

    The entry is re-sent whole with ``deleted = 1``, as the app removes one. Its
    current copy comes from the last day of the change feed, else from the
    account database (``db_bytes``, or a fresh download: ~14 MB, slow).
    """
    unique_id = bytes.fromhex(entry_id)
    current = _feed_entries(http, _now_ms() - _DAY_MS).get(unique_id)
    if current is None:
        current = entry_from_account_db(db_bytes or http.fetch_user_database(), entry_id)
    if current.context.deleted:
        raise FoodLogWriteError(f"entry {entry_id} is already deleted; nothing sent")
    gone = current.deleted_at(_now_ms())
    transaction_id, started = _send(http, [gone], [])
    stored = _read_back(http, [gone], started)[0]
    return FoodEntryWrite(entry_id, transaction_id, stored)


# ── the account database as a source ───────────────────────────────────────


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
    names = [n for n in KNOWN_NUTRIENTS if n != "weight"]
    nutrients = {n: float(row[_column(n)]) for n in names if row[_column(n)] is not None}
    measure = (row["MeasureId"], row["MeasureName"], row["MeasureNamePlural"])
    return FoodLogEntry(
        context, food, Serving(row["Quantity"], row["BaseUnits"], measure, nutrients)
    )


def entry_from_account_db(db_bytes: bytes, entry_id: str) -> FoodLogEntry:
    """The entry ``entry_id`` rebuilt from the account database, as the gateway carries it."""
    connection = connect(db_bytes)
    try:
        row = connection.execute(_ENTRY_SQL, (bytes.fromhex(entry_id),)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise FoodLogWriteError(f"entry {entry_id} is not in the account database")
    return _entry_from_row(row)
