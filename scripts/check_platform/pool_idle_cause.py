"""Section ``ci``: why the pool's boxes sit idle, and how often a scaler tick dies (hstack#5753).

A consumer's retro (finding F42, cited in hstack#5753) measured runners idle beside a queue, ~80 % of it boxes up
and waiting for their JIT config, and ~3 fatal scaler ticks an hour where one box's mint error ended the tick for
every box. The scaler now appends one row per tick to ``hcloud-ci-scaler.tick-metrics.jsonl``
(``hcloud_ci_scaler_tick_metrics.py``), next to its served ledger: the tick's outcome and its idle boxes by cause.
This row integrates them:

* idle runner-hours per hour, by cause: each row's idle counts held until the next row (at most ``MAX_GAP``, so a
  stopped scaler is not read as idle boxes), a fatal row carrying the previous reading over;
* fatal ticks per hour, and the box failures the ticks recorded and survived.

Both over the last hour and the last 24 hours (over the span the file covers, when shorter, said so).

* WARN: a fatal tick in the last hour (the value names its reason);
* PASS: none (the idle split is a measurement with no ruled target: it is reported, not graded);
* NA: no ``check_platform.pool_served_ledger`` is declared, or no metrics file sits beside it;
* UNKNOWN: a file or a row cannot be read (the row names it);
* UNMEASURED: the newest row is over ``STALE_SECONDS`` old, so the scaler is not ticking.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_pool_idle_cause"
#: The scaler's file name, schema version, causes and outcomes (``hcloud_ci_scaler_tick_metrics``; a test pins them).
METRICS_NAME = "hcloud-ci-scaler.tick-metrics.jsonl"
METRICS_VERSION = 1
CAUSES = ("waiting_for_config", "no_job", "other")
OUTCOMES = ("clean", "box_failures", "fatal", "blind")
RECENT = timedelta(hours=1)
WINDOW = timedelta(hours=24)
#: A gap between two rows longer than this is the scaler not ticking: its boxes are not counted idle past it.
MAX_GAP = timedelta(minutes=10)
STALE_SECONDS = 1800
TARGET = ("no scaler tick dies for one box's failure (no fatal tick in the last hour); idle runner-hours per hour "
          "measured by cause: waiting for config, no job, other (hstack#5753, a consumer's retro F42)")


@dataclass(frozen=True)
class Tick:
    """One metrics row, as far as this row reads it."""

    at: datetime
    outcome: str
    fatal: str | None
    box_failures: int
    idle: dict[str, int] | None


def _tick(node: object) -> Tick:
    if not isinstance(node, dict) or node.get("v") != METRICS_VERSION:
        raise ValueError(f"expected a version-{METRICS_VERSION} row, got {str(node)[:200]}")
    idle = node["idle"]
    if idle is not None and (not isinstance(idle, dict) or set(idle) != set(CAUSES)
                             or not all(isinstance(idle[c], int) and not isinstance(idle[c], bool) for c in CAUSES)):
        raise ValueError(f"idle must be null or carry the integer counts {list(CAUSES)}, got {idle!r}"[:300])
    failures = node["box_failures"]
    if isinstance(failures, bool) or not isinstance(failures, int):
        raise ValueError(f"box_failures must be an integer, got {failures!r}")
    fatal, outcome = node["fatal"], node["outcome"]
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown tick outcome {outcome!r} (known {list(OUTCOMES)})"[:300])
    return Tick(parse_instant(str(node["at"])), str(outcome), None if fatal is None else str(fatal),
                failures, None if idle is None else {cause: int(idle[cause]) for cause in CAUSES})


def read_ticks(path: Path) -> list[Tick]:
    """Every row of ``path`` and of its rotated ``.1``, oldest first; an unreadable line raises naming its
    file and line number, whatever is wrong with it."""
    ticks: list[Tick] = []
    for part in (path.with_name(path.name + ".1"), path):
        if not part.exists():
            continue
        try:
            rows = part.read_bytes().splitlines()
        except OSError as exc:
            raise MeasureError(f"read {part}", f"{type(exc).__name__}: {exc}") from exc
        for number, row in enumerate(rows, start=1):
            if not row.strip():
                continue
            try:
                ticks.append(_tick(json.loads(row.decode("utf-8"))))
            except (ValueError, KeyError, TypeError) as exc:
                raise MeasureError(f"read {part}:{number}", f"{type(exc).__name__}: {exc}") from exc
    return sorted(ticks, key=lambda tick: tick.at)


@dataclass(frozen=True)
class Window:
    """One window's integration: hours covered, idle runner-hours by cause, fatal ticks and their last reason."""

    hours: float
    idle: dict[str, float]
    fatal: int
    box_failures: int
    last_fatal: str | None


