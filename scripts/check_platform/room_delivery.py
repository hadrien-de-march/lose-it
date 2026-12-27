"""``host`` rows ``room_delivery/<room>``: did each room message reach Telegram, PROVEN by the relay's send log?

On 2026-12-07 the operator said two QTP answers (#808, #812) were missing in Telegram. The relay's log recorded only
failures, so nothing proved what had been delivered; QTP Platform asked for a send log and a board row. The relay
writes one line per room message to ``sends.jsonl``: the Telegram ids Telegram answered with, or why it sent the
message nowhere (its view hides it, a call line, held by the burst guard...). The line IS the relay's own ``shown``
decision, so this row never re-derives it. Format and writer: ``hstack.agent_room.telegram_sends``.

Room-hub-on-vps row 7: the row reads the send log through the room's HUB, never this host's files, so it grades a
relay that runs on another machine. Each relay reports its newest lines to the hub every minute
(``hstack.agent_room.relay_report``); the hub keeps the last 1000 per relay and serves them with the relay's health
at ``GET /rooms/<room>/relays`` (``hstack.agent_room.hub_relays``; this board imports nothing from hstack, so it reads
the answer itself: change both together). The disk reader (:func:`mirrors`) stays for ``room_ask``.

One row per room of ``check_platform.room_listeners`` (and per relay of that room), read-only:

- FAIL when a room message older than :data:`DUE_MINUTES` minutes, above the cursor the first held line records, has
  no line: the relay neither delivered it nor decided not to; the row names each message and its age;
- WARN when a send of the last hour needed more than :data:`MANY_ATTEMPTS` Bot API attempts, or the relay reported
  no line yet;
- NA when no relay of the room reported to the hub (``room_telegram/<room>`` FAILs for it); UNKNOWN when the hub does
  not answer or refuses, and for one relay whose lines cannot be graded (it reports its log unreadable, no cursor, or
  its last report is older than :data:`room_telegram.STALE`, so its lines say nothing about now): the room's other
  relays are still graded.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from check_platform import room_listener_reads as reads
from check_platform import room_telegram
from check_platform.context import Context, guarded
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row

SECTION = "host"
PLACE = 120
NONE_ROW = "room_delivery"
ROW_PREFIX = "room_delivery/"
SENDS_FILE = "sends.jsonl"
#: A message the mirror has not handled this long after it was posted is late (the mirror reads every 25 s).
DUE_MINUTES = 5
#: More Bot API attempts than this for one chunk is a struggling link (``hstack room delivery`` uses the same).
MANY_ATTEMPTS = 3
#: Missing messages named in the row; the rest are counted.
NAMED = 5
TARGET = (f"every room message older than {DUE_MINUTES} min has a line in the mirror's {SENDS_FILE} (Telegram ids "
          f"or the reason it was not sent), and no send of the last hour needed more than {MANY_ATTEMPTS} attempts")
RESTART = "restart the room's mirror service (`hstack room service install --telegram <room> ...`; the deploy step)"

Json = dict[str, object]


@dataclass(frozen=True)
class Mirror:
    """One relay of a room: its name (``telegram-<bot>``), where its send log was read, and the log's lines."""

    room: str
    name: str
    where: str
    lines: list[Json]
    #: Why this relay's log cannot be graded (malformed, rotated mid-read, no cursor); only its own row is UNKNOWN.
    error: MeasureError | None = None


def channels_root(ctx: Context) -> Path:
    """Where the mirrors keep their state, as Claude Code resolves its configuration directory."""
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured) if configured else ctx.home / ".claude") / "channels"


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino


def _read_file(path: Path) -> list[Json]:
    """The JSON objects of ``path``. A file that cannot be opened or decoded is a measure error naming it, so one bad
    log never stops the other mirrors; a missing file still raises FileNotFoundError, ``read_lines``'s rotation."""
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except (OSError, UnicodeDecodeError) as exc:
        raise MeasureError(f"read {path}", f"{path} cannot be read: {type(exc).__name__}: {exc}") from exc
    lines: list[Json] = []
    for number, text in enumerate(content.splitlines(), start=1):
        try:
            line = json.loads(text)
        except ValueError as exc:
            raise MeasureError(f"read {path}:{number}", f"{path.name}:{number} is not JSON: {exc}") from exc
        if not isinstance(line, dict):
            raise MeasureError(f"read {path}:{number}", f"{path.name}:{number} is not a JSON object")
        lines.append(line)
    return lines


