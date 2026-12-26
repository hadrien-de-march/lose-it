"""The room warning of a CI machine that runs short of disk, from the hourly ``--archive-tick``.

A CI machine refuses jobs once its disk is nearly full (``linux_runners.disk_room``), and ``memory_free_disk/<machine>``
says so on a board nobody has to read. After each archive this tick reads the newest stored measure of every CI box
(nothing is measured here, no machine is called) and posts to the machine's ``owner``, in its ``owner_room`` when it has
one, else to ``actor_budgets.machines.notify_member``: the recipients and the refusals of ``machine_watch.poster``.

* Under ``actor_budgets.machines.ci_disk_alert_gib`` (default 5 GiB; 0: the watch is off) a machine is posted once, and
  once more when a later measure is at or above :data:`ROOM_AGAIN` times it. Between the two nothing is posted, so a
  disk that swings around the alarm does not post every hour.
* A machine whose newest measure is missing, failed or older than ``max_age_hours`` changes nothing here:
  ``machine_watch`` posts it. A fresh measure that holds no free disk is posted when two ticks in a row find it so.

``machine-disk-watch.json`` in the board's state directory maps each open machine to the state it was posted as. A
failed post is not recorded (the next tick retries it) and the tick exits 1 naming the machine; a refused config or an
unreadable state file exits 2 before any post. A tick another tick holds the lock of defers with 75.

Guard tests: tests/test_check_platform_machine_disk_watch.py
"""

from __future__ import annotations

import fcntl
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Final

from check_platform.context import guarded
from check_platform.machine_config import KEY
from check_platform.machine_readings import CI, CONFIG_NAME, Inputs, Machines, Reading, absent, load_config, read
from check_platform.machine_watch import LINE_CHARS, SCHEMA, Poster, Recipient, load_told, poster, recipient_of, tick
from check_platform.memory_free import SECTION, free_gib
from check_platform.programme_ping import EXIT_DEFERRED, PingError, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.rows import Row, Status

STATE_NAME: Final = "machine-disk-watch.json"
LOCK_NAME: Final = "machine-disk-watch.lock"
DISK_ROW: Final = "ci_disk/"
#: UNVALIDATED: the share of the alarm a machine must have again before the all-clear.
ROOM_AGAIN: Final = 1.2
#: By the row's state: the mark and the headline.
HEADLINES: Final = {
    Status.FAIL: ("\N{LARGE RED CIRCLE}", "is short of disk"),
    Status.UNKNOWN: ("\N{LARGE ORANGE CIRCLE}", "has no reading of its free disk"),
    Status.PASS: ("\N{WHITE HEAVY CHECK MARK}", "has room again"),
}


def message(row: Row) -> str:
    """The post: the state, the reading, and what to do unless the machine has room again."""
    mark, what = HEADLINES[row.status]
    parts = [f"{mark} CI disk: {row.id.removeprefix(DISK_ROW)} {what}.", f"Reading: {row.value}"[:LINE_CHARS]]
    return "\n\n".join([*parts, f"Do now: {row.action}"[:LINE_CHARS]] if row.action else parts)


def disk_row(reading: Reading, alert_gib: float) -> Row:
    """One CI machine's newest stored measure against the alarm."""
    rid, target = DISK_ROW + reading.name, f"at least {alert_gib:g} GiB free (`{KEY}.ci_disk_alert_gib`)"
    if reading.problem:
        return Row(rid, SECTION, Status.UNMEASURED, reading.problem, target, (),
                   f"run `{reading.record}` and fix it")
    free = free_gib(reading)
    if free >= alert_gib * ROOM_AGAIN:
        return Row(rid, SECTION, Status.PASS, f"{free:.1f} GiB free, {target}", target)
    action = "find what fills it (its disk janitor's log, `docker system df`) and free it before it refuses jobs"
    if free >= alert_gib:
        return Row(rid, SECTION, Status.WARN, f"{free:.1f} GiB free, {target}", target, (), action)
    return Row(rid, SECTION, Status.FAIL, f"{free:.1f} GiB free, under the {alert_gib:g} GiB alarm", target, (), action)


def disk_rows(machines: Machines) -> list[Row]:
    """The row of every CI machine; a measure without a free disk is an UNKNOWN row, never a missing one."""
    alert = machines.config.ci_disk_alert_gib
    return [row for reading in machines.readings if reading.kind == CI
            for row in guarded(DISK_ROW + reading.name, SECTION, "free disk", partial(disk_row, reading, alert))]


def tell_recovered(rows: Sequence[Row], told: Mapping[str, str], post: Poster,
                   member_of: Callable[[str], Recipient]) -> tuple[dict[str, str], list[str]]:
    """Post each posted machine that reads PASS. (what stays open because its post failed, the failures)"""
    kept: dict[str, str] = {}
    failures: list[str] = []
    for row in rows:
        if row.status is not Status.PASS or not told.get(row.id):
            continue
        try:
            post(member_of(row.id), message(row))
        except PingError as exc:
            kept[row.id] = told[row.id]
            failures.append(f"{row.id}: {exc}")
    return kept, failures


def _locked(path: Path, inputs: Inputs, post: Poster) -> int:
    told = load_told(path)
    machines = read(inputs)
    rows, member_of = disk_rows(machines), recipient_of(machines, DISK_ROW)
    unsaid, failures = tell_recovered(rows, told, post, member_of)
    kept, sent, failed = tick(rows, told, post, member_of, message)
    write_state(path, {"schema": SCHEMA, "measured_at": inputs.now.isoformat(), "told": {**kept, **unsaid},
                       "rows": {row.id: row.status.value for row in rows}})
    for line in (*(f"machine disk watch notified: {row_id}" for row_id in sent),
                 *(f"machine disk watch FAILED: {item}" for item in (*failures, *failed))):
        print(line, file=sys.stderr)
    return 1 if failures or failed else 0


def _tick_locked(state_dir: Path, inputs: Inputs, post: Poster) -> int:
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("machine disk watch deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return _locked(state_dir / STATE_NAME, inputs, post)


def board_tick(state_dir: Path, inputs: Inputs, listeners: Sequence[RoomListener]) -> int:
    """The archive tick's watch: off (0) with no measured machine, member, alarm or room, else one tick."""
    path = inputs.repo_root / CONFIG_NAME
    try:
        if absent(path):
            return 0
        config = load_config(path)[0]
        if not config.notify_member or not config.ci_disk_alert_gib:
            return 0
        if not listeners:
            print("machine disk watch off: no check_platform.room_listeners entry names a room to post in",
                  file=sys.stderr)
            return 0
        return _tick_locked(state_dir, inputs, poster(config, listeners))
    except Exception as exc:  # noqa: BLE001 - the archive is done: name the failure and exit non-zero, no traceback
        print(f"machine disk watch FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
