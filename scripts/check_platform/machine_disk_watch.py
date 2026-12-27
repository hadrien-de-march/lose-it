"""The room warning of a CI machine that runs short of disk, from the hourly ``--archive-tick``.

A CI machine refuses jobs once its disk is nearly full (``linux_runners.disk_room``), and ``memory_free_disk/<machine>``
says so on a board nobody has to read. After each archive this tick reads the newest stored measure of every CI box
(nothing is measured here, no machine is called) and posts to the machine's ``owner``, in its ``owner_room`` when it has
one, else to ``actor_budgets.machines.notify_member``: the recipients and the refusals of ``machine_watch.poster``.

* Under ``actor_budgets.machines.ci_disk_alert_gib`` (default 5 GiB; 0: the watch is off) a machine is posted once, and
  once more when a later measure is at or above :data:`ROOM_AGAIN` times it. Between the two nothing is posted, so a
  disk that swings around the alarm does not post every hour.
* That a machine cannot be read (its newest measure is missing, failed, older than ``max_age_hours`` or without a free
  disk) is an episode of its own, posted when two ticks in a row find it so, and once more when it is read again. It
  neither opens nor ends one of the first kind.
* A machine whose measure is missing, failed or too old is left to ``machine_watch`` where that watch posts it: its
  state, written just before in the same archive tick, then holds the machine as unreadable. It does not where the
  machine was posted as not used, or its use is not graded (``paused``): then it is posted here.

``machine-disk-watch.json`` in the board's state directory maps each open row to the state it was posted as. A watch
that is off removes its own file: nobody saw how its episodes ended, and an old one would silence the next alarm. A
failed post is not recorded (the next tick retries it) and the tick exits 1 naming the machine; a refused config or an
unreadable state file exits 2 before any post. A tick another tick holds the lock of defers with 75.

Guard tests: tests/test_check_platform/test_check_platform_machine_disk_watch.py
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Final

from check_platform.context import guarded
from check_platform.machine_config import KEY
from check_platform.machine_readings import CI, CONFIG_NAME, Inputs, Machines, Reading, absent, load_config, read
from check_platform.machine_use import USE_ROW
from check_platform.machine_watch import (
    LINE_CHARS,
    SCHEMA,
    Poster,
    Recipient,
    load_told,
    poster,
    recipient_of,
    tick,
)
from check_platform.machine_watch import STATE_NAME as USE_STATE_NAME
from check_platform.memory_free import SECTION, free_gib
from check_platform.programme_ping import PingError, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.rows import Row, Status
from check_platform.watch_state import forget, under_lock

STATE_NAME: Final = "machine-disk-watch.json"
LOCK_NAME: Final = "machine-disk-watch.lock"
WATCH: Final = "machine disk watch"
DISK_ROW: Final = "ci_disk/"
READ_ROW: Final = "ci_disk_read/"
#: UNVALIDATED: the share of the alarm a machine must have again before the all-clear.
ROOM_AGAIN: Final = 1.2
#: By the row's state: the mark and the headline.
HEADLINES: Final = {
    Status.FAIL: ("\N{LARGE RED CIRCLE}", "is short of disk"),
    Status.UNKNOWN: ("\N{LARGE ORANGE CIRCLE}", "has no reading of its free disk"),
    Status.PASS: ("\N{WHITE HEAVY CHECK MARK}", "has room again"),
}


def _machine_of(row_id: str) -> str:
    return row_id.partition("/")[2]


def message(row: Row) -> str:
    """The post: the state, the reading, and what to do unless the machine has room again."""
    mark, what = HEADLINES[row.status]
    if row.status is Status.PASS and row.id.startswith(READ_ROW):
        what = "is read again"
    parts = [f"{mark} CI disk: {_machine_of(row.id)} {what}.", f"Reading: {row.value}"[:LINE_CHARS]]
    return "\n\n".join([*parts, f"Do now: {row.action}"[:LINE_CHARS]] if row.action else parts)


def read_row(reading: Reading, use_told: Mapping[str, str]) -> Row:
    """Whether the newest stored measure tells the free disk; UNMEASURED where the use watch posts that it does not."""
    rid, target = READ_ROW + reading.name, "a free disk in the newest measure"
    if reading.problem:
        elsewhere = use_told.get(USE_ROW + reading.name) in ("", Status.UNKNOWN.value)
        return Row(rid, SECTION, Status.UNMEASURED if elsewhere else Status.UNKNOWN, reading.problem, target, (),
                   f"run `{reading.record}` and fix it")
    return Row(rid, SECTION, Status.PASS, f"{free_gib(reading):.1f} GiB free", target)


def disk_row(reading: Reading, alert_gib: float) -> Row:
    """The free disk of a CI machine that was read, against the alarm."""
    rid, target = DISK_ROW + reading.name, f"at least {alert_gib:g} GiB free (`{KEY}.ci_disk_alert_gib`)"
    free = free_gib(reading)
    if free >= alert_gib * ROOM_AGAIN:
        return Row(rid, SECTION, Status.PASS, f"{free:.1f} GiB free, {target}", target)
    action = "find what fills it (its disk janitor's log, `docker system df`) and free it before it refuses jobs"
    if free >= alert_gib:
        return Row(rid, SECTION, Status.WARN, f"{free:.1f} GiB free, {target}", target, (), action)
    return Row(rid, SECTION, Status.FAIL, f"{free:.1f} GiB free, under the {alert_gib:g} GiB alarm", target, (), action)


def _rows_of(reading: Reading, alert_gib: float, use_told: Mapping[str, str]) -> list[Row]:
    (seen,) = guarded(READ_ROW + reading.name, SECTION, "free disk", partial(read_row, reading, use_told))
    if seen.status is not Status.PASS:  # an open alarm stays open: a row that is gone would leave the state
        return [seen, replace(seen, id=DISK_ROW + reading.name, status=Status.UNMEASURED)]
    return [seen, *guarded(DISK_ROW + reading.name, SECTION, "free disk", partial(disk_row, reading, alert_gib))]


def watched_rows(machines: Machines, use_told: Mapping[str, str]) -> list[Row]:
    """Two rows for every CI machine: whether it was read, and its free disk."""
    return [row for reading in machines.readings if reading.kind == CI
            for row in _rows_of(reading, machines.config.ci_disk_alert_gib, use_told)]


def _graded(path: Path) -> dict[str, str]:
    """The rows of the last tick and their states, by the state file ``load_told`` has accepted."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    rows = raw.get("rows") if isinstance(raw, dict) else None
    return {str(row_id): str(state) for row_id, state in rows.items()} if isinstance(rows, dict) else {}


