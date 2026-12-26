"""Section ``ci``: does the scaler's feeding loop still run between two ticks (programme qtp-reference-2026-12, n40).

The loop hands each ready box its next job's config while no tick does (``hcloud_ci_scaler_feeder.py``). When it dies,
nothing else fails: the timer goes on ticking, and paid boxes stand idle from one tick to the next. The scaler says when
a loop last ran in ``hcloud-ci-scaler.feeder.json``, next to its served ledger, and this row grades that moment:

* PASS: a loop ran at most ``LATE_SECONDS`` ago;
* FAIL: the last one ran longer ago, whatever the file says since (a scaler whose ticks all fail goes on writing it),
  or none ever ran although the scaler has tried for longer than that;
* UNKNOWN: no loop is known to have run yet, there is no file, it cannot be read, or its loop ran ``LATE_SECONDS`` after
  this board's clock (the row names it). That is never a pass;
* NA: no pool scaler is declared, or this one is set to keep no loop between its ticks (``run_seconds`` 0).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.pool_queue_wait import pool_ledger
from check_platform.rows import BOARD_COMMAND, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_feeder"
#: The file's name, schema version and states; equal to the scaler's own (``hcloud_ci_scaler_feeder_sign.py``, a test
#: pins them).
SIGN_NAME = "hcloud-ci-scaler.feeder.json"
SIGN_VERSION = 1
STATES = ("feeding", "tick", "ended", "off")
#: UNVALIDATED: operational. No loop runs from a tick's queue listing to the end of its own window: at most 375 s to the
#: window over the 581 ticks of the 24 h to 2026-12-26, then up to 180 s of window and the 120 s the pace may add.
LATE_SECONDS = 900
TARGET = f"the scaler's feeding loop ran within the last {LATE_SECONDS // 60} min, so a ready box waits for no tick"


@dataclass(frozen=True)
class Sign:
    """The scaler's sign of life, as far as the row reads it."""

    #: When a loop last ran or, while none is known to have (``ran``), since when the scaler has tried.
    loop: datetime
    ran: bool
    at: datetime
    state: str
    note: str
    process: str


def _sign(path: Path) -> Sign:
    """The file; a missing, unreadable or misshapen one raises naming it."""
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(node, dict) or node.get("v") != SIGN_VERSION or node.get("state") not in STATES:
            raise ValueError(f"expected a version-{SIGN_VERSION} sign with a state of {STATES}, got {str(node)[:200]}")
        # A sign without ``since`` has its writer's own start in ``loop`` until one ran: only ``feeding`` proves one.
        ran = bool(node["loop"]) and ("since" in node or node["state"] == "feeding")
        return Sign(loop=parse_instant(str(node["loop"] or node["since"])), ran=ran,
                    at=parse_instant(str(node["at"])), state=str(node["state"]), note=str(node["note"]),
                    process=f"pid {node['pid']}, parent {node['parent']}, {node['script']}")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MeasureError(f"read {path}", f"{path}: {type(exc).__name__}: {exc}; whether this host's scaler feeds "
                                           "between its ticks is not known") from exc


def _row(ctx: Context, path: Path) -> Row:
    sign = _sign(path)
    evidence = (str(path), f"{sign.process}: {sign.state} at {ctx.when(sign.at)}")
    said = f"{sign.state}{f' ({sign.note})' if sign.note else ''}, written {ctx.when(sign.at)}"
    if sign.state == "off":
        return Row(ROW, SECTION, Status.NA, f"this scaler keeps no loop between its ticks: {said}", TARGET, evidence)
    age = (ctx.now - sign.loop).total_seconds()
    if age < -LATE_SECONDS:  # a board may read the file minutes after it took its own time, never this many
        raise MeasureError(f"read {path}", f"{path}: its loop is dated {ctx.when(sign.loop)}, in the future of "
                                           f"{ctx.when(ctx.now)}: a clock was wrong; the next loop writes it again")
    since = f"{ctx.when(sign.loop)} ({age / 60.0:.0f} min ago)"
    value = (f"a loop last ran {since}" if sign.ran else f"no loop is known to have run, awaited since {since}"
             ) + f"; the scaler's last word: {said}"
    if age > LATE_SECONDS:
        return Row(ROW, SECTION, Status.FAIL, value, TARGET, evidence,
                   action="a paid box that turns ready waits for the next tick, if ticks run at all: read the scaler's "
                          "log for its `feeder:` and FATAL lines, check that its timer is loaded, and bring it back")
    if not sign.ran:
        return Row(ROW, SECTION, Status.UNKNOWN, value, TARGET, evidence,
                   action=f"rerun {BOARD_COMMAND} once the scaler's first tick is over: with no loop the row fails "
                          f"{LATE_SECONDS // 60} min after that moment")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    ledger, _member = pool_ledger(ctx)  # one loop feeds every member's boxes: not filtered
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset, "
                                             "as is pool_member_ledger", "no target")]
    path = expand(ledger, ctx.home).with_name(SIGN_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path))
