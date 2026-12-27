"""One room notification per CI starvation episode, from the hourly ``--archive-tick`` (qtp-reference-2026-12, a31).

``ci_pr_gate_wait`` and ``ci_box_busy_ratio`` (``gate_starvation.py``) FAIL on a live episode, but a board nobody reads
told nobody for half a day. After each archive this tick grades the same two rows, ``ci_fixed_runner_idle``
(``fixed_runner_idle.py``) and ``ci_pool_full_disk`` (``pool_full_disk.py``),
with the board's own ``grade`` functions, so the notification and the board can never
disagree, and posts ONE message to ``check_platform.gate_starvation.notify_member``
through the first ``room_listeners`` entry, the programme-stall ping's own poster.

An EPISODE is a row's span of FAIL ticks. ``gate-starvation.json`` in the board's state directory remembers the rows
whose episode was notified (``open``): a FAIL row not in it is posted and recorded; a row still FAIL is never posted
again, however many board runs read it; a row read PASS leaves ``open``, so its next episode notifies again. The
disk row also leaves it on the WARN that follows a stop (``pool_full_disk.stop_ended``): its boxes stay in view for
an hour, and a second stop within it is a new episode. So is one that began after a tick without any stop that no
watch saw (``pool_full_disk.last_without_stop``). A row read UNKNOWN, UNMEASURED or NA changes nothing: an
unreadable log is neither the end of an episode nor a new one.

Nothing is swallowed: a failed post is not recorded (the next tick retries it) and the tick exits 1 naming the row; an
UNKNOWN row exits 2 naming its cause; an unreadable state file stops the tick before any post (emptying it would
re-notify every open episode). Without ``notify_member`` the watch is off, and, said on stderr, without a
``room_listeners`` entry. A tick that finds it off removes the state file, so an episode left open does not silence the
next one: a row still FAIL when the watch is on again is posted once more. A tick another tick holds the lock of defers
with exit 75.
"""

from __future__ import annotations

import fcntl
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path

from check_platform import fixed_runner_idle, pool_full_disk
from check_platform.context import parse_instant
from check_platform.gate_starvation import BUSY_ROW, GATE_ROW, grade
from check_platform.gate_starvation_config import GateStarvation
from check_platform.programme_ping import EXIT_DEFERRED, PingError, room_poster, write_state
from check_platform.room_listener_config import RoomListener
from check_platform.rows import Row, Status
from check_platform.watch_state import forget

STATE_NAME = "gate-starvation.json"
LOCK_NAME = "gate-starvation.lock"
WATCH = "gate starvation watch"
SCHEMA = 1
LINE_CHARS = 190  #: the room's readability lint refuses a line over 200 characters
WHAT = {
    GATE_ROW: "A PR gate kind has no runner or box serving its queued jobs",
    BUSY_ROW: "A paid CI box sits awaiting its config beside queued jobs",
    fixed_runner_idle.ROW: "A permanent runner was idle at every reading beside a job it can take",
}
Poster = Callable[[str, str], None]


def message(row: Row) -> str:
    """The notification, one point per line (the room's readability lint)."""
    if row.id == pool_full_disk.ROW:
        return pool_full_disk.notice(row)
    readings = [f"Reading: {part}"[:LINE_CHARS] for part in row.value.split("; ")]
    what = WHAT.get(row.id, f"{row.id} fails")
    return "\n".join((f"CI starvation: {what}.", f"Row: {row.id}.", *readings,
                      f"Do now: {row.action}"[:LINE_CHARS]))


