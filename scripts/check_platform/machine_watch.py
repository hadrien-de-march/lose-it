"""The room notification of a machine under its declared use, from the hourly ``--archive-tick``.

Ported from a consumer's reference implementation (the reference-port programme, row a33): a board nobody reads tells
nobody that a paid machine sat idle. After each archive this tick grades the same rows as the board
(``machine_use.use_rows``, so the notification and the board can never disagree) and posts through the first
``check_platform.room_listeners`` entry, to the machine's ``owner``, else to ``actor_budgets.machines.notify_member``.
An owner with an ``owner_room`` is told in that room instead, through the ``room_listeners`` entry that names it.

One message per episode, never one per reading:

* An episode opens when a row reads FAIL or UNKNOWN, and ends when it reads PASS or NA. A FAIL is posted at once (its
  row already waited for ``under_minutes``); an UNKNOWN only when the next tick still cannot read the machine.
* An episode posted as unreadable is posted once more if the row then reads FAIL: that is another problem. One posted
  as FAIL is never posted again, whatever it reads until it ends. A WARN ends an unreadable episode (the machine was
  read), not a FAIL one (it is still under its share). UNMEASURED changes nothing.
* ``machines_undeclared_use`` is one row: a box added while its episode is open is on the board, not posted.

``machine-use-watch.json`` in the board's state directory maps each open row to the state it was posted as (``""``:
not posted yet). The memory rows are the board's only; the free disk of a CI box has its own
watch, ``machine_disk_watch.py``.

A room no entry names, or an owner its room does not know, is a refused config: a message is never sent to a room its
owner does not read. The room's members are asked once per tick, only where an ``owner_room`` is declared.

A failed post is not recorded (the next tick retries it) and the tick exits 1 naming the row; a refused config or an
unreadable state file exits 2 before any post. Without ``notify_member`` the watch is off; without a
``room_listeners`` entry it says so on stderr. Either way it removes its state file, so that an episode left open does
not silence the next one, here or in ``machine_disk_watch.py``, which reads that file. A tick
another tick holds the lock of defers with exit 75.
"""

from __future__ import annotations

import fcntl
import json
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import NamedTuple

from check_platform.machine_config import KEY, MachinesConfig
from check_platform.machine_readings import CONFIG_NAME, Inputs, Machines, absent, load_config, read
from check_platform.machine_use import USE_ROW, use_rows
from check_platform.programme_ping import (
    EXIT_DEFERRED,
    POST_TIMEOUT_SECONDS,
    PingError,
    room_poster,
    write_state,
)
from check_platform.room_listener_config import RoomListener
from check_platform.rows import Row, Status

STATE_NAME = "machine-use-watch.json"
LOCK_NAME = "machine-use-watch.lock"
WATCH = "machine watch"
SCHEMA = 1
LINE_CHARS = 190  #: the room's readability lint refuses a line over 200 characters
SCHEMA_STATES = ("", Status.UNKNOWN.value, Status.FAIL.value)  #: what an open row may have been posted as
WRONG = (Status.DANGER, Status.FAIL)
CLEARED = (Status.PASS, Status.NA)


class Recipient(NamedTuple):
    """Who is told; ``room`` is ``""`` for the first listener's."""

    member: str
    room: str = ""


Poster = Callable[[Recipient, str], None]


def message(row: Row) -> str:
    """The notification: the state, the readings, what to do, one paragraph each and one point per line."""
    mark = "\N{LARGE ORANGE CIRCLE}" if row.status is Status.UNKNOWN else "\N{LARGE RED CIRCLE}"
    what = "cannot be read" if row.status is Status.UNKNOWN else "is not used as declared"
    if not row.id.startswith(USE_ROW):
        what = "names paid boxes nobody declares" if row.status is not Status.UNKNOWN else what
    readings = "\n".join(f"Reading: {part}"[:LINE_CHARS] for part in row.value.split("; "))
    actions = "\n".join(f"Do now: {part}"[:LINE_CHARS] for part in row.action.split("; "))
    return f"{mark} Machine use: {row.id} {what}.\n\n{readings}\n\n{actions}"


