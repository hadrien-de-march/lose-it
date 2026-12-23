"""Plain-serving food entries through the gateway, against an invented database and a fake server.

Every value is invented. ``_serving_message`` spells a plain-serving entry out
field by field with the raw protobuf helpers, in the layout the change feed
carries for a "1 calorie" food (1 kcal per serving, only the energy known; see
``docs/gateway-food-log.md``): the SDK must build it from the account database
alone, byte for byte.
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from datetime import date

import pytest

from lose_it.core import food_log_servings
from lose_it.core._dates import day_number_for
from lose_it.core.food_log import (
    MEASURE_GRAM,
    MEASURE_SERVING,
    EntryContext,
    FoodIdentifier,
    FoodLogEntry,
    FoodLogError,
    Serving,
)
from lose_it.core.food_log_db import COLUMN_NUTRIENTS, _column
from lose_it.core.food_log_servings import (
    add_food_servings_entry,
    food_servings_from_account_db,
    new_food_servings_entry,
    send_food_servings_entry,
)
from lose_it.core.food_log_write import FoodLogWriteError
from lose_it.core.gateway import _bytes_field, _int_field

from .test_food_log import _d, _s
from .test_food_log_write import FakeGateway

ONE_KCAL = bytes.fromhex("a1" * 16)
SNACK_BAR = bytes.fromhex("b2" * 16)
CUP_SOUP = bytes.fromhex("c3" * 16)
GRAM_RICE = bytes.fromhex("d4" * 16)
NO_SERVING = bytes.fromhex("e5" * 16)
ENTRY_ID = bytes.fromhex("1f2e3d4c5b6a79889706a5b4c3d2e1f0")
DAY = date(2026, 12, 17)
DAY_NUM = day_number_for(DAY)
UPDATED = 1_797_000_000_000


def _database() -> bytes:
    """ActiveFoods and ActiveFoodServings rows of five invented foods."""
    columns = ", ".join(f"LastServing{_column(n)} REAL" for n in COLUMN_NUTRIENTS)
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            "CREATE TABLE ActiveFoods (UniqueId BLOB, Name TEXT, ProductName TEXT,"
            " ProductType INTEGER, Image TEXT, MeasureId INTEGER, MeasureNamePlural TEXT,"
            f" LastServingQuantity REAL, LastServingBaseUnits REAL, {columns});"
            "CREATE TABLE ActiveFoodServings (FoodUniqueId BLOB, MeasureId INTEGER,"
            " Quantity REAL, BaseMultiplier REAL, Deleted INTEGER);"
        )
        insert = (
            "INSERT INTO ActiveFoods (UniqueId, Name, ProductName, ProductType, Image, MeasureId,"
            " MeasureNamePlural, LastServingQuantity, LastServingBaseUnits, LastServingCalories,"
            " LastServingFat, LastServingProtein) VALUES (?, ?, '', 0, 'Default', ?, ?, ?, ?, ?, ?, ?)"
        )
        rows = [
            # 1 kcal per serving, last logged as 40 servings; nothing but the energy known
            (ONE_KCAL, "1 calorie", 31, "Servings", 40.0, 40.0, 40.0, -1.0, -1.0),
            # 2 servings = 1 base unit of 180 kcal
            (SNACK_BAR, "Test Bar", 31, "Servings", 2.0, 1.0, 180.0, 6.0, 8.0),
            # last used in cups; a stored plain serving says 1 serving = 0.5 base unit
            (CUP_SOUP, "Test Soup", 3, "Cups", 1.0, 1.0, 120.0, 2.0, 5.0),
            (GRAM_RICE, "Test Rice", 8, "Grams", 150.0, 1.5, 195.0, 0.4, 4.0),
            (NO_SERVING, "Test Jam", 2, "Tablespoons", 1.0, 1.0, 50.0, -1.0, -1.0),
        ]
        connection.executemany(insert, rows)
        connection.execute(
            "INSERT INTO ActiveFoodServings VALUES (?, 31, 2.0, 1.0, 0)", (CUP_SOUP,)
        )
        connection.execute(
            "INSERT INTO ActiveFoodServings VALUES (?, 31, 1.0, 9.0, 1)", (NO_SERVING,)
        )
        connection.commit()
        return connection.serialize()
    finally:
        connection.close()


def _serving_message(servings: int) -> bytes:
    """An invented "1 calorie" entry of ``servings`` servings, laid out as the feed carries one."""
    context = (
        _int_field(1, -1)
        + _int_field(2, DAY_NUM)
        + _int_field(3, 3)
        + _int_field(4, 7)
        + _bytes_field(5, ENTRY_ID)
        + _int_field(6, 0)
        + _int_field(7, 0)
        + _int_field(8, UPDATED)
        + _int_field(9, 0)
        + _int_field(12, UPDATED)
    )
    food = (
        _int_field(1, -1)
        + _s(2, "1 calorie")
        + _int_field(3, -1)
        + _int_field(4, 0)
        + _s(5, "")
        + _s(6, "Default")
        + _s(7, "Default")
        + _bytes_field(8, ONE_KCAL)
    )
    label = f"{servings}  {'Serving' if servings == 1 else 'Servings'}"
    size = (
        _s(1, label)
        + _d(2, float(servings))
        + _d(3, float(servings))
        + _bytes_field(4, _int_field(1, 31) + _s(2, "Serving") + _s(3, "Servings"))
        + _int_field(5, 0)
    )
    fixed = [float(servings), float(servings)] + [-1.0] * 8
    nutrients = b"".join(_d(n, v) for n, v in enumerate(fixed, start=1))
    nutrients += _bytes_field(13, _s(1, "energy") + _d(2, float(servings)))
    serving = _bytes_field(1, size) + _bytes_field(2, nutrients)
    return _bytes_field(2, context) + _bytes_field(3, food) + _bytes_field(4, serving)


def _with_fixed_context(entry: FoodLogEntry) -> FoodLogEntry:
    context = EntryContext(ENTRY_ID, DAY_NUM, 3, 7, UPDATED, UPDATED)
    return replace(entry, context=context)


# ── layout ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("servings", [1, 85, 312])
def test_an_entry_built_from_the_database_matches_the_feed_layout(servings):
    food, serving = food_servings_from_account_db(_database(), ONE_KCAL.hex(), servings)
    entry = new_food_servings_entry(food=food, serving=serving, day=DAY, meal=3, entry_order=7)
    assert entry.context.day_number == DAY_NUM
    assert _with_fixed_context(entry).encode() == _serving_message(servings)


def test_the_feed_layout_decodes_field_by_field():
    entry = FoodLogEntry.decode(_serving_message(85))
    assert entry.food == FoodIdentifier(ONE_KCAL, "1 calorie", "", "Default", 0)
    assert entry.serving.measure == MEASURE_SERVING == (31, "Serving", "Servings")
    assert entry.serving.display == "85  Servings"
    assert entry.serving.quantity == entry.serving.base_units == 85.0
    assert entry.serving.nutrients == {"calories": 85.0}
    assert entry.encode() == _serving_message(85)


def test_sizing_scales_base_units_and_known_nutrients_with_the_servings():
    _, bar = food_servings_from_account_db(_database(), SNACK_BAR.hex(), 3.0)
    assert bar.measure == MEASURE_SERVING and bar.quantity == 3.0
    assert bar.base_units == pytest.approx(1.5)
    assert bar.nutrients == pytest.approx({"calories": 270.0, "fat": 9.0, "protein": 12.0})


def test_a_food_last_used_in_another_measure_takes_its_stored_plain_serving():
    _, soup = food_servings_from_account_db(_database(), CUP_SOUP.hex(), 4.0)
    assert soup.base_units == pytest.approx(2.0)
    assert soup.nutrients["calories"] == pytest.approx(240.0)


# ── refusals, before anything is sent ───────────────────────────────────────


@pytest.mark.parametrize(
    ("food", "message"),
    [
        (GRAM_RICE, "grams or millilitres"),
        ("ab" * 16, "not in the account database"),
        (NO_SERVING, "no plain-serving measure"),
    ],
)
def test_sizing_refuses_by_food_id(food, message):
    food_id = food if isinstance(food, str) else food.hex()
    with pytest.raises(FoodLogError, match=message) as caught:
        food_servings_from_account_db(_database(), food_id, 2.0)
    assert food_id in str(caught.value)


@pytest.mark.parametrize("servings", [0.0, -3.0, float("nan"), float("inf"), True])
def test_sizing_refuses_a_bad_number_of_servings(servings):
    with pytest.raises(ValueError, match="servings must be"):
        food_servings_from_account_db(_database(), ONE_KCAL.hex(), servings)


def test_a_new_entry_refuses_a_gram_serving_and_a_bad_meal():
    food, serving = food_servings_from_account_db(_database(), ONE_KCAL.hex(), 5.0)
    with pytest.raises(ValueError, match="plain servings"):
        new_food_servings_entry(
            food=food,
            serving=replace(serving, measure=MEASURE_GRAM),
            day=DAY,
            meal=3,
            entry_order=0,
        )
    with pytest.raises(ValueError, match="meal must be"):
        new_food_servings_entry(food=food, serving=serving, day=DAY, meal=4, entry_order=0)
    with pytest.raises(ValueError, match="calories"):
        new_food_servings_entry(
            food=food, serving=replace(serving, nutrients={}), day=DAY, meal=3, entry_order=0
        )


# ── sending ─────────────────────────────────────────────────────────────────


@pytest.fixture
def server(httpx_mock, monkeypatch) -> FakeGateway:
    from lose_it.core import food_log_write, gateway

    fake = FakeGateway()
    httpx_mock.add_callback(fake, url=gateway.GATEWAY_URL, method="POST", is_reusable=True)
    monkeypatch.setattr(food_log_write, "READBACK_PAUSE_S", 0.0)
    return fake


@pytest.fixture
def http(test_config):
    from lose_it.core._http import HttpClient

    client = HttpClient(test_config, token="tok")
    yield client
    client.close()


def _add(http, **overrides: object):
    kwargs: dict[str, object] = {
        "food_id": ONE_KCAL.hex(),
        "servings": 85.0,
        "day": DAY,
        "meal": 3,
        "entry_order": 7,
        "db_bytes": _database(),
    }
    kwargs.update(overrides)
    return add_food_servings_entry(http, **kwargs)  # type: ignore[arg-type]


def test_add_sends_once_and_reads_the_entry_back(server, http):
    result = _add(http)
    assert len(server.writes) == 1 and len(server.writes[0]) == 1
    sent = FoodLogEntry.decode(server.writes[0][0])
    assert sent.serving.measure == MEASURE_SERVING and sent.serving.display == "85  Servings"
    assert sent.serving.nutrients == {"calories": 85.0}
    assert sent.context.local_id == -1 and sent.context.created == sent.context.last_updated
    assert sent.context.unique_id[6] >> 4 == 4  # a fresh uuid4
    assert result.entry_id == sent.context.unique_id.hex() and result.entry == sent


def test_add_files_a_snack_section_in_the_same_transaction(server, http):
    result = _add(http, section=2)
    assert [(r.entity_id.hex(), r.name, r.value) for r in server.rows] == [
        (result.entry_id, "FoodLogTypeExtra", "2")
    ]
    assert len(server.writes) == 1


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
def test_a_refused_food_sends_nothing(server, http):
    with pytest.raises(FoodLogError, match="grams or millilitres"):
        _add(http, food_id=GRAM_RICE.hex())
    with pytest.raises(FoodLogError, match="not in the account database"):
        _add(http, food_id="ab" * 16)
    assert server.writes == []


def test_an_unacknowledged_write_raises_and_is_not_resent(server, http):
    server.drop = True
    with pytest.raises(FoodLogWriteError, match="not acknowledged") as caught:
        _add(http)
    assert len(server.writes) == 1
    assert FoodLogEntry.decode(server.writes[0][0]).context.unique_id.hex() in str(caught.value)


def test_an_entry_missing_from_the_feed_raises_and_is_not_resent(server, http):
    server.hide = True
    with pytest.raises(FoodLogWriteError, match="missing"):
        _add(http)
    assert len(server.writes) == 1  # read-backs only, never a second write


def test_a_transport_failure_after_sending_is_not_resent(server, http):
    server.broken = True
    with pytest.raises(FoodLogWriteError, match="may still have landed"):
        _add(http)
    assert len(server.writes) == 1


def test_a_feed_copy_that_differs_from_the_sent_entry_raises(server, http, monkeypatch):
    real_apply = server._apply

    def shrink(tx: bytes, now: int) -> bytes:
        answer = real_apply(tx, now)
        for key, (raw, at) in list(server.entries.items()):
            entry = FoodLogEntry.decode(raw)
            changed = replace(entry, serving=replace(entry.serving, quantity=1.0))
            server.entries[key] = (changed.encode(), at)
        return answer

    monkeypatch.setattr(server, "_apply", shrink)
    with pytest.raises(FoodLogWriteError, match="different"):
        _add(http)
    assert len(server.writes) == 1


def test_send_takes_a_prebuilt_entry_under_the_caller_id(server, http):
    food, serving = food_servings_from_account_db(_database(), ONE_KCAL.hex(), 12.0)
    entry = new_food_servings_entry(food=food, serving=serving, day=DAY, meal=3, entry_order=1)
    entry = replace(entry, context=replace(entry.context, unique_id=ENTRY_ID))
    result = send_food_servings_entry(http, entry)
    assert result.entry_id == ENTRY_ID.hex()
    assert server.entries[ENTRY_ID][0] == entry.encode()


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
def test_send_refuses_a_gram_or_deleted_entry(server, http):
    gram = FoodLogEntry(
        EntryContext(ENTRY_ID, DAY_NUM, 3, 0, UPDATED, UPDATED),
        FoodIdentifier(GRAM_RICE, "Test Rice"),
        Serving(150.0, 1.5, MEASURE_GRAM, {"calories": 195.0}),
    )
    with pytest.raises(ValueError, match="plain servings"):
        send_food_servings_entry(http, gram)
    plain = replace(gram, serving=replace(gram.serving, measure=MEASURE_SERVING))
    with pytest.raises(ValueError, match="plain servings"):
        send_food_servings_entry(http, plain.deleted_at(int(time.time() * 1000)))
    assert server.writes == []


def test_add_downloads_the_database_when_none_is_given(server, http, httpx_mock):
    from lose_it.core._http import DATABASE_URL

    httpx_mock.add_response(method="GET", url=DATABASE_URL, content=_database())
    result = _add(http, db_bytes=None)
    assert len(httpx_mock.get_requests(method="GET", url=DATABASE_URL)) == 1
    assert len(server.writes) == 1
    assert result.entry.serving.nutrients == {"calories": 85.0}


def test_the_module_never_touches_the_gram_writer_units():
    from lose_it.core import food_log_write

    assert MEASURE_SERVING[0] not in {measure[0] for measure in food_log_write.UNITS.values()}
    assert food_log_servings.MEASURE_SERVING == MEASURE_SERVING
