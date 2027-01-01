"""The daily notice of new open rows to their owner, from the hourly ``--archive-tick``.

After each archive this tick reads the board's open rows from the archive (``open_rows.read``, so the notice and
``--open`` cannot disagree) and posts to each owner of ``check_platform.open_rows.owners`` the rows that are new since
that owner's last notice: at most one post per owner and day of the board's time zone, from :data:`FIRST_HOUR` on, and
none when nothing is new. It posts through ``programme_ping.room_poster`` in the room of the first
``check_platform.room_listeners`` entry, to the owner's member (``programme_ping.owner_members``, else the owner). An
owner the room has no member for is named on stderr and not told: an owner may be somebody outside the room.

``open-rows-notice.json`` in the board's state directory keeps, per owner, the day of the last notice and the rows it
knew of, each with the time of the reading. A row is new when it is not there, or was closed and opened again since.
A row that a notice's reading does not hold (its reader failed) keeps its time until it comes back: when it opened,
as the archive tells it, then says whether it is new.

Off without an owner, and, said on stderr, without a room. A tick that finds the notice off leaves the file alone: the
day in it keeps the limit, and a row that opened meanwhile is not in it, so no old entry silences a new row.

A failed post is not recorded: the next tick sends it again, and this one exits 1 naming the owner. A stale or damaged
archive, an unreadable state file or an unreadable member list posts nothing (exit 2). A held lock defers (75).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from pathlib import Path
from zoneinfo import ZoneInfo

from check_platform import archive, kpi, kpi_config, open_rows
from check_platform.config import BoardConfig
from check_platform.context import parse_instant
from check_platform.machine_watch import member_names
from check_platform.open_rows import Board, OpenRow
from check_platform.programme_ping import PingError, room_poster, write_state
from check_platform.watch_state import under_lock

STATE_NAME = "open-rows-notice.json"
LOCK_NAME = "open-rows-notice.lock"
WATCH = "open rows notice"
SCHEMA = 1
FIRST_HOUR = 8  #: no notice before this hour of the board's time zone
SHOWN = 10  #: rows a notice names; the rest is counted
LINE_CHARS = 190  #: the room's readability lint refuses a line over 200 characters
MARKS = {"DANGER": "🔴", "FAIL": "🔴", "WARN": "🟠"}  #: any other open status: 🟡


@dataclass(frozen=True)
class Told:
    """An owner's last notice: its day, and when each row it knew of was read."""

    day: str = ""
    rows: Mapping[str, datetime] = field(default_factory=dict)

    def new(self, rows: Sequence[OpenRow]) -> tuple[OpenRow, ...]:
        return tuple(row for row in rows if row.row_id not in self.rows or row.since > self.rows[row.row_id])

    def after(self, day: str, board: Board, rows: Sequence[OpenRow]) -> Told:
        """What the owner knows once told of ``rows``, all its open rows of ``board``."""
        missing = {row_id: at for row_id, at in self.rows.items() if row_id not in board.statuses}
        return Told(day, {**missing, **{row.row_id: board.read_at for row in rows}})


def message(owner: str, new: Sequence[OpenRow], open_count: int, board: Board, timezone: str) -> str:
    """A headline, the new rows with status and age, the time of the reading, and the command for the whole list."""
    named = [f"{MARKS.get(row.status, '🟡')} {row.row_id} ({row.status}), open for "
             f"{open_rows.age_words(row, board.read_at)}"[:LINE_CHARS] for row in new[:SHOWN]]
    more = [f"and {len(new) - SHOWN} more"] if len(new) > SHOWN else []
    return "\n\n".join((f"📋 Platform board: {len(new)} new open row{'' if len(new) == 1 else 's'} for {owner}, "
                        f"{open_count} open in all.",
                        "\n".join([*named, *more]), f"⏱ Read {kpi.stamp(board.read_at, timezone)}.",
                        f"The whole list: scripts/check-platform --open --owner {owner}"))