def load_told(path: Path) -> dict[str, str]:
    """What each open row was posted as; no file yet is empty, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return {}
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
        told = raw["told"] if isinstance(raw, dict) else None
        if not isinstance(told, dict) or not all(state in SCHEMA_STATES for state in told.values()):
            raise ValueError("`told` must map row ids to '', 'UNKNOWN' or 'FAIL'")
        return {str(row_id): str(state) for row_id, state in told.items()}
    except (OSError, KeyError, ValueError) as exc:
        raise PingError(f"{path}: unreadable machine watch state ({exc}); repair it by hand, or delete it to post "
                        "every open row once more") from exc


def _ended(row: Row, told_as: str) -> bool:
    return row.status in CLEARED or (row.status is Status.WARN and told_as != Status.FAIL.value)


def _due(row: Row, told: Mapping[str, str]) -> str:
    """The state to post the row as now, else ``""``."""
    if row.status in WRONG:
        return "" if told.get(row.id) == Status.FAIL.value else Status.FAIL.value
    return Status.UNKNOWN.value if row.status is Status.UNKNOWN and told.get(row.id) == "" else ""


def tick(rows: Sequence[Row], told: Mapping[str, str], post: Poster, member_of: Callable[[str], Recipient],
         text_of: Callable[[Row], str] = message) -> tuple[dict[str, str], list[str], list[str]]:
    """(the new ``told`` map, the rows posted, the failed posts). A row that is gone leaves the map. Shared with
    ``machine_disk_watch.py``, which has its own ``text_of``."""
    kept = {row.id: told[row.id] for row in rows if row.id in told and not _ended(row, told[row.id])}
    sent: list[str] = []
    failures: list[str] = []
    for row in rows:
        due = _due(row, kept)
        if row.status in (*WRONG, Status.UNKNOWN):
            kept.setdefault(row.id, "")
        if not due:
            continue
        try:
            post(member_of(row.id), text_of(row))
        except PingError as exc:
            failures.append(f"{row.id}: {exc}")
            continue
        kept[row.id] = due
        sent.append(row.id)
    return kept, sent, failures


def recipient_of(machines: Machines, prefix: str = USE_ROW) -> Callable[[str], Recipient]:
    """Who is told of a row named ``<prefix><machine>``."""
    def of(row_id: str) -> Recipient:
        machine = machines.config.of(row_id.removeprefix(prefix))
        return Recipient(machine.owner or machines.config.notify_member, machine.owner_room)
    return of


def member_names(listener: RoomListener, program: str = "hstack") -> set[str]:
    """The members of the listener's room; a :class:`PingError` when the hub does not list them."""
    argv = [program, "room", "members", listener.room, "--hub", listener.hub]
    try:
        done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=POST_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PingError(f"the members of room {listener.room} could not be read: {type(exc).__name__}: {exc}") from exc
    if done.returncode:
        raise PingError(f"the members of room {listener.room} could not be read: exit {done.returncode}: "
                        f"{(done.stderr or done.stdout).strip()}")
    return {line.split()[0] for line in done.stdout.splitlines() if line.strip()}


def poster(config: MachinesConfig, listeners: Sequence[RoomListener]) -> Poster:
    """Posts each message in its recipient's room; a :class:`PingError` for an unknown room or owner."""
    rooms = {listener.room: listener for listener in reversed(listeners)}
    posts = {"": room_poster(listeners[0])}
    members: dict[str, set[str]] = {}
    for name, machine in config.hosts.items():
        room, where = machine.owner_room, f"`{KEY}.hosts.{name}"
        if not room:
            continue
        if room not in rooms:
            raise PingError(f"{where}.owner_room` is {room!r}, which no `check_platform.room_listeners` entry names; "
                            f"named: {', '.join(rooms)}")
        if room not in members:
            members[room], posts[room] = member_names(rooms[room]), room_poster(rooms[room])
        if machine.owner not in members[room]:
            raise PingError(f"{where}.owner` is {machine.owner!r}, no member of room {room}; its members: "
                            f"{', '.join(sorted(members[room])) or 'none'}")
    return lambda to, text: posts[to.room](to.member, text)


def _locked(path: Path, inputs: Inputs, post: Poster) -> int:
    told = load_told(path)
    machines = read(inputs)
    rows = use_rows(machines, inputs.now)
    kept, sent, failures = tick(rows, told, post, recipient_of(machines))
    write_state(path, {"schema": SCHEMA, "measured_at": inputs.now.isoformat(), "told": kept,
                       "rows": {row.id: row.status.value for row in rows}})
    for line in (*(f"machine watch notified: {row_id}" for row_id in sent),
                 *(f"machine watch FAILED: {item}" for item in failures)):
        print(line, file=sys.stderr)
    return 1 if failures else 0


def under_lock(path: Path, lock_name: str, watch: str, work: Callable[[Path], int]) -> int:
    """``work`` on a watch's state file while this tick holds the watch's lock; 75 when another tick holds it. Shared
    with ``machine_disk_watch.py``, like :func:`forget`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(lock_name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"{watch} deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return work(path)


def forget(path: Path, lock_name: str, watch: str) -> int:
    """What a watch that is off does with its state: nobody sees how its open episodes end, and an old one would
    silence the next. Each watch removes its own file only."""
    def remove(state: Path) -> int:
        state.unlink(missing_ok=True)
        print(f"{watch} off: {state} removed, so an episode left open does not silence the next one", file=sys.stderr)
        return 0
    return under_lock(path, lock_name, watch, remove) if path.exists() else 0


def board_tick(state_dir: Path, inputs: Inputs, listeners: Sequence[RoomListener]) -> int:
    """The archive tick's watch: off (0) with no measured machine, member or room, else one tick."""
    path = inputs.repo_root / CONFIG_NAME
    try:
        config = MachinesConfig() if absent(path) else load_config(path)[0]
        if not config.notify_member:
            return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
        if not listeners:
            print("machine watch off: no check_platform.room_listeners entry names a room to post in",
                  file=sys.stderr)
            return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
        work = partial(_locked, inputs=inputs, post=poster(config, listeners))
        return under_lock(state_dir / STATE_NAME, LOCK_NAME, WATCH, work)
    except Exception as exc:  # noqa: BLE001 - the archive is done: name the failure and exit non-zero, no traceback
        print(f"machine watch FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
