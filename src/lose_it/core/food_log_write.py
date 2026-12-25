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

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from ._dates import day_number_for
from ._gateway_write import FEED_MARGIN_MS, latest_in_feed, read_after_ack, read_back, send_once
from ._gateway_write import now_ms as _now_ms
from ._http import HttpClient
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
    food_log_entries,
)
from .food_log_db import entry_from_account_db
from .food_rows import (
    NewFoodRows,
    base_units_for,
    entry_nutrients,
    food_identifier,
    missing_food_rows,
    new_food_rows,
)
from .food_search import AppFood
from .gateway import EntityValue, fetch_changes
from .sections import ENTITY_TYPE_FOOD_LOG_ENTRY, FOOD_LOG_TYPE_EXTRA, section_value

UNITS = {"g": MEASURE_GRAM, "ml": MEASURE_MILLILITER}
MEALS = {0: "breakfast", 1: "lunch", 2: "dinner", 3: "snacks"}
KNOWN_NUTRIENTS = frozenset(FIXED_NUTRIENTS) | {name for _, name in NUTRIENT_MAP_ORDER}

#: Change-feed reads after a write, and the pause between them (read-only).
READBACK_ATTEMPTS = 3
READBACK_PAUSE_S = 2.0
_DAY_MS = 24 * 3600_000
#: Significant digits the server keeps of an entry's quantity and base units.
STORED_DIGITS = 6


class FoodLogWriteError(FoodLogError):
    """A food entry write or delete the server did not confirm. Never retried."""


@dataclass(frozen=True)
class FoodEntryWrite:
    """A confirmed write: the entry as the change feed carries it afterwards."""

    entry_id: str
    transaction_id: int
    entry: FoodLogEntry


def _check_nutrients(nutrients: Mapping[str, float]) -> None:
    unknown = sorted(set(nutrients) - KNOWN_NUTRIENTS)
    if unknown:
        raise ValueError(f"unknown nutrient names {unknown}; known: {sorted(KNOWN_NUTRIENTS)}")
    if nutrients.get("calories") is None or nutrients["calories"] < 0:
        raise ValueError("nutrients must carry a non-negative 'calories' total")


def stored_precision(value: float) -> float:
    """``value`` as the server stores a quantity or base units: 6 significant digits.

    Sent 179.349032 ml, the change feed and the account database both hold 179.349
    (and 0.0527518, 21.3636): an entry is sent at that precision so its read-back
    matches what was sent.
    """
    return float(f"{value:.{STORED_DIGITS}g}")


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
    serving = Serving(
        stored_precision(amount), stored_precision(base_units), UNITS[unit], dict(nutrients)
    )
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


def _key(entry: FoodLogEntry) -> bytes:
    return entry.context.unique_id


def _updated(entry: FoodLogEntry) -> int:
    return entry.context.last_updated


def _send(
    http: HttpClient,
    entries: list[FoodLogEntry],
    rows: list[EntityValue],
    new_foods: Sequence[NewFoodRows] = (),
) -> tuple[int, int]:
    """Send one transaction; return its id and when it left. Raises if not acknowledged."""
    return send_once(
        http,
        ids=", ".join(_key(entry).hex() for entry in entries),
        rows=rows,
        error=FoodLogWriteError,
        food_log_entries=tuple(entry.encode() for entry in entries),
        active_foods=tuple(food.active_food.encode() for food in new_foods),
        food_servings=tuple(row.encode() for food in new_foods for row in food.servings),
    )


def _new_food_rows(
    http: HttpClient, entries: list[FoodLogEntry], new_foods: Sequence[AppFood]
) -> list[NewFoodRows]:
    """The food rows of every new food, each logged by at least one of ``entries``."""
    ids = [food.unique_id for food in new_foods]
    if len(set(ids)) != len(ids):
        raise ValueError(f"a new food is given twice: {sorted(i.hex() for i in ids)}")
    hours = http.config.hours_from_gmt
    if new_foods and hours is None:
        raise ValueError("config hours_from_gmt is unset; a new food's LastUsed hour needs it")
    return [new_food_rows(entries, food, hours_from_gmt=float(hours or 0)) for food in new_foods]


def _check_new_foods(http: HttpClient, sent: list[NewFoodRows], since_ms: int, *, ids: str) -> None:
    """Every new food's ``ActiveFoods`` and serving rows must be in the change feed.

    ``ids`` names the entries the rows rode with, for a read that fails.
    """
    if not sent:
        return
    missing = read_after_ack(
        lambda: missing_food_rows(http, sent, since_ms - FEED_MARGIN_MS),
        ids=ids,
        error=FoodLogWriteError,
    )
    if missing:
        raise FoodLogWriteError(
            f"the entries were stored, but the change feed lacks the food rows of new foods {missing}; "
            "the app may not show them: read the day before writing again (never resend blindly)"
        )