def _day(text: str) -> str:
    """``text``, a calendar day as :func:`_tell` writes it: any other one would never equal today."""
    if date.fromisoformat(text).isoformat() != text:
        raise ValueError(f"{text!r} is no day written YYYY-MM-DD")
    return text


def load_told(path: Path) -> dict[str, Told]:
    """Each owner's last notice; no file yet is empty, an unreadable one is a :class:`PingError`."""
    if not path.exists():
        return {}
    try:
        owners = json.loads(path.read_text(encoding="utf-8"))["owners"]
        return {str(owner): Told(_day(entry["day"]), {str(row): parse_instant(at) for row, at in entry["rows"].items()})
                for owner, entry in owners.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PingError(f"{path}: unreadable notice state ({type(exc).__name__}: {exc}); repair it by hand, or delete "
                        "it to tell every owner of every open row once more") from exc


def save_told(path: Path, told: Mapping[str, Told], now: datetime) -> None:
    owners = {owner: {"day": entry.day, "rows": {row: at.isoformat() for row, at in entry.rows.items()}}
              for owner, entry in told.items()}
    write_state(path, {"schema": SCHEMA, "measured_at": now.isoformat(), "owners": owners})


def _tell(path: Path, told: dict[str, Told], board: Board, due: Mapping[str, tuple[OpenRow, ...]], cfg: BoardConfig,
          now: datetime) -> int:
    """Post each owner's notice and record it at once, so a tick that dies later repeats none of them."""
    listener, member_of, failed = cfg.room_listeners[0], dict(cfg.programme_ping_owners), False
    members, post = member_names(listener), room_poster(listener, member_of)
    day = now.astimezone(ZoneInfo(cfg.timezone)).date().isoformat()
    for owner, new in due.items():
        if member_of.get(owner, owner) not in members:
            print(f"{WATCH}: {owner} is not told, room {listener.room} has no member {member_of.get(owner, owner)}",
                  file=sys.stderr)
            continue
        mine = board.of(owner)
        try:
            post(owner, message(owner, new, len(mine), board, cfg.timezone))
        except PingError as exc:
            print(f"{WATCH} FAILED: {owner}: {exc}", file=sys.stderr)
            failed = True
            continue
        told[owner] = told.get(owner, Told()).after(day, board, mine)
        save_told(path, told, now)
        print(f"{WATCH} sent: {owner}, new rows: {len(new)}", file=sys.stderr)
    return int(failed)


def _locked(path: Path, archive_dir: Path, now: datetime, repo: str, cfg: BoardConfig) -> int:
    local, told = now.astimezone(ZoneInfo(cfg.timezone)), load_told(path)
    owed = [owner for owner in sorted({name for _, name in cfg.open_row_owners})
            if told.get(owner, Told()).day != local.date().isoformat()]
    if not owed or local.hour < FIRST_HOUR:
        return 0
    board = open_rows.read(archive_dir, now, kpi_config.load(), cfg.open_row_owners, repo=repo, timezone=cfg.timezone)
    if isinstance(board, str):
        raise PingError(board)
    due = {owner: new for owner in owed if (new := told.get(owner, Told()).new(board.of(owner)))}
    return _tell(path, told, board, due, cfg, now) if due else 0


def board_tick(state_dir: Path, now: datetime, repo: str, cfg: BoardConfig) -> int:
    """The archive tick's notice: off (0) without an owner or a room, else one tick under its own lock."""
    if not cfg.open_row_owners:
        return 0
    if not cfg.room_listeners:
        print(f"{WATCH} off: no check_platform.room_listeners entry names a room to post in", file=sys.stderr)
        return 0
    work = partial(_locked, archive_dir=archive.directory(state_dir), now=now, repo=repo, cfg=cfg)
    try:
        return under_lock(state_dir / STATE_NAME, LOCK_NAME, WATCH, work)
    except Exception as exc:  # the archive is done: name the failure and exit non-zero, no traceback
        print(f"{WATCH} FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
