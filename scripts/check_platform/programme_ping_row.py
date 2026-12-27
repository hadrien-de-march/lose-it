"""Row ``programmes_ping``: does the message that tells a stalled programme's owner still go out?

The scheduled board tick posts it (:mod:`programme_ping`) and writes what it did to ``programme-stalls.json`` in the
board's state folder. A post the room refused stood only in that tick's log, so a stall nobody was told of looked like
one somebody was. This row reads the record; it posts nothing and calls nothing.

* WARN: a post failed, the plans could not be read, or the record is missing or old although the tick is installed here;
* PASS: the last tick sent what it owed;
* NA: nothing posts here: no room is declared, or the tick is not installed on this host.

There is no row where the programme script is not shipped, as for ``programmes_goal``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Final

from check_platform import kpi_config, kpi_schedule
from check_platform.context import Context, guarded, parse_instant, state_dir
from check_platform.programme_ping import KPI_SCRIPT, STATE_NAME
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

ROW: Final = "programmes_ping"
SECTION: Final = "programmes"
TICK: Final = "scripts/check-platform --archive-tick"
#: A record older than this many intervals means that at least two ticks were missed.
INTERVALS: Final = 3
TARGET: Final = "the last tick told every stalled programme's owner, and it ran within three intervals"
ACTION_POST: Final = ("fix what the value names (the room, or check_platform.programme_ping.owner_members in "
                      ".hstack.yaml); the next tick posts again")
ACTION_TICK: Final = (f"read the tick's log (kpi-archive.log beside the archives), or run `{TICK}`, and fix what it "
                      "names")


def _na(why: str) -> Row:
    return Row(ROW, SECTION, Status.NA, f"no stall message is sent from here: {why}", TARGET)


def _record(path: Path) -> dict[str, object]:
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MeasureError(TICK, f"{path} cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(raw, dict):
        raise MeasureError(TICK, f"{path} holds {type(raw).__name__}, not an object")
    return raw


def _texts(record: Mapping[str, object], key: str) -> list[str]:
    value = record.get(key)
    if not isinstance(value, list):
        raise MeasureError(TICK, f"{STATE_NAME}: `{key}` is {value!r}, not a list"[:VALUE_CHARS])
    return [str(item) for item in value]


def _graded(ctx: Context, record: Mapping[str, object], path: Path, limit: timedelta, installed: bool) -> Row:
    measured = parse_instant(str(record.get("measured_at")))
    when, evidence = ctx.when(measured), (str(path),)
    if not installed:
        return _na(f"the tick is not installed on this host; its last record is of {when}")
    if abs(ctx.now - measured) > limit:
        return Row(ROW, SECTION, Status.WARN, f"the last tick that recorded its messages ran at {when}, over "
                   f"{limit.total_seconds() / 3600:g} h from now", TARGET, evidence, ACTION_TICK)
    if record.get("read") != "ok":
        return Row(ROW, SECTION, Status.WARN, f"the tick of {when} could not read the plans, so nobody was told: "
                   f"{record.get('cause')}"[:VALUE_CHARS], TARGET, evidence, ACTION_TICK)
    failures, sent = _texts(record, "failures"), _texts(record, "sent")
    if failures:
        return Row(ROW, SECTION, Status.WARN, f"{len(failures)} message(s) not posted at {when}: "
                   f"{'; '.join(failures)}"[:VALUE_CHARS], TARGET, (*evidence, *failures), ACTION_POST)
    value = f"tick of {when}: sent {', '.join(sent) or 'none, none was owed'}"
    return Row(ROW, SECTION, Status.PASS, value[:VALUE_CHARS], TARGET, evidence)


def build(ctx: Context) -> Row:
    if not ctx.board.room_listeners:
        return _na("check_platform.room_listeners names no room")
    settings = kpi_config.load()
    label = kpi_schedule.schedule_label(settings, ctx.board.state_dir_env)
    installed = (ctx.home / "Library" / "LaunchAgents" / f"{label}.plist").is_file()
    path = state_dir(ctx.board, ctx.home) / STATE_NAME
    if path.exists():
        limit = timedelta(minutes=INTERVALS * settings.interval_minutes)
        return _graded(ctx, _record(path), path, limit, installed)
    if not installed:
        return _na(f"the tick ({label}) is not installed on this host")
    return Row(ROW, SECTION, Status.WARN, f"the tick ({label}) is installed and never wrote {STATE_NAME}", TARGET,
               (str(path),), ACTION_TICK)


def collect(ctx: Context) -> list[Row]:
    if not (ctx.scripts_dir / KPI_SCRIPT).is_file():
        return []
    return guarded(ROW, SECTION, TARGET, lambda: build(ctx))
