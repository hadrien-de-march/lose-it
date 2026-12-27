"""``host`` rows ``room_inbound/<room>``: does the mirror still reach Telegram's ``getUpdates``? (2026-12-07)

On 2026-12-07 ~20:10-20:29 Paris the mirrors' ``getUpdates`` calls failed for minutes (``URLError [Errno 54]``, the
peer dropped the connection), a Telegram message of the operator went unanswered, and nothing told anyone. The
outbound side is proven by ``room_delivery/<room>``; this row grades the INBOUND polling. It is reachability, not a
delivery receipt: a poll is recorded as a success when ``getUpdates`` answers, before the mirror posts its updates to
the hub, so a hub that refuses that post still reads PASS here. The mirror writes
``inbound.json`` beside its ``mirror-cursor.json`` (``<CLAUDE_CONFIG_DIR or ~/.claude>/channels/telegram-<hub bot>/``)
after every ``getUpdates`` call: the time of the last success, the consecutive failures, the time and error CLASS of
the last failure, and the worst streak of the last hour; never a message text, a token or a URL. Writer and format:
``hstack.agent_room.telegram_inbound_health`` (this board imports nothing from hstack, so it reads the file itself;
change both together).

One row per room of ``check_platform.room_listeners`` (and per mirror of that room on this host), read-only:

- FAIL when the last success is older than :data:`STALE_MINUTES` minutes (or there was none), naming the last error
  and the mirror directory whose service log to read;
- WARN when more than :data:`MANY_FAILURES` consecutive failures happened in the last hour, even if it recovered, and
  when the mirror has no ``inbound.json`` yet (it runs an hstack older than the file: restart it);
- NA when the host holds no mirror state for the room; UNKNOWN when the file cannot be read.

A ``mirror-cursor.json`` that cannot be read, or that names no hub and room, says nothing about WHICH room it serves:
it is one UNKNOWN row of its own, named after its directory, and every readable mirror is still graded.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from check_platform.context import Context, guarded
from check_platform.room_delivery import channels_root
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "host"
PLACE = 130
ROW_PREFIX = "room_inbound/"
HEALTH_FILE = "inbound.json"
#: The mirror long-polls for 25 s, so a healthy mirror answers well inside this; override with the variable below.
STALE_MINUTES = 5
STALE_ENV = "HSTACK_ROOM_INBOUND_STALE_MINUTES"
#: More consecutive failures than this inside the last hour is a link that struggled, even when it recovered.
MANY_FAILURES = 10
TARGET = (f"the mirror's getUpdates answered within the last {STALE_MINUTES} min (configurable), and no run of more "
          f"than {MANY_FAILURES} consecutive failures in the last hour")
RESTART = "restart the room's mirror service (`hstack room service install --telegram <room> ...`; the deploy step)"
CHECK = "check the host's network path to api.telegram.org and the mirror service"

Json = dict[str, object]


def stale_after() -> timedelta:
    """How old the last success may be: :data:`STALE_MINUTES`, or the minutes in :data:`STALE_ENV`."""
    raw = os.environ.get(STALE_ENV)
    if raw is None:
        return timedelta(minutes=STALE_MINUTES)
    try:
        return timedelta(minutes=float(raw))
    except ValueError as exc:
        raise MeasureError(f"read ${STALE_ENV}", f"{STALE_ENV}={raw!r} is not a number of minutes") from exc


def _read(directory: Path) -> Json | None:
    path = directory / HEALTH_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError as exc:  # denied or an I/O error: this mirror is UNKNOWN, never "no file", never the whole room
        raise MeasureError(f"read {path}", f"cannot read {path}: {type(exc).__name__}: {exc}") from exc
    except ValueError as exc:
        raise MeasureError(f"read {path}", f"{path.name} is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise MeasureError(f"read {path}", f"{path.name} is not a JSON object")
    return data


def _time(data: Json, key: str, where: str) -> datetime | None:
    value = data.get(key)
    if value is None:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError as exc:
        raise MeasureError(f"read {where}", f"{key} is not a timestamp: {value!r}") from exc
    if stamp.tzinfo is None:
        raise MeasureError(f"read {where}", f"{key} has no time zone: {value!r}")
    return stamp


def _failure(data: Json, now: datetime, where: str) -> str:
    """The last failure, as text: its age and error class (never a message)."""
    at = _time(data, "last_failure_at", where)
    if at is None:
        return "no failure recorded"
    return f"last error {data.get('last_failure_class')} {int((now - at).total_seconds() // 60)} min ago"


def _recent_peak(data: Json, now: datetime, where: str) -> int:
    """The largest streak that ended within the last hour, from ``streak_peaks`` (filtered here, at read time, so an
    expired larger streak never hides a smaller recent one), or the single ``peak_streak`` of an older writer."""
    candidates = data.get("streak_peaks", [data["peak_streak"]] if "peak_streak" in data else [])
    if not isinstance(candidates, list):
        raise MeasureError(f"read {where}", f"streak_peaks is not an array: {candidates!r}")
    floor, recent = now - timedelta(hours=1), [0]
    for peak in candidates:
        if not isinstance(peak, dict) or type(peak.get("count")) is not int:
            raise MeasureError(f"read {where}", f"a streak peak needs an integer count: {peak!r}")
        at = _time(peak, "at", where)
        if at is None:
            raise MeasureError(f"read {where}", f"a streak peak needs an `at` timestamp: {peak!r}")
        if at > floor:
            recent.append(peak["count"])
    return max(recent)


def _down(row_id: str, data: Json, last: datetime | None, now: datetime, evidence: tuple[str, ...], log: str) -> Row:
    where = evidence[0]
    age = "no getUpdates has ever succeeded" if last is None else (
        f"last getUpdates success {int((now - last).total_seconds() // 60)} min ago")
    text = f"INBOUND DOWN: {age}; {data.get('consecutive_failures')} consecutive failures; {_failure(data, now, where)}"
    return Row(row_id, SECTION, Status.FAIL, text[:VALUE_CHARS], TARGET, evidence,
               action=f"{CHECK}; {log}; then {RESTART}")


def grade(row_id: str, directory: Path, now: datetime, evidence: tuple[str, ...]) -> Row:
    """The row for one mirror from its ``inbound.json``."""
    where = f"{directory}/{HEALTH_FILE}"
    data = _read(directory)
    if data is None:
        return Row(row_id, SECTION, Status.WARN, f"no {HEALTH_FILE} at {where}: the mirror runs an hstack older than "
                   "it", TARGET, evidence, action=RESTART)
    last, failures = _time(data, "last_success_at", where), data.get("consecutive_failures")
    if type(failures) is not int:
        raise MeasureError(f"read {where}", f"consecutive_failures is not an integer: {failures!r}")
    log = f"read the mirror service log of {directory.name} (its stderr file) for the errors"
    if last is None or now - last > stale_after():
        return _down(row_id, data, last, now, evidence, log)
    seen = f"last getUpdates success {int((now - last).total_seconds())} s ago; {_failure(data, now, where)}"
    peak = _recent_peak(data, now, where)
    if peak > MANY_FAILURES:
        text = f"{seen}; {peak} consecutive failures within the last hour"
        return Row(row_id, SECTION, Status.WARN, text[:VALUE_CHARS], TARGET, evidence,
                   action=f"{CHECK} (it recovered); {log}")
    return Row(row_id, SECTION, Status.PASS, seen[:VALUE_CHARS], TARGET, evidence)


def _cursor_room(cursor: Path) -> tuple[str, str]:
    """The (hub, room) a mirror's cursor file names."""
    try:
        state = json.loads(cursor.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {cursor}", f"cannot read {cursor}: {type(exc).__name__}: {exc}") from exc
    hub, room = (state.get("hub"), state.get("room")) if isinstance(state, dict) else (None, None)
    if not (isinstance(hub, str) and hub.strip().rstrip("/") and isinstance(room, str) and room.strip()):
        raise MeasureError(f"read {cursor}", f"{cursor} names no hub and room")
    return hub.rstrip("/"), room


@dataclass(frozen=True)
class RoomRow:
    """One row family over the room mirrors of this host: ``room_inbound/<room>`` here, ``room_flood/<room>`` beside."""

    prefix: str
    target: str
    grade: Callable[[str, Path], Row]

    def one(self, row_id: str, directory: Path) -> Row:
        try:
            return self.grade(row_id, directory)
        except MeasureError as exc:  # only this mirror is UNKNOWN; the room's others are still graded
            return unknown_row(row_id, SECTION, self.target, exc)

    def room(self, ctx: Context, room: str, found: list[Path]) -> list[Row]:
        if not found:
            return [Row(f"{self.prefix}{room}", SECTION, Status.NA,
                        f"no Telegram mirror state for room {room} under {channels_root(ctx)}", "no target")]
        return [self.one(f"{self.prefix}{room}" + ("" if len(found) == 1 else f"/{directory.name}"), directory)
                for directory in found]

    def rows(self, ctx: Context) -> list[Row]:
        """Each declared room's mirrors, then one UNKNOWN per mirror whose cursor cannot say which room it serves."""
        rooms = sorted({(item.hub.rstrip("/"), item.room) for item in ctx.board.room_listeners})
        if not rooms:
            return [Row(self.prefix.rstrip("/"), SECTION, Status.NA,
                        "no room declared (check_platform.room_listeners)", "no target")]
        found: dict[tuple[str, str], list[Path]] = {}
        unread: list[Row] = []
        for cursor in sorted(channels_root(ctx).glob("telegram-*/mirror-cursor.json")):
            try:
                found.setdefault(_cursor_room(cursor), []).append(cursor.parent)
            except MeasureError as exc:
                unread.append(unknown_row(f"{self.prefix}{cursor.parent.name}", SECTION, self.target, exc))
        return [row for key in rooms for row in guarded(f"{self.prefix}{key[1]}", SECTION, self.target,
                                                        partial(self.room, ctx, key[1], found.get(key, [])))] + unread


def collect(ctx: Context) -> list[Row]:
    return RoomRow(ROW_PREFIX, TARGET, lambda row_id, directory: grade(
        row_id, directory, ctx.now, (f"{directory}/{HEALTH_FILE}",))).rows(ctx)