def integrate(ticks: Sequence[Tick], *, start: datetime, now: datetime) -> Window:
    """Idle runner-hours by cause between ``start`` and ``now``, each row's counts held until the next row (at most
    ``MAX_GAP``), a row with no reading carrying the previous one only across no gap longer than that; and the fatal
    ticks inside the window."""
    idle = dict.fromkeys(CAUSES, 0.0)
    held: dict[str, int] | None = None
    for index, tick in enumerate(ticks):
        if index and tick.at - ticks[index - 1].at > MAX_GAP:  # the scaler stopped: nothing carries across it
            held = None
        held = tick.idle if tick.idle is not None else held
        until = ticks[index + 1].at if index + 1 < len(ticks) else now
        begin, end = max(tick.at, start), min(until, tick.at + MAX_GAP, now)
        if held is None or end <= begin:
            continue
        for cause in CAUSES:
            idle[cause] += held[cause] * (end - begin).total_seconds() / 3600.0
    inside = [tick for tick in ticks if start <= tick.at <= now]
    fatal = [tick for tick in inside if tick.outcome == "fatal"]
    first = ticks[0].at if ticks else now
    hours = max((now - max(start, first)).total_seconds() / 3600.0, 0.0)
    return Window(hours, idle, len(fatal), sum(tick.box_failures for tick in inside),
                  fatal[-1].fatal if fatal else None)


def describe(window: Window, label: str) -> str:
    """``label``: idle runner-hours per hour by cause, fatal ticks per hour, box failures; over the covered span."""
    if window.hours <= 0:
        return f"{label}: no tick recorded"
    rate = {cause: window.idle[cause] / window.hours for cause in CAUSES}
    total = sum(rate.values())
    return (f"{label} ({window.hours:.1f} h covered): idle {total:.2f} runner-h/h (waiting for config "
            f"{rate['waiting_for_config']:.2f}, no job {rate['no_job']:.2f}, other {rate['other']:.2f}), "
            f"{window.fatal / window.hours:.1f} fatal tick(s)/h ({window.fatal}), {window.box_failures} box "
            f"failure(s) survived")


def _row(ctx: Context, path: Path) -> Row:
    evidence = (str(path),)
    if not path.exists() and not path.with_name(path.name + ".1").exists():
        return Row(ROW, SECTION, Status.NA, f"no scaler tick metrics at {path}: no pool scaler on this host has "
                                            "written them (hstack#5753)", TARGET, evidence)
    ticks = read_ticks(path)
    if not ticks:
        return Row(ROW, SECTION, Status.UNMEASURED, f"{path} holds no tick row", TARGET, evidence)
    recent = integrate(ticks, start=ctx.now - RECENT, now=ctx.now)
    day = integrate(ticks, start=ctx.now - WINDOW, now=ctx.now)
    value = f"{describe(recent, 'last 1 h')}; {describe(day, 'last 24 h')}"[:VALUE_CHARS]
    age = (ctx.now - ticks[-1].at).total_seconds()
    if age > STALE_SECONDS:
        return Row(ROW, SECTION, Status.UNMEASURED, f"newest tick {ctx.when(ticks[-1].at)} ({age / 60.0:.0f} min "
                                                    f"ago); {value}"[:VALUE_CHARS], TARGET, evidence,
                   action="the scaler stopped ticking or stopped writing its metrics: read its launchd log for FATAL")
    if recent.fatal:
        warned = f"{value}; last fatal: {recent.last_fatal}"[:VALUE_CHARS]
        return Row(ROW, SECTION, Status.WARN, warned, TARGET, evidence,
                   action="read the scaler log's FATAL line for that tick: a failure common to every box (credentials, "
                          "quota, GitHub failing every mint) or a state-file failure; one box's failure is a BOX "
                          "FAILURE line and never fatal")
    return Row(ROW, SECTION, Status.PASS, value, TARGET, evidence)


def collect(ctx: Context) -> list[Row]:
    ledger = ctx.board.pool_served_ledger
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset",
                    "no target")]
    path = expand(ledger, ctx.home).with_name(METRICS_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx, path))
