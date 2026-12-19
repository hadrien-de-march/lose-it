"""Regression guard for the ``GoalsSummary/2412232725`` schema (web build 768A09C5…).

Lose It!'s 2026-11-18 redeploy changed ``GoalsSummary`` from ``/26794011``
(22 fields) to ``/2412232725`` (20 fields). Read against ``/26794011``, the
boolean at position 11 became a double and one of the seven objects that
followed it is gone. Every daily-details response carries one, so a missing
or misaligned schema leaves the whole range response ``__partial__`` and no
entry is read.

The stream below is synthetic (no captured account data): an ``ArrayList``
holding one ``GoalsSummary`` followed by an ``Integer`` sentinel. If the
schema reads one token too many or too few, the sentinel comes out wrong.
"""

from __future__ import annotations

from lose_it.core._decoder import decode_response

_ARRAY_LIST = "java.util.ArrayList/4159755760"
_GOALS_SUMMARY = "com.loseit.core.client.model.GoalsSummary/2412232725"
_INTEGER = "java.lang.Integer/3438268394"

# Field kinds in declaration order, read from deserializer ``UOg`` of the
# 768A09C54FFFF874085610873AE46A16 permutation (``XFd`` object, ``eGd``
# boolean, ``fGd`` number), with the token each one gets.
_FIELDS: list[tuple[str, object]] = [
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("BOOLEAN", 1),
    ("DOUBLE", 1.5),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("DOUBLE", 2.5),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("DOUBLE", 3.5),
    ("DOUBLE", 4.5),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("OBJECT", 0),
    ("DOUBLE", 5.5),
    ("BOOLEAN", 1),
]
_SENTINEL = 42


def _body() -> str:
    # Read order: list type, length, GoalsSummary type, its fields, Integer type, sentinel.
    read_order: list[object] = [1, 2, 2, *(token for _, token in _FIELDS), 3, _SENTINEL]
    data = ",".join(str(token) for token in reversed(read_order))
    strings = ",".join(f'"{s}"' for s in (_ARRAY_LIST, _GOALS_SUMMARY, _INTEGER))
    return f"//OK[{data},[{strings}],0,7]"


def test_goals_summary_2412232725_reads_exactly_its_fields() -> None:
    decoded = decode_response(_body(), strict=True)

    summary, sentinel = decoded["items"]
    assert summary["__type__"] == _GOALS_SUMMARY
    assert sentinel == _SENTINEL
    assert [summary[f"f{i}"] for i in (3, 6, 10, 11, 18)] == [1.5, 2.5, 3.5, 4.5, 5.5]
    assert [summary[f"f{i}"] for i in (2, 19)] == [True, True]
    assert "f20" not in summary
