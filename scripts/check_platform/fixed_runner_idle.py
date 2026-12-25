"""Section ``ci``: a permanent runner that GitHub shows online and idle at every reading beside a job it can take.

A runner's listener can hang after its worker crashed: its process lives, its service reads active, its connection to
GitHub stays open, and it never asks for a job again. On 2026-12-24 a full disk left one so for 3.5 hours while 17
checks of ``main`` waited for it. The pool's idle rows read the scaler's own boxes, and the runner watchdog looks for
offline runners, so nothing said so.

GitHub gives no "idle since", so ``ci_fixed_runner_idle`` reads it from the readings the CI scaler makes at every
tick and writes to its metrics file (``hcloud_ci_scaler_tick_metrics.fixed_beside``: each permanent runner online and
idle beside a queued job whose labels it covers, with the longest-waiting one). This module makes NO GitHub call, and
the scaler makes no more than before. A working runner takes a waiting job within seconds.

A FAIL is a strong sign of a hung listener, not a proof. The readings are samples, minutes apart: a runner that works
through short jobs between them reads idle every time. And a job its own matrix holds back (``max-parallel``) looks like
a waiting one. The listener's own log tells: it writes ``JobState: Online`` when it asks for a job again after a
``Worker finished``. The action therefore asks for that log, the one the listener holds open, before the restart.

* FAIL: a runner was read so at every reading for more than :data:`WAIT_LIMIT`, up to the newest one, beside a job
  that waited all that time;
* PASS: none was; a shorter episode is named;
* UNMEASURED: no reading in the last :data:`MAX_GAP`, or the installed scaler writes none;
* UNKNOWN: the file or a reading cannot be read;
* NA: neither ``check_platform.pool_served_ledger`` nor ``pool_member_ledger`` is declared, or no metrics file.

A tick that read nothing complete (fatal, blind) is skipped; a silence over :data:`MAX_GAP` ends a streak.
``gate_starvation_watch`` posts one room notice per episode from the same grading.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, expand, guarded, parse_instant
from check_platform.gate_starvation import tail
from check_platform.pool_idle_cause import METRICS_NAME, METRICS_VERSION
from check_platform.pool_queue_wait import pool_ledger
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "ci"
ROW = "ci_fixed_runner_idle"
WAIT_LIMIT: Final = timedelta(minutes=15)
#: Readings come 3 min apart (median) and at most 11 min on 2026-12-24, written up to 8 min after they were made.
MAX_GAP: Final = timedelta(minutes=30)
TARGET = (f"no permanent runner online and idle for more than {WAIT_LIMIT.total_seconds() / 60:.0f} min beside a "
          "queued job it can take")
#: The room notice cuts it at 182 characters: what decides about the restart comes first.
ACTION = ("on its machine, read the end of the `_diag/Runner_*.log` its listener holds open: it hangs only if no "
          "`JobState: Online` follows the last `Worker finished`. Then free the disk if `df -h /` is full and "
          "`systemctl restart` its `actions.runner.*` unit (macOS: `./svc.sh stop`, then `start`); waiting jobs start "
          "with no rerun. Else leave it: `max-parallel` holds the job back, or short jobs ran between two readings. If "
          "it hangs again, move its label to another runner")


@dataclass(frozen=True)
class Beside:
    """One permanent runner idle beside the longest-waiting job it can take."""

    runner: str
    member: str
    job: str
    run: int
    since: datetime


@dataclass(frozen=True)
class Reading:
    at: datetime
    beside: tuple[Beside, ...] | None  #: ``None``: a scaler that does not write ``fixed`` listed the runners

    def of(self, runner: str, member: str) -> Beside | None:
        return next((one for one in self.beside or () if (one.runner, one.member) == (runner, member)), None)


def _reading(node: object, member: str | None) -> Reading | None:
    """The fixed runners of one metrics row; ``None`` for a tick that listed nothing."""
    if not isinstance(node, dict) or node.get("v") != METRICS_VERSION:
        raise ValueError(f"expected a version-{METRICS_VERSION} row, got {str(node)[:200]}")
    listing = node.get("listing")
    if not isinstance(listing, dict):
        return None
    if "fixed" not in listing:
        return Reading(parse_instant(str(listing["at"])), None)
    if not isinstance(listing["fixed"], list):
        raise ValueError(f"listing 'fixed' must be a list, got {listing['fixed']!r}"[:300])
    found = [Beside(str(one["runner"]), str(one["member"]), str(one["name"]), int(one["run"]),
                    parse_instant(str(one["since"]))) for one in listing["fixed"]]
    return Reading(parse_instant(str(listing["at"])),
                   tuple(one for one in found if member in (None, one.member.lower())))


def read(path: Path, now: datetime, member: str | None) -> list[Reading]:
    """The readings of the file's end and of its rotated ``.1``, oldest first; a bad line raises naming its file.
    A row of a scaler that does not write ``fixed`` (a rollback) voids every reading before it: the state is not
    known any more, so nothing older may pass or fail the row."""
    readings: list[Reading] = []
    for part in (path.with_name(path.name + ".1"), path):
        for line in tail(part)[0] if part.exists() else []:
            try:
                reading = _reading(json.loads(line), member) if line.strip() else None
            except (ValueError, KeyError, TypeError) as exc:
                raise MeasureError(f"read {part}", f"{type(exc).__name__}: {exc}; line {line[:200]}") from exc
            if reading is not None and reading.at <= now:
                readings.append(reading)
    readings.sort(key=lambda reading: reading.at)
    unread = max((at for at, one in enumerate(readings) if one.beside is None), default=-1)
    return readings[unread + 1:]


def stuck_since(readings: Sequence[Reading], newest: Beside) -> datetime:
    """Since when ``newest``'s runner was read idle beside a job at every reading, and its present job waited."""
    start = readings[-1].at
    for reading in reversed(readings):
        if start - reading.at > MAX_GAP or reading.of(newest.runner, newest.member) is None:
            break
        start = reading.at
    return max(start, newest.since)


