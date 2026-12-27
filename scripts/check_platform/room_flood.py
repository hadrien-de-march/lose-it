"""``host`` rows ``room_flood/<room>``: did the room's ``flood_limit`` fold a sender's posts in the last 24 h?

hstack#6288 (2026-12-12): one sender's 594 chat posts reached the operator's Telegram in about 90 minutes. The room
setting ``flood_limit`` now folds one sender's chat posts past N within W minutes into one digest per window
(``hstack.agent_room.telegram_flood``). The mirror records every digest it sent in its ``mirror-cursor.json``
(``flood.folds``: sender, folded count, time; kept 48 h), under ``<CLAUDE_CONFIG_DIR or ~/.claude>/channels/
telegram-<hub bot>/``. This board imports nothing from hstack, so it reads the file itself; change both together.

One row per room of ``check_platform.room_listeners`` (and per mirror of that room on this host), read-only:

- WARN when a digest was sent in the last 24 h, naming each sender and how many posts were folded: a member posts
  too much for the operator and should post less (a scheduler batching its lines, for example);
- PASS otherwise (also when the mirror runs an hstack older than the fold: it has no ``flood`` state yet);
- NA when the host holds no mirror state for the room; UNKNOWN when the state cannot be read. A cursor file that
  cannot say which room it serves is one UNKNOWN row named after its directory (``room_inbound.RoomRow``).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context
from check_platform.room_inbound import RoomRow
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
PLACE = 150
ROW_PREFIX = "room_flood/"
CURSOR_FILE = "mirror-cursor.json"
LOOKBACK = timedelta(hours=24)
TARGET = "no sender's chat posts folded by the room's flood_limit in the last 24 h"
ACTION = ("ask each named member to post fewer, longer messages (batch a scheduler's lines into one post); "
          "`hstack room settings <room>` shows flood_limit")


def _folds(directory: Path) -> list[object]:
    path = directory / CURSOR_FILE
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"cannot read {path}: {type(exc).__name__}: {exc}") from exc
    flood = state.get("flood", {}) if isinstance(state, dict) else None
    folds = flood.get("folds", []) if isinstance(flood, dict) else None
    if not isinstance(folds, list):
        raise MeasureError(f"read {path}", f"{path.name}: flood.folds is not a list")
    return folds


def _recent(folds: list[object], now: datetime, where: str) -> dict[str, int]:
    """Folded posts per sender in the last 24 h."""
    counted: dict[str, int] = {}
    for fold in folds:
        if not isinstance(fold, dict) or not isinstance(fold.get("sender"), str) or type(fold.get("count")) is not int:
            raise MeasureError(f"read {where}", f"a flood fold needs a sender and an integer count: {fold!r}")
        try:
            at = datetime.fromisoformat(str(fold.get("at")))
        except ValueError as exc:
            raise MeasureError(f"read {where}", f"a flood fold's at is not a timestamp: {fold!r}") from exc
        if at.tzinfo is None:
            raise MeasureError(f"read {where}", f"a flood fold's at has no time zone: {fold!r}")
        if now - at <= LOOKBACK:
            counted[fold["sender"]] = counted.get(fold["sender"], 0) + fold["count"]
    return counted


def grade(row_id: str, directory: Path, now: datetime) -> Row:
    """The row for one mirror from the folds its cursor file records."""
    where = f"{directory}/{CURSOR_FILE}"
    counted = _recent(_folds(directory), now, where)
    if not counted:
        return Row(row_id, SECTION, Status.PASS, "no flood digest in the last 24 h", TARGET, (where,))
    named = ", ".join(f"{sender} {number} posts" for sender, number in sorted(counted.items(), key=lambda i: -i[1]))
    text = f"flood_limit folded in the last 24 h: {named}"
    return Row(row_id, SECTION, Status.WARN, text[:VALUE_CHARS], TARGET, (where,), action=ACTION)


def collect(ctx: Context) -> list[Row]:
    return RoomRow(ROW_PREFIX, TARGET, lambda row_id, directory: grade(row_id, directory, ctx.now)).rows(ctx)