def read_lines(directory: Path) -> list[Json]:
    """Every send-log line in ``directory``, ``sends.jsonl.1`` first; a malformed line is a named measure error, and
    so is a rotation during the read: the old ``.1`` and the new active file are not one coherent pair."""
    paths = (directory / f"{SENDS_FILE}.1", directory / SENDS_FILE)
    before = [_identity(path) for path in paths]
    rotated = MeasureError(f"read {directory / SENDS_FILE}", f"{directory / SENDS_FILE} rotated while it was read "
                                                             "(the mirror wrote meanwhile); rerun the board")
    try:
        # Only the files the first snapshot saw: one renamed away before it is opened is the same rotation.
        lines = [line for path, seen in zip(paths, before, strict=True) if seen for line in _read_file(path)]
    except FileNotFoundError as exc:
        raise rotated from exc
    if [_identity(path) for path in paths] != before:
        raise rotated
    return lines


def _load(room: str, directory: Path) -> Mirror:
    """One mirror and its log on this host's disk; a log that cannot be graded is kept as the mirror's own error."""
    where = f"{directory}/{SENDS_FILE}"
    try:
        lines = read_lines(directory)
        covered_from(lines, where)
    except MeasureError as exc:
        return Mirror(room, directory.name, where, [], exc)
    return Mirror(room, directory.name, where, lines)


def reported(room: str, bot: str, report: Json, url: str, now: datetime) -> Mirror:
    """One relay from the report its hub holds; an error it reports, a report too old to speak for ``now``, or lines
    that cannot be graded, are kept as the relay's own error."""
    where = f"{url} (relay {bot})"
    lines, error = report.get("sends"), report.get("error")
    try:
        if error is not None:
            raise MeasureError(f"read the send log of relay {bot}", f"the relay reports: {error}")
        silent = room_telegram.age(report, now)
        if silent > room_telegram.STALE:
            raise MeasureError(f"GET {url}", f"relay {bot} last reported {int(silent.total_seconds() // 60)} min ago "
                               f"(it reports every minute): its held lines do not show what was delivered since; "
                               f"room_telegram/{room} grades the relay")
        if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines):
            raise MeasureError(f"GET {url}", f"relay {bot}: 'sends' is not a list of objects")
        covered_from(lines, where)
    except MeasureError as exc:
        return Mirror(room, f"telegram-{bot}", where, [], exc)
    return Mirror(room, f"telegram-{bot}", where, lines)