def _told(path: Path) -> dict[str, str]:
    """What this watch holds open. One row of a machine once held both episodes: an unreadable one it still holds,
    posted or waiting for its second tick, moves to the row that has it now, so it is neither posted twice nor late, and
    its end is no "has room again". The mark that waits also stands for a shortage whose post failed: it moves only out
    of a state whose one row for the machine reads UNKNOWN."""
    told = load_told(path)
    graded = _graded(path) if told else {}
    for row_id, state in [(row_id, state) for row_id, state in told.items() if row_id.startswith(DISK_ROW)]:
        read_as = READ_ROW + _machine_of(row_id)
        first_miss = not state and read_as not in graded and graded.get(row_id) == Status.UNKNOWN.value
        if state == Status.UNKNOWN.value or first_miss:
            told.setdefault(read_as, told.pop(row_id))
    return told


def _use_told(path: Path) -> dict[str, str]:
    """What the use watch holds open. A damaged file is said, and then no machine is left to that watch: it posts
    nothing either while its state cannot be read."""
    try:
        return load_told(path)
    except PingError as exc:
        print(f"machine disk watch: every CI machine that cannot be read is posted here: {exc}", file=sys.stderr)
        return {}


def tell_recovered(rows: Sequence[Row], told: Mapping[str, str], post: Poster,
                   member_of: Callable[[str], Recipient]) -> tuple[dict[str, str], list[str], list[str]]:
    """Post each posted row that reads PASS. (what stays open because its post failed, the rows posted, the failures)"""
    kept: dict[str, str] = {}
    sent: list[str] = []
    failures: list[str] = []
    for row in rows:
        if row.status is not Status.PASS or not told.get(row.id):
            continue
        try:
            post(member_of(row.id), message(row))
        except PingError as exc:
            kept[row.id] = told[row.id]
            failures.append(f"{row.id}: {exc}")
        else:
            sent.append(row.id)
    return kept, sent, failures


def _locked(path: Path, inputs: Inputs, post: Poster) -> int:
    told = _told(path)
    machines = read(inputs)
    rows, recipient = watched_rows(machines, _use_told(path.with_name(USE_STATE_NAME))), recipient_of(machines, "")

    def member_of(row_id: str) -> Recipient:
        return recipient(_machine_of(row_id))

    unsaid, cleared, failures = tell_recovered(rows, told, post, member_of)
    kept, sent, failed = tick(rows, told, post, member_of, message)
    write_state(path, {"schema": SCHEMA, "measured_at": inputs.now.isoformat(), "told": {**kept, **unsaid},
                       "rows": {row.id: row.status.value for row in rows}})
    for line in (*(f"machine disk watch notified: {row_id}, all clear" for row_id in cleared),
                 *(f"machine disk watch notified: {row_id}" for row_id in sent),
                 *(f"machine disk watch FAILED: {item}" for item in (*failures, *failed))):
        print(line, file=sys.stderr)
    return 1 if failures or failed else 0


def _off(state_dir: Path) -> int:
    return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)


def board_tick(state_dir: Path, inputs: Inputs, listeners: Sequence[RoomListener]) -> int:
    """The archive tick's watch: off (0) with no measured machine, member, alarm or room, else one tick."""
    path = inputs.repo_root / CONFIG_NAME
    try:
        if absent(path):
            return _off(state_dir)
        config = load_config(path)[0]
        if not config.notify_member or not config.ci_disk_alert_gib:
            return _off(state_dir)
        if not listeners:
            print("machine disk watch off: no check_platform.room_listeners entry names a room to post in",
                  file=sys.stderr)
            return _off(state_dir)
        work = partial(_locked, inputs=inputs, post=poster(config, listeners))
        return under_lock(state_dir / STATE_NAME, LOCK_NAME, WATCH, work)
    except Exception as exc:  # the archive is done: name the failure and exit non-zero, no traceback
        print(f"machine disk watch FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
