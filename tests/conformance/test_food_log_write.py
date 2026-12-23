"""Writing and deleting food entries through the gateway, against a fake server.

The fake behaves like the real one where it matters: a transaction needs a
positive int32 id and ``version = 2``, an applied one is acknowledged in
response field 1, and its food entries show up in the change feed. Two switches
model the failures a caller must survive: ``drop`` (no acknowledgement),
``hide`` (acknowledged, never in the feed) and ``fail_read`` (the Nth feed read
after the write times out). All values are invented.
"""

from __future__ import annotations

import time
from datetime import date

import httpx
import pytest

from lose_it.core import food_log_write, gateway
from lose_it.core._http import HttpClient
from lose_it.core.food_log import (
    MEASURE_GRAM,
    FoodIdentifier,
    FoodLogEntry,
    FoodLogError,
    Serving,
)
from lose_it.core.food_log_write import (
    FoodLogWriteError,
    add_food_entry,
    delete_food_entry,
    new_food_entry,
    scaled_serving,
)
from lose_it.core.gateway import EntityValue, _bytes_field, _fields, _int_field

from .test_food_log import ENTRY_ID, _app_message, tiny_database

FOOD = FoodIdentifier(bytes.fromhex("00112233445566778899aabbccddeeff"), "Test Rice", "", "Rice")
NUTRIENTS = {"calories": 195.0, "fat": 0.4, "carbohydrates": 42.0, "protein": 4.0}


class FakeGateway:
    def __init__(self) -> None:
        self.entries: dict[bytes, tuple[bytes, int]] = {}
        self.rows: list[EntityValue] = []
        self.writes: list[list[bytes]] = []
        self.drop = False
        self.hide = False
        self.hide_rows = False
        self.broken = False
        self.fail_read = 0
        self.reads_after_write = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        parsed = _fields(request.content)
        token = next(int(v) for f, w, v in parsed if f == 2 and w == 0)
        now = int(time.time() * 1000)
        out = b""
        for f, w, tx in parsed:
            if f == 1 and w == 2:
                out += self._apply(tx, now)
        if self.broken and self.writes:
            raise httpx.ReadTimeout("invented timeout", request=request)
        if self.writes and not any(f == 1 and w == 2 for f, w, _ in parsed):
            self.reads_after_write += 1
            if self.reads_after_write == self.fail_read:
                raise httpx.ReadTimeout("invented read-back timeout", request=request)
        changed = b"".join(_bytes_field(7, r) for r, at in self.entries.values() if at >= token)
        if not self.hide_rows:
            changed += b"".join(_bytes_field(23, row.encode()) for row in self.rows)
        if changed:
            out += _bytes_field(3, _int_field(1, 1) + changed)
        return httpx.Response(200, content=out + _int_field(4, now))

    def _apply(self, tx: bytes, now: int) -> bytes:
        fields = _fields(tx)
        tx_id = next(int(v) for n, k, v in fields if n == 1 and k == 0)
        entries = [bytes(v) for n, k, v in fields if n == 7 and k == 2]  # type: ignore[arg-type]
        self.writes.append(entries)
        if self.drop or (16, 0, 2) not in fields:
            return b""
        self.rows += [EntityValue.decode(v) for n, k, v in fields if n == 23]  # type: ignore[arg-type]
        if not self.hide:
            for raw in entries:
                self.entries[FoodLogEntry.decode(raw).context.unique_id] = (raw, now)
        return _int_field(1, tx_id)


@pytest.fixture
def server(httpx_mock, monkeypatch) -> FakeGateway:
    fake = FakeGateway()
    httpx_mock.add_callback(fake, url=gateway.GATEWAY_URL, method="POST", is_reusable=True)
    monkeypatch.setattr(food_log_write, "READBACK_PAUSE_S", 0.0)
    return fake


@pytest.fixture
def http(test_config):
    client = HttpClient(test_config, token="tok")
    yield client
    client.close()


def _add(http: HttpClient, **overrides: object):
    kwargs: dict[str, object] = {
        "food": FOOD,
        "day": date(2026, 12, 17),
        "meal": 2,
        "amount": 150.0,
        "unit": "g",
        "base_units": 1.5,
        "nutrients": NUTRIENTS,
        "entry_order": 3,
    }
    kwargs.update(overrides)
    return add_food_entry(http, **kwargs)  # type: ignore[arg-type]


def test_add_sends_one_gram_entry_and_reads_it_back(server, http):
    result = _add(http)
    assert len(server.writes) == 1 and len(server.writes[0]) == 1
    sent = FoodLogEntry.decode(server.writes[0][0])
    assert sent.serving.measure == MEASURE_GRAM and sent.serving.quantity == 150.0
    assert sent.serving.display == "150  Grams"
    assert sent.context.local_id == -1 and sent.context.created == sent.context.last_updated
    assert sent.context.meal == 2 and sent.context.entry_order == 3
    assert result.entry_id == sent.context.unique_id.hex()
    assert result.entry == sent