def mirrors(ctx: Context, hub: str, room: str) -> list[Mirror]:
    """The mirrors of ``room`` on ``hub`` whose state this host holds (``room_ask``'s reader)."""
    found = []
    for cursor in sorted(channels_root(ctx).glob("telegram-*/mirror-cursor.json")):
        try:
            state = json.loads(cursor.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise MeasureError(f"read {cursor}", f"not JSON: {exc}") from exc
        if (isinstance(state, dict) and state.get("room") == room
                and str(state.get("hub", "")).rstrip("/") == hub.rstrip("/")):
            found.append(_load(room, cursor.parent))
    return found


def _int(value: object) -> int | None:
    return value if type(value) is int else None


def covered_from(lines: list[Json], where: str) -> int:
    """The highest room id the log does NOT cover: the outbound cursor its FIRST retained line records. A held
    message released late carries a later cursor, so it never lowers this boundary below what rotation dropped."""
    if not lines:
        return 0
    cursor = _int(lines[0].get("cursor"))
    if cursor is None:
        raise MeasureError(f"read {where}", f"its first line has no integer 'cursor': {lines[0]!r}")
    return cursor


def missing(lines: list[Json], messages: list[Json], now: datetime, where: str) -> list[tuple[int, timedelta]]:
    """``(id, age)`` of each room message due (older than :data:`DUE_MINUTES`), within the log's coverage, that has
    no line in it, newest first."""
    logged = {_int(line.get("message")) for line in lines}
    floor, late = covered_from(lines, where), []
    for message in messages:
        number = _int(message.get("id"))
        age = now - datetime.fromisoformat(str(message.get("created_at")))
        if number is not None and number > floor and age > timedelta(minutes=DUE_MINUTES) and number not in logged:
            late.append((number, age))
    return sorted(late, reverse=True)


def struggling(lines: list[Json], now: datetime) -> list[int]:
    """Room ids of the sends of the last hour that needed more than :data:`MANY_ATTEMPTS` attempts."""
    hour_ago = now - timedelta(hours=1)
    return [int(str(line.get("message"))) for line in lines
            if isinstance(line.get("telegram"), list) and (_int(line.get("attempts")) or 0) > MANY_ATTEMPTS
            and isinstance(line.get("at"), str) and datetime.fromisoformat(str(line["at"])) > hour_ago]


def _last_delivered(lines: list[Json]) -> str:
    sends = [line for line in lines if isinstance(line.get("telegram"), list)]
    if not sends:
        return "nothing delivered since the log began"
    return f"last delivered #{sends[-1].get('message')} at {sends[-1].get('at')}"


def grade(row_id: str, mirror: Mirror, messages: list[Json], now: datetime, evidence: tuple[str, ...]) -> Row:
    """The row for one mirror from its send log and the room's messages."""
    where = mirror.where
    if not mirror.lines:
        return Row(row_id, SECTION, Status.WARN, f"no send-log line at {where}: the relay reported none yet",
                   TARGET, evidence, action=RESTART)
    late, slow = missing(mirror.lines, messages, now, where), struggling(mirror.lines, now)
    seen = [_last_delivered(mirror.lines)]
    if late:
        named = ", ".join(f"#{number} ({int(age.total_seconds() // 60)} min)" for number, age in late[:NAMED])
        more = f" and {len(late) - NAMED} more" if len(late) > NAMED else ""
        seen.append(f"NOT delivered nor decided: {named}{more}")
        return Row(row_id, SECTION, Status.FAIL, "; ".join(seen)[:VALUE_CHARS], TARGET, evidence,
                   action=f"read the mirror log for {mirror.room} (connection errors), then {RESTART}; "
                          f"`hstack room delivery {mirror.room}` shows the last delivered message")
    if slow:
        seen.append(f"sends needing more than {MANY_ATTEMPTS} attempts in the last hour: "
                    + ", ".join(f"#{number}" for number in slow[:NAMED]))
        return Row(row_id, SECTION, Status.WARN, "; ".join(seen)[:VALUE_CHARS], TARGET, evidence,
                   action="check the host's network path to api.telegram.org (the mirror log names each failure)")
    return Row(row_id, SECTION, Status.PASS, "; ".join(seen)[:VALUE_CHARS], TARGET, evidence)


def _room_rows(ctx: Context, hub: str, room: str) -> list[Row]:
    try:
        relays_url, relays = room_telegram.relay_reports(hub, room)
    except (reads.HubUnreachable, reads.HubRefused) as exc:
        return [room_telegram.hub_unknown(f"{ROW_PREFIX}{room}", TARGET, hub, reads.room_url(hub, room, "relays"),
                                          exc)]
    found = [reported(room, bot, report, relays_url, ctx.now) for bot, report in sorted(relays.items())]
    if not found:
        return [Row(f"{ROW_PREFIX}{room}", SECTION, Status.NA,
                    f"no relay of room {room} reported to the hub {hub} (room_telegram/{room} grades that)",
                    "no target", (relays_url,))]
    return _graded(ctx, hub, room, found, relays_url)


def _graded(ctx: Context, hub: str, room: str, found: list[Mirror], relays_url: str) -> list[Row]:
    good = [mirror for mirror in found if mirror.error is None and mirror.lines]
    # Read only what the gradeable logs cover, never the whole history.
    after = min((covered_from(mirror.lines, mirror.where) for mirror in good), default=0)
    url = reads.room_url(hub, room, f"messages?after={after}&wait=0")
    messages = _messages(hub, room, url) if good else []
    rows = []
    for mirror in found:
        row_id = f"{ROW_PREFIX}{room}" + ("" if len(found) == 1 else f"/{mirror.name}")
        if mirror.error is not None:  # its own diagnostic, whatever the hub answered
            rows.append(unknown_row(row_id, SECTION, TARGET, mirror.error))
        elif isinstance(messages, Row):  # the hub did not answer: each gradeable relay says so under its own id
            rows.append(replace(messages, id=row_id))
        else:
            rows.append(grade(row_id, mirror, messages, ctx.now, (relays_url, url)))
    return rows


def _messages(hub: str, room: str, url: str) -> list[Json] | Row:
    """The room's messages above the coverage floor, or the UNKNOWN row of a hub that did not answer."""
    try:
        payload = reads.hub_get(url)
    except (reads.HubUnreachable, reads.HubRefused) as exc:
        return room_telegram.hub_unknown(f"{ROW_PREFIX}{room}", TARGET, hub, url, exc)
    messages = payload.get("messages")
    if not isinstance(messages, list) or not all(isinstance(item, dict) for item in messages):
        raise MeasureError(f"GET {url}", "expected 'messages' as a list of objects; check the hub version")
    return messages


def collect(ctx: Context) -> list[Row]:
    rooms = sorted({(item.hub, item.room) for item in ctx.board.room_listeners})
    if not rooms:
        return [Row(NONE_ROW, SECTION, Status.NA, "no room declared (check_platform.room_listeners)", "no target")]
    return [row for hub, room in rooms
            for row in guarded(f"{ROW_PREFIX}{room}", SECTION, TARGET, partial(_room_rows, ctx, hub, room))]