def _said(one: Beside, since: datetime, when: Callable[[datetime], str]) -> str:
    return (f"{one.runner}: idle since {when(since)} beside `{one.job[:60]}`, queued since {when(one.since)} "
            f"({one.member} run {one.run})")


def _row(path: Path, member: str | None, now: datetime, when: Callable[[datetime], str]) -> Row:
    evidence = (str(path),)
    if not path.exists():
        return Row(ROW, SECTION, Status.NA, f"no scaler tick metrics at {path}", TARGET, evidence)
    readings = read(path, now, member)
    if not readings or now - readings[-1].at > MAX_GAP:
        newest = f"the newest is of {when(readings[-1].at)}" if readings else "none names the permanent runners"
        return Row(ROW, SECTION, Status.UNMEASURED, f"no scaler reading in the last "
                   f"{MAX_GAP.total_seconds() / 60:.0f} min: {newest}", TARGET, evidence,
                   "install the pool scaler's newest snapshot when no reading names the permanent runners; otherwise "
                   "read the scaler's launchd log for FATAL and bring it back")
    last = readings[-1]
    held = [(one, stuck_since(readings, one)) for one in last.beside or ()]
    stuck = [(one, since) for one, since in held if last.at - since > WAIT_LIMIT]
    said = "; ".join(_said(one, since, when) for one, since in stuck or held)[:VALUE_CHARS]
    if stuck:
        return Row(ROW, SECTION, Status.FAIL, said, TARGET, evidence, ACTION)
    return Row(ROW, SECTION, Status.PASS, said or f"none at {when(last.at)}", TARGET, evidence)


def grade(source: tuple[str | None, str | None], now: datetime, home: Path,
          when: Callable[[datetime], str]) -> list[Row]:
    """The row from ``source`` (``pool_queue_wait.ledger_of``): the ledger the metrics file sits beside, and the one
    repository to grade (``None``: every member)."""
    ledger, member = source
    if ledger is None:
        return [Row(ROW, SECTION, Status.NA, "no pool scaler declared: check_platform.pool_served_ledger is unset, as "
                                             "is pool_member_ledger", "no target")]
    path = expand(ledger, home).with_name(METRICS_NAME)
    return guarded(ROW, SECTION, TARGET, lambda: _row(path, member, now, when))


def collect(ctx: Context) -> list[Row]:
    return grade(pool_ledger(ctx), ctx.now, ctx.home, ctx.when)
