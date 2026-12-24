"""Logging a food new to the account: the food rows ride in the entry's transaction.

The fake server echoes the ``ActiveFoods`` (field 2) and ``ActiveFoodServings``
(field 29) rows of an applied transaction into the change feed, as the real one
does for the app's own first logs; ``hide_food_rows`` models a server that
stores the entry but not the rows, ``omit_measure`` one that drops the serving
row of one measure, and ``stale_active`` one that keeps an older ``ActiveFoods``
row. All values are invented.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import httpx
import pytest

from lose_it.core import food_log_write, gateway
from lose_it.core.food_log import MEASURE_GRAM, FoodLogEntry, FoodLogError
from lose_it.core.food_log_write import (
    FoodLogWriteError,
    add_food_entries,
    add_food_entry,
    new_search_food_entry,
)
from lose_it.core.food_rows import (
    ActiveFoodRow,
    FoodServingRow,
    entry_nutrients,
    last_used_hour,
    new_food_rows,
)
from lose_it.core.food_search import AppFood, AppServing
from lose_it.core.gateway import _bytes_field, _fields, _int_field

from .test_food_log_write import FOOD, NUTRIENTS, FakeGateway

NEW_ID = bytes.fromhex("0f1e2d3c4b5a69788796a5b4c3d2e1f0")
GRAM = AppServing("100 g", 1.0, 100.0, 8, "Gram", "Grams", False)
ML = AppServing("100 ml", 1.0, 100.0, 11, "Milliliter", "Milliliters", False)
PIECE = AppServing("1 each", 0.5, 1.0, 4, "Each", "Each", True)
SEARCH_FOOD = AppFood(
    unique_id=NEW_ID,
    name="Test Cured Sausage",
    brand="Test Brand",
    category="Sausage",
    image="Sausage",
    locale="en-US",
    usda_num=None,
    product_type=0,
    last_updated_ms=0,
    base_units=1.0,
    nutrients={"calories": 400.0, "total_fat_g": 30.0, "protein_g": 25.0, "weight": 100.0},
    servings=(GRAM, PIECE),
)


class RowsGateway(FakeGateway):
    """The test_food_log_write fake, plus the food rows of every applied transaction."""

    def __init__(self) -> None:
        super().__init__()
        self.transactions: list[bytes] = []
        self.food_rows: list[tuple[int, bytes]] = []
        self.hide_food_rows = False
        self.omit_measure: int | None = None
        self.stale_active = False
        self.whole_seconds = False
        self.resize: float | None = None

    def _apply(self, tx: bytes, now: int) -> bytes:
        self.transactions.append(tx)
        if not self.hide_food_rows and not self.drop:
            for n, _, v in _fields(tx):
                if n in (2, 29):
                    self._store(n, bytes(v))  # type: ignore[arg-type]
        return super()._apply(tx, now)

    def _store(self, number: int, raw: bytes) -> None:
        if number == 29 and FoodServingRow.decode(raw).measure_id == self.omit_measure:
            return
        if number == 2 and self.stale_active:
            row = ActiveFoodRow.decode(raw)
            raw = replace(row, last_updated=_cut(row.last_updated) - 1000).encode()
        if self.whole_seconds:
            raw = _whole_seconds(number, raw)
        self.food_rows.append((number, raw))

    def _apply_entries(self) -> None:
        """Entries as the 2026-12-24 server keeps them: lastUpdated cut to the second, resized if asked."""
        for key, (raw, at) in list(self.entries.items()):
            entry = FoodLogEntry.decode(raw)
            context = replace(entry.context, last_updated=_cut(entry.context.last_updated))
            serving = entry.serving
            if self.resize is not None:
                serving = replace(serving, quantity=serving.quantity * self.resize)
            self.entries[key] = (replace(entry, context=context, serving=serving).encode(), at)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.whole_seconds:
            self._apply_entries()
        response = super().__call__(request)
        if not self.food_rows:
            return response
        rows = b"".join(_bytes_field(n, v) for n, v in self.food_rows)
        return httpx.Response(
            200, content=response.content + _bytes_field(3, _int_field(1, 2) + rows)
        )


def _cut(epoch_ms: int) -> int:
    return epoch_ms - epoch_ms % 1000


def _whole_seconds(number: int, raw: bytes) -> bytes:
    if number == 2:
        row = ActiveFoodRow.decode(raw)
        return replace(row, last_updated=_cut(row.last_updated)).encode()
    serving = FoodServingRow.decode(raw)
    return replace(serving, last_updated=_cut(serving.last_updated)).encode()


@pytest.fixture
def server(httpx_mock, monkeypatch) -> RowsGateway:
    fake = RowsGateway()
    httpx_mock.add_callback(fake, url=gateway.GATEWAY_URL, method="POST", is_reusable=True)
    monkeypatch.setattr(food_log_write, "READBACK_PAUSE_S", 0.0)
    return fake


@pytest.fixture
def http(test_config):
    from lose_it.core._http import HttpClient

    client = HttpClient(test_config, token="tok")
    yield client
    client.close()


def _entry(amount: float = 150.0, unit: str = "g", food: AppFood = SEARCH_FOOD) -> FoodLogEntry:
    return new_search_food_entry(
        food=food, day=date(2026, 12, 18), meal=2, amount=amount, unit=unit, entry_order=4
    )


def _sent(server: RowsGateway, number: int) -> list[bytes]:
    return [bytes(v) for n, _, v in _fields(server.transactions[0]) if n == number]  # type: ignore[arg-type]


def test_new_food_rows_ride_in_the_entry_transaction(server, http):
    entry = _entry()
    written = add_food_entries(http, [entry], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1, "entry and food rows go in ONE transaction, sent once"
    assert len(_sent(server, 7)) == 1 and written[0].entry_id == entry.context.unique_id.hex()
    (active,) = [ActiveFoodRow.decode(raw) for raw in _sent(server, 2)]
    assert active.food == entry.food and active.total_usages == 1
    assert active.last_updated == entry.context.last_updated and active.visible
    assert active.serving.quantity == 150.0 and active.serving.nutrients == entry.serving.nutrients
    servings = sorted(
        (FoodServingRow.decode(raw) for raw in _sent(server, 29)), key=lambda r: r.measure_id
    )
    assert [(r.measure_id, r.quantity, r.base_multiplier) for r in servings] == [
        (4, 2.0, 1.0),
        (8, 150.0, 1.5),
    ]
    assert all(r.created == entry.context.created and r.food_id == NEW_ID for r in servings)


def test_active_food_row_is_laid_out_like_the_app():
    entry = _entry()
    rows = new_food_rows([entry], SEARCH_FOOD, hours_from_gmt=1)
    raw = rows.active_food.encode()
    top = {n: v for n, _, v in _fields(raw)}
    assert top[1] == (1 << 64) - 1, "Id is -1, as in every app row"
    assert top[2] == entry.food.encode()
    assert top[3] == entry.serving.encode(size_flag=1) != entry.serving.encode()
    assert (top[4], top[6], top[7], top[8]) == (1, 1, 1, 0)
    assert ActiveFoodRow.decode(raw).encode() == raw


def test_known_food_sends_only_the_entry(server, http):
    add_food_entry(
        http,
        food=FOOD,
        day=date(2026, 12, 17),
        meal=2,
        amount=150.0,
        unit="g",
        base_units=1.5,
        nutrients=NUTRIENTS,
        entry_order=3,
    )
    assert len(server.transactions) == 1 and not _sent(server, 2) and not _sent(server, 29)


def test_food_rows_missing_from_the_feed_raise_and_are_not_resent(server, http):
    server.hide_food_rows = True
    with pytest.raises(FoodLogWriteError, match="food rows of new foods"):
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1


def test_every_measure_a_batch_logs_gets_its_serving_row_once(server, http):
    food = replace(SEARCH_FOOD, servings=(GRAM, ML, PIECE))
    entries = [_entry(food=food), _entry(200.0, "ml", food), _entry(50.0, food=food)]
    add_food_entries(http, entries, new_foods=[food])
    assert len(server.transactions) == 1
    (active,) = [ActiveFoodRow.decode(raw) for raw in _sent(server, 2)]
    assert active.total_usages == 3
    measures = [FoodServingRow.decode(raw).measure_id for raw in _sent(server, 29)]
    assert sorted(measures) == [4, 8, 11], "grams, millilitres and the default piece, once each"


@pytest.mark.parametrize(
    ("omit_measure", "stale_active"),
    [(4, False), (None, True)],
    ids=["serving row missing", "food row stale"],
)
def test_one_kind_of_food_row_missing_from_the_feed_is_enough_to_raise(
    server, http, omit_measure, stale_active
):
    server.omit_measure, server.stale_active = omit_measure, stale_active
    with pytest.raises(FoodLogWriteError, match="food rows of new foods") as caught:
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1
    assert NEW_ID.hex() in str(caught.value)


def test_a_food_row_read_failing_after_the_ack_raises_the_writer_error(server, http):
    server.fail_read = 2  # read 1 confirms the entry, read 2 looks for the food rows
    entry = _entry()
    with pytest.raises(FoodLogWriteError, match="read-back for entries") as caught:
        add_food_entries(http, [entry], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1 and server.reads_after_write == 2
    assert entry.context.unique_id.hex() in str(caught.value)
    assert caught.value.__cause__ is not None


def test_a_new_food_without_an_entry_is_refused_before_sending(httpx_mock, http):
    other = replace(SEARCH_FOOD, unique_id=bytes(16))
    with pytest.raises(ValueError, match="orphans"):
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD, other])
    with pytest.raises(ValueError, match="given twice"):
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD, SEARCH_FOOD])


def test_search_entry_is_sized_from_the_search_servings():
    entry = _entry(amount=50.0)
    assert entry.serving.measure == MEASURE_GRAM and entry.serving.base_units == pytest.approx(0.5)
    assert entry.serving.nutrients == pytest.approx(
        {"calories": 200.0, "fat": 15.0, "protein": 12.5}
    )
    assert entry.food.unique_id == NEW_ID and entry.food.brand == "Test Brand"


def test_entry_nutrients_drop_unknown_and_weight():
    food = replace(SEARCH_FOOD, nutrients={"calories": 10.0, "sugar_g": -1.0, "zinc": 1.0})
    assert entry_nutrients(food, 2.0) == {"calories": 20.0, "zinc": 2.0}


def test_last_used_is_local_hours_since_2001():
    two_am_utc = (978_307_200 + 2 * 3600) * 1000
    assert last_used_hour(two_am_utc, 1) == 3
    assert last_used_hour(two_am_utc + 59 * 60_000, -6) == -4


# ── the server build of 2026-12-24 ──────────────────────────────────────────

CUP = AppServing("1 cup", 1.0, 1.0, 3, "Cup", "Cups", True)
ML_CUP = AppServing("236.588 ml", 1.0, 236.588, 11, "Milliliter", "Milliliters", False)
ML_ONLY_FOOD = replace(
    SEARCH_FOOD,
    name="Test Grape Salad",
    nutrients={"calories": 310.0, "total_fat_g": 24.0, "protein_g": 17.0},
    servings=(CUP, ML_CUP),
)


def test_food_rows_stored_without_their_milliseconds_pass_the_new_food_check(server, http):
    server.whole_seconds = True
    entry = _entry()
    written = add_food_entries(http, [entry], new_foods=[SEARCH_FOOD])
    assert [w.entry_id for w in written] == [entry.context.unique_id.hex()]
    stored = [ActiveFoodRow.decode(raw) for n, raw in server.food_rows if n == 2]
    assert stored and all(row.last_updated % 1000 == 0 for row in stored)
    assert len(server.transactions) == 1


def test_food_rows_a_whole_second_older_than_sent_still_raise(server, http):
    server.whole_seconds, server.stale_active = True, True
    with pytest.raises(FoodLogWriteError, match="food rows of new foods"):
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1


def test_an_ml_only_food_is_sent_in_ml_at_the_stored_precision_and_matches(server, http):
    server.whole_seconds = True
    entry = _entry(179.349032, "ml", ML_ONLY_FOOD)
    assert entry.serving.measure[0] == 11
    assert entry.serving.quantity == 179.349 and entry.serving.base_units == 0.758065
    (written,) = add_food_entries(http, [entry], new_foods=[ML_ONLY_FOOD])
    assert written.entry.serving.quantity == 179.349
    measures = sorted(FoodServingRow.decode(raw).measure_id for raw in _sent(server, 29))
    assert measures == [3, 11], "the millilitres logged, then the default cup"


def test_an_ml_only_food_has_no_gram_serving_to_send():
    with pytest.raises(FoodLogError, match="no 'g' serving"):
        _entry(120.0, "g", ML_ONLY_FOOD)


def test_an_entry_stored_with_another_quantity_still_fails(server, http):
    server.whole_seconds, server.resize = True, 1.01
    with pytest.raises(FoodLogWriteError, match="different"):
        add_food_entries(http, [_entry()], new_foods=[SEARCH_FOOD])
    assert len(server.transactions) == 1
