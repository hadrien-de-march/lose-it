"""Writing and deleting exercise entries through the gateway, against a fake server.

The fake behaves like the real one where it matters: a transaction needs a
positive int32 id and ``version = 2``, an applied one is acknowledged in
response field 1, and its exercise entries show up in the change feed. Its
switches model the failures a caller must survive: ``drop`` (no
acknowledgement), ``hide`` (acknowledged, never in the feed), ``change``
(acknowledged, stored with other contents) and ``fail_read`` (the Nth feed read
after the write times out). All values are invented.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date

import httpx
import pytest

from lose_it.core import exercise_log_write, gateway
from lose_it.core._http import HttpClient
from lose_it.core.exercise_log import EntryProfile, Exercise, ExerciseLogEntry, ExerciseLogError
from lose_it.core.exercise_log_write import (
    ExerciseLogWriteError,
    add_exercise_entry,
    delete_exercise_entry,
    new_exercise_entry,
)
from lose_it.core.gateway import _bytes_field, _fields, _int_field

from .test_exercise_log import CATEGORY, ENTRY_ID, EXERCISE, PROFILE, app_message, tiny_database


class FakeGateway:
    def __init__(self) -> None:
        self.entries: dict[bytes, tuple[bytes, int]] = {}
        self.writes: list[list[bytes]] = []
        self.food_writes = 0
        self.drop = False
        self.hide = False
        self.broken = False
        self.change: Callable[[ExerciseLogEntry], ExerciseLogEntry] | None = None
        self.fail_read = 0
        self.reads_after_write = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        parsed = _fields(request.content)
        token = next(int(v) for f, w, v in parsed if f == 2 and w == 0)
        now = int(time.time() * 1000)
        out = b""
        for f, w, tx in parsed:
            if f == 1 and w == 2:
                out += self._apply(tx, now)  # type: ignore[arg-type]
        if self.broken and self.writes:
            raise httpx.ReadTimeout("invented timeout", request=request)
        if self.writes and not any(f == 1 and w == 2 for f, w, _ in parsed):
            self.reads_after_write += 1
            if self.reads_after_write == self.fail_read:
                raise httpx.ReadTimeout("invented read-back timeout", request=request)
        changed = b"".join(_bytes_field(8, r) for r, at in self.entries.values() if at >= token)
        if changed:
            out += _bytes_field(3, _int_field(1, 1) + changed)
        return httpx.Response(200, content=out + _int_field(4, now))

    def _apply(self, tx: bytes, now: int) -> bytes:
        fields = _fields(tx)
        tx_id = next(int(v) for n, k, v in fields if n == 1 and k == 0)  # type: ignore[arg-type]
        entries = [bytes(v) for n, k, v in fields if n == 8 and k == 2]  # type: ignore[arg-type]
        self.food_writes += sum(1 for n, _, _ in fields if n == 7)
        self.writes.append(entries)
        if self.drop or (16, 0, 2) not in fields:
            return b""
        if not self.hide:
            for raw in entries:
                entry = ExerciseLogEntry.decode(raw)
                stored = raw if self.change is None else self.change(entry).encode()
                self.entries[entry.unique_id] = (stored, now)
        return _int_field(1, tx_id)


@pytest.fixture
def server(httpx_mock, monkeypatch) -> FakeGateway:
    fake = FakeGateway()
    httpx_mock.add_callback(fake, url=gateway.GATEWAY_URL, method="POST", is_reusable=True)
    monkeypatch.setattr(exercise_log_write, "READBACK_PAUSE_S", 0.0)
    return fake


@pytest.fixture
def http(test_config):
    client = HttpClient(test_config, token="tok")
    yield client
    client.close()


def _add(http: HttpClient, **overrides: object):
    kwargs: dict[str, object] = {
        "exercise": EXERCISE,
        "category": CATEGORY,
        "day": date(2026, 12, 17),
        "minutes": 35,
        "calories": 280.0,
        "profile": PROFILE,
    }
    kwargs.update(overrides)
    return add_exercise_entry(http, **kwargs)  # type: ignore[arg-type]


def test_add_sends_one_exercise_entry_and_reads_it_back(server, http):
    result = _add(http)
    assert len(server.writes) == 1 and len(server.writes[0]) == 1
    assert server.food_writes == 0
    sent = ExerciseLogEntry.decode(server.writes[0][0])
    assert (sent.minutes, sent.calories, sent.profile) == (35, 280.0, PROFILE)
    assert sent.exercise == EXERCISE and sent.category == CATEGORY
    assert sent.local_id == -1 and not sent.deleted and sent.flag_13 == 0
    assert sent.unique_id[6] >> 4 == 4  # a fresh uuid4
    assert result.entry_id == sent.unique_id.hex()
    assert result.entry == sent


def test_zero_minutes_is_a_valid_entry(server, http):
    assert _add(http, minutes=0, calories=55.0).entry.minutes == 0


def test_a_transport_failure_after_sending_raises_and_is_not_retried(server, http):
    server.broken = True
    with pytest.raises(ExerciseLogWriteError, match="may still have landed"):
        _add(http)
    assert len(server.writes) == 1


@pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"minutes": -1}, "minutes must be"),
        ({"minutes": 12.5}, "minutes must be"),
        ({"calories": -3.0}, "calories burnt"),
        ({"calories": float("nan")}, "calories burnt"),
        ({"exercise": Exercise(b"\x01", "Test", "Img", 1.0)}, "exercise unique id"),
    ],
)
def test_add_refuses_before_sending_anything(server, http, overrides, message):
    with pytest.raises(ValueError, match=message):
        _add(http, **overrides)
    assert server.writes == []


def test_an_unacknowledged_write_raises_and_is_not_retried(server, http):
    server.drop = True
    with pytest.raises(ExerciseLogWriteError, match="not acknowledged") as caught:
        _add(http)
    assert len(server.writes) == 1
    sent = ExerciseLogEntry.decode(server.writes[0][0])
    assert sent.unique_id.hex() in str(caught.value)


def test_an_acknowledged_write_missing_from_the_feed_raises_naming_it(server, http):
    server.hide = True
    with pytest.raises(ExerciseLogWriteError, match="missing") as caught:
        _add(http)
    assert len(server.writes) == 1  # read-backs only, never a second write
    assert ExerciseLogEntry.decode(server.writes[0][0]).unique_id.hex() in str(caught.value)


def test_a_feed_read_failing_after_the_ack_raises_the_writer_error_naming_the_entry(server, http):
    server.fail_read = 1
    with pytest.raises(ExerciseLogWriteError, match="read-back for entries") as caught:
        _add(http)
    assert len(server.writes) == 1  # never resent
    assert ExerciseLogEntry.decode(server.writes[0][0]).unique_id.hex() in str(caught.value)
    assert "never resend" in str(caught.value) and caught.value.__cause__ is not None


@pytest.mark.parametrize(
    "change",
    [
        lambda e: replace(e, minutes=e.minutes + 1),
        lambda e: replace(e, day_number=e.day_number + 1),
        lambda e: replace(e, calories=e.calories + 1.0),
        lambda e: replace(e, deleted=True),
        lambda e: replace(e, exercise=replace(e.exercise, unique_id=bytes(16))),
    ],
    ids=["minutes", "day", "calories", "deleted", "exercise"],
)
def test_an_acknowledged_entry_stored_with_other_contents_raises_naming_it(server, http, change):
    server.change = change
    with pytest.raises(ExerciseLogWriteError, match="different") as caught:
        _add(http)
    assert len(server.writes) == 1  # read-backs only, never a second write
    assert ExerciseLogEntry.decode(server.writes[0][0]).unique_id.hex() in str(caught.value)


def test_delete_resends_the_feed_copy_marked_deleted(server, http):
    added = _add(http)
    result = delete_exercise_entry(http, added.entry_id)
    gone = ExerciseLogEntry.decode(server.writes[-1][0])
    assert gone.deleted and gone.unique_id == added.entry.unique_id
    assert (gone.exercise, gone.minutes, gone.calories) == (EXERCISE, 35, 280.0)
    assert result.entry.deleted and result.entry_id == added.entry_id


def test_delete_falls_back_to_the_account_database(server, http):
    delete_exercise_entry(http, ENTRY_ID.hex(), db_bytes=tiny_database())
    gone = ExerciseLogEntry.decode(server.writes[-1][0])
    original = ExerciseLogEntry.decode(app_message())
    assert gone.deleted and gone.unique_id == ENTRY_ID
    assert (gone.exercise, gone.category, gone.profile) == (
        original.exercise,
        original.category,
        original.profile,
    )


def test_delete_refuses_an_entry_already_deleted(server, http):
    server.entries[ENTRY_ID] = (app_message(deleted=1), int(time.time() * 1000))
    with pytest.raises(ExerciseLogWriteError, match="already deleted"):
        delete_exercise_entry(http, ENTRY_ID.hex())
    assert server.writes == []


def test_delete_of_an_unknown_entry_names_it(server, http):
    with pytest.raises(ExerciseLogError, match="ab" * 16):
        delete_exercise_entry(http, "ab" * 16, db_bytes=tiny_database())


@pytest.mark.parametrize("weight", [0.0, float("nan"), float("inf")])
def test_new_entry_refuses_a_profile_without_a_usable_weight(weight):
    with pytest.raises(ValueError, match="weight"):
        new_exercise_entry(
            exercise=EXERCISE,
            category=CATEGORY,
            day=date(2026, 12, 17),
            minutes=10,
            calories=50.0,
            profile=EntryProfile(weight, 2000.0, 2),
        )