def test_add_with_a_snack_section_sends_the_row_in_the_same_transaction(server, http):
    result = _add(http, meal=3, section=1)
    assert [(r.entity_id.hex(), r.name, r.value) for r in server.rows] == [
        (result.entry_id, "FoodLogTypeExtra", "1")
    ]
    with pytest.raises(ValueError, match="meal 3"):
        _add(http, meal=0, section=1)


def test_a_section_row_missing_from_the_feed_raises(server, http):
    server.hide_rows = True
    with pytest.raises(FoodLogWriteError, match="snack section"):
        _add(http, meal=3, section=2)
    assert len(server.writes) == 1


@pytest.mark.parametrize("fail_read", [1, 2], ids=["entry read-back", "section row read-back"])
def test_a_feed_read_failing_after_the_ack_raises_the_writer_error_naming_the_entry(
    server, http, fail_read
):
    server.fail_read = fail_read
    with pytest.raises(FoodLogWriteError, match="read-back for entries") as caught:
        _add(http, meal=3, section=1)
    assert len(server.writes) == 1  # never resent
    assert server.reads_after_write == fail_read  # the failing read was the last one
    assert FoodLogEntry.decode(server.writes[0][0]).context.unique_id.hex() in str(caught.value)
    assert caught.value.__cause__ is not None


def test_a_transport_failure_after_sending_raises_and_is_not_retried(server, http):
    server.broken = True
    with pytest.raises(FoodLogWriteError, match="may still have landed"):
        _add(http)
    assert len(server.writes) == 1


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"unit": "serving"}, "grams or millilitres only"),
        ({"meal": 5}, "meal must be"),
        ({"amount": 0.0}, "must be positive"),
        ({"nutrients": {"calories": 1.0, "vitamin_z": 2.0}}, "unknown nutrient"),
        ({"nutrients": {"fat": 1.0}}, "calories"),
    ],
)
def test_add_refuses_before_sending_anything(server, http, overrides, message):
    with pytest.raises(ValueError, match=message):
        _add(http, **overrides)
    assert server.writes == []


def test_an_unacknowledged_write_raises_and_is_not_retried(server, http):
    server.drop = True
    with pytest.raises(FoodLogWriteError, match="not acknowledged") as caught:
        _add(http)
    assert len(server.writes) == 1
    sent = FoodLogEntry.decode(server.writes[0][0])
    assert sent.context.unique_id.hex() in str(caught.value)


def test_an_acknowledged_write_missing_from_the_feed_raises_naming_it(server, http):
    server.hide = True
    with pytest.raises(FoodLogWriteError, match="missing") as caught:
        _add(http)
    assert len(server.writes) == 1  # read-backs only, never a second write
    assert FoodLogEntry.decode(server.writes[0][0]).context.unique_id.hex() in str(caught.value)


def test_delete_resends_the_feed_copy_marked_deleted(server, http):
    added = _add(http)
    result = delete_food_entry(http, added.entry_id)
    gone = FoodLogEntry.decode(server.writes[-1][0])
    assert gone.context.deleted and gone.serving == added.entry.serving
    assert result.entry.context.deleted and result.entry_id == added.entry_id


def test_delete_falls_back_to_the_account_database(server, http):
    delete_food_entry(http, ENTRY_ID.hex(), db_bytes=tiny_database())
    gone = FoodLogEntry.decode(server.writes[-1][0])
    original = FoodLogEntry.decode(_app_message())
    assert gone.context.deleted and gone.context.unique_id == ENTRY_ID
    assert gone.serving == original.serving and gone.food == original.food


def test_delete_refuses_an_entry_already_deleted(server, http):
    server.entries[ENTRY_ID] = (_app_message(deleted=1), int(time.time() * 1000))
    with pytest.raises(FoodLogWriteError, match="already deleted"):
        delete_food_entry(http, ENTRY_ID.hex())
    assert server.writes == []


def test_delete_of_an_unknown_entry_names_it(server, http):
    with pytest.raises(FoodLogError, match="ab" * 16):
        delete_food_entry(http, "ab" * 16, db_bytes=tiny_database())


def test_new_entry_ids_are_fresh_uuid4s():
    first = new_food_entry(
        food=FOOD,
        day=date(2026, 12, 17),
        meal=0,
        amount=10.0,
        unit="ml",
        base_units=0.1,
        nutrients={"calories": 5.0},
        entry_order=0,
    )
    assert first.context.unique_id[6] >> 4 == 4
    assert first.serving.measure == (11, "Milliliter", "Milliliters")


def test_scaled_serving_scales_totals_and_keeps_unknowns():
    previous = Serving(100.0, 1.0, MEASURE_GRAM, {"calories": 130.0, "fat": -1.0, "weight": 100.0})
    scaled = scaled_serving(previous, 150.0)
    assert scaled.quantity == 150.0 and scaled.base_units == 1.5
    assert scaled.nutrients == {"calories": 195.0, "fat": -1.0}
    with pytest.raises(ValueError, match="not grams"):
        scaled_serving(Serving(1.0, 1.0, (31, "Serving", "Servings"), {}), 2.0)