def load_open(path: Path) -> dict[str, dict[str, object]]:
    """The ``open`` map of the state file; none yet is empty, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return {}
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise PingError(f"{path}: unreadable starvation state ({exc}); repair it by hand, never empty it (every open "
                        "episode would be notified again)") from exc
    opened = raw.get("open") if isinstance(raw, dict) else None
    if not isinstance(opened, dict) or not all(isinstance(entry, dict) for entry in opened.values()):
        raise PingError(f"{path}: 'open' must map row ids to objects, got {opened!r}")
    return {str(row_id): dict(entry) for row_id, entry in opened.items()}


def tick(rows: Sequence[Row], opened: Mapping[str, Mapping[str, object]], now: datetime,
         post: Poster, member: str) -> tuple[dict[str, dict[str, object]], list[str], list[str]]:
    """(the new ``open`` map, the rows notified, the failed posts). A FAIL or DANGER row stays open; PASS closes it."""
    kept = {row_id: dict(entry) for row_id, entry in opened.items()}
    sent: list[str] = []
    failures: list[str] = []
    for row in rows:
        if row.status is Status.PASS or pool_full_disk.stop_ended(row):
            kept.pop(row.id, None)
        elif row.status in (Status.DANGER, Status.FAIL) and row.id not in kept:
            text = message(row)
            try:
                post(member, text)
            except PingError as exc:
                failures.append(f"{row.id}: {exc}")
                continue
            kept[row.id] = {"notified_at": now.isoformat(), "text": text}
            sent.append(row.id)
    return kept, sent, failures


def _still_open(path: Path, no_stop: datetime | None) -> dict[str, dict[str, object]]:
    """The open episodes, without the disk row's when the scaler read no stop at ``no_stop``, after its notice."""
    opened = load_open(path)
    entry = opened.get(pool_full_disk.ROW)
    if entry is None or no_stop is None:
        return opened
    try:
        ended = no_stop > parse_instant(str(entry["notified_at"]))
    except (KeyError, ValueError) as exc:
        raise PingError(f"{path}: {pool_full_disk.ROW} has no readable notified_at ({exc!r}): {entry!r}"[:500]) from exc
    return {row_id: kept for row_id, kept in opened.items() if not (ended and row_id == pool_full_disk.ROW)}


def _locked(path: Path, rows: Sequence[Row], now: datetime, post: Poster, member: str,
            no_stop: datetime | None = None) -> int:
    try:
        opened = _still_open(path, no_stop)
    except PingError as exc:
        print(f"gate starvation watch FAILED: {exc}", file=sys.stderr)
        return 2
    kept, sent, failures = tick(rows, opened, now, post, member)
    write_state(path, {"schema": SCHEMA, "measured_at": now.isoformat(), "open": kept,
                       "rows": {row.id: row.status.value for row in rows}})
    unknown = [row for row in rows if row.status is Status.UNKNOWN]
    lines = [*(f"gate starvation notified: {row_id}" for row_id in sent),
             *(f"gate starvation watch FAILED: {item}" for item in failures),
             *(f"gate starvation watch UNKNOWN: {row.id}: {row.value}" for row in unknown)]
    for line in lines:
        print(line, file=sys.stderr)
    return 1 if failures else 2 if unknown else 0


def board_tick(state_dir: Path, now: datetime, cfg: GateStarvation | None, listeners: Sequence[RoomListener],
               home: Path, when: Callable[[datetime], str],
               ledger: tuple[str | None, str | None] = (None, None)) -> int:
    """The archive tick's watch: off, its state removed, without a declaration, a member or a room, else one tick.
    ``ledger`` is ``pool_queue_wait.ledger_of``: where the scaler's readings are, and the one repository to grade."""
    if cfg is None or cfg.notify_member is None:
        return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
    if not listeners:
        print("gate starvation watch off: no check_platform.room_listeners entry names a room to post in",
              file=sys.stderr)
        return forget(state_dir / STATE_NAME, LOCK_NAME, WATCH)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("gate starvation watch deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        rows = [*grade(cfg, now, home, when), *fixed_runner_idle.grade(ledger, now, home, when),
                *pool_full_disk.grade(ledger, now, home, when)]
        # On WARN too: a stop in which no job waits yet may outlive the two hours of ticks that show the end before it.
        no_stop = (pool_full_disk.last_without_stop(ledger, now, home)
                   if rows[-1].status in (Status.FAIL, Status.WARN) else None)
        return _locked(state_dir / STATE_NAME, rows, now, room_poster(listeners[0]), cfg.notify_member, no_stop)