def _feed_entries(http: HttpClient, since_ms: int) -> dict[bytes, FoodLogEntry]:
    """The latest copy of every food entry in the change feed since ``since_ms``."""
    return latest_in_feed(http, since_ms, food_log_entries, _key, _updated)


def _matches(sent: FoodLogEntry, stored: FoodLogEntry) -> bool:
    a, b = sent.serving, stored.serving
    return (
        stored.context.deleted == sent.context.deleted
        and stored.context.day_number == sent.context.day_number
        and stored.context.meal == sent.context.meal
        and stored.food.unique_id == sent.food.unique_id
        and a.measure[0] == b.measure[0]
        and stored_precision(a.quantity) == stored_precision(b.quantity)
        and abs(a.nutrients.get("calories", -1) - b.nutrients.get("calories", -1)) < 1e-6
    )


def _read_back(http: HttpClient, sent: list[FoodLogEntry], since_ms: int) -> list[FoodLogEntry]:
    """Poll the change feed (read-only) until every sent entry is stored as sent."""
    return read_back(
        http,
        sent,
        since_ms,
        decode=food_log_entries,
        key=_key,
        updated=_updated,
        matches=_matches,
        error=FoodLogWriteError,
        attempts=READBACK_ATTEMPTS,
        pause_s=READBACK_PAUSE_S,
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


def _check_rows(http: HttpClient, rows: list[EntityValue], since_ms: int) -> None:
    """Every section row sent must be in the change feed with its value."""
    if not rows:
        return
    feed = read_after_ack(
        lambda: fetch_changes(http, since_ms - FEED_MARGIN_MS).entity_values(),
        ids=", ".join(r.entity_id.hex() for r in rows),
        error=FoodLogWriteError,
    )
    stored = {(r.entity_id, r.entity_type, r.name): r.value for r in feed if not r.deleted}
    wrong = [
        r.entity_id.hex()
        for r in rows
        if stored.get((r.entity_id, r.entity_type, r.name)) != r.value
    ]
    if wrong:
        raise FoodLogWriteError(
            f"entries {wrong} were stored, but their snack section row is not in the change feed; "
            "read the day before writing again (never resend blindly)"
        )


def add_food_entries(
    http: HttpClient,
    entries: list[FoodLogEntry],
    *,
    sections: Mapping[bytes, int] | None = None,
    new_foods: Sequence[AppFood] = (),
) -> list[FoodEntryWrite]:
    """Write new entries in ONE transaction and read every one back from the feed.

    ``sections`` maps an entry's unique id to a snack section (1 morning,
    2 afternoon, 3 plain) for entries in meal 3; the row rides in the same
    transaction, as :mod:`lose_it.core.sections` describes it.

    ``new_foods`` are the search results (:func:`lose_it.core.food_search.search_foods`)
    of foods the account has never logged: their ``ActiveFoods`` and
    ``ActiveFoodServings`` rows ride in the same transaction, as the app sends
    them (:mod:`lose_it.core.food_rows`), and are read back too. A food already
    in the account's ``ActiveFoods`` is never passed here: its entry goes alone.
    """
    if not entries:
        raise ValueError("nothing to write")
    for entry in entries:
        if entry.context.deleted or entry.serving.measure not in UNITS.values():
            raise ValueError(f"entry {entry.context.unique_id.hex()} is deleted or not in g/ml")
    rows = [
        row for e in entries for row in _section_row(e, (sections or {}).get(e.context.unique_id))
    ]
    foods = _new_food_rows(http, entries, new_foods)
    transaction_id, started = _send(http, entries, rows, foods)
    stored = _read_back(http, entries, started)
    _check_rows(http, rows, started)
    _check_new_foods(http, foods, started, ids=", ".join(_key(e).hex() for e in entries))
    return [FoodEntryWrite(e.context.unique_id.hex(), transaction_id, e) for e in stored]


def new_search_food_entry(
    *, food: AppFood, day: date, meal: int, amount: float, unit: str, entry_order: int
) -> FoodLogEntry:
    """A new entry of a search result, sized in ``unit`` ("g" or "ml") from the search's own servings.

    Pass the same ``food`` to :func:`add_food_entries` as ``new_foods`` when the
    account has never logged it.
    """
    base_units = base_units_for(food, amount, unit)
    return new_food_entry(
        food=food_identifier(food),
        day=day,
        meal=meal,
        amount=amount,
        unit=unit,
        base_units=base_units,
        nutrients=entry_nutrients(food, base_units),
        entry_order=entry_order,
    )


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
