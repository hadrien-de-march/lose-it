"""The last live answer of a row, shown on every board until it is too old; and the one scheduled live run a day.

A board without ``--live`` reads nothing in production, so a row about it reads NA or UNMEASURED and names ``--live`` in
its value. Ported from the reference consumer (2026-12-27): its hourly board forgot what a live run had just found, 21
bad answers within the hour.

* :func:`carried`: such a row shows the newest live answer that the archive holds for it, with the time of that answer,
  for :data:`KEPT`. A row whose answer says nothing an hour later leaves ``--live`` out of its value.
* :func:`due`: with ``check_platform.kpi.live_from`` set, the first scheduled run from that time on reads live, once a
  day.

``scripts/check-platform --live --archive --section <name>`` renews the answers of one section, after a repair say.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from check_platform import archive
from check_platform.context import Context, parse_instant, state_dir
from check_platform.rows import VALUE_CHARS, Row, Status

#: UNVALIDATED: a day, plus the hours a deferred run may wait. An older answer is no longer shown.
KEPT: Final = timedelta(hours=30)
#: What the value of a row that was not read names.
NOT_READ: Final = "--live"
Answers = dict[str, tuple[datetime, dict[str, Any]]]


def _is_live(reading: Mapping[str, Any]) -> bool:
    return bool(reading["flags"]["live"] and not reading["flags"]["offline"])


def due(readings: Sequence[Mapping[str, Any]], live_from: str | None, timezone: str, now: datetime,
        sections: Sequence[str]) -> bool:
    """Whether the scheduled run that starts now is the day's live one: no whole board was read live since then."""
    if live_from is None:
        return False
    zone = ZoneInfo(timezone)
    today, start = now.astimezone(zone).date(), time.fromisoformat(live_from)

    def since(instant: datetime) -> bool:  # by the clock on the wall: a minute the summer time skips has no instant
        local = instant.astimezone(zone)
        return local.date() == today and local.time() >= start

    return since(now) and not any(
        _is_live(reading) and reading["flags"]["sections"] == list(sections)
        and since(parse_instant(reading["timestamp"])) for reading in readings)


def _answers(folder: Path, repo: str, now: datetime) -> Answers:
    """Row id -> (when, row) of the newest live reading, of the whole board or of one section, that is still kept."""
    found: Answers = {}
    for reading in reversed(archive.readings_of(folder, repo)):
        when = parse_instant(reading["timestamp"])
        if now - when > KEPT:
            break
        if _is_live(reading):
            for row in archive.read_snapshot(folder, reading)["rows"]:
                found.setdefault(row["id"], (when, row))
    return found


def _unread(row: Row) -> bool:
    return row.status in (Status.NA, Status.UNMEASURED) and NOT_READ in row.value


def _shown(row: Row, kept: Answers, ctx: Context) -> Row:
    """The row itself, or the live answer it stands in for."""
    if not _unread(row) or row.id not in kept or kept[row.id][1]["status"] == Status.NA.value:
        return row
    when, old = kept[row.id]
    note = f" [read live {ctx.when(when)}]"
    return replace(row, status=Status(old["status"]), value=f"{old['value'][:VALUE_CHARS - len(note)]}{note}",
                   target=old["target"], evidence=tuple(old["evidence"]), action=old["action"])


def carried(ctx: Context, sections: dict[str, list[Row]]) -> dict[str, list[Row]]:
    """``sections`` with the kept live answers. An archive nobody can read changes no row, and stderr says so."""
    if ctx.live or not any(_unread(row) for rows in sections.values() for row in rows):
        return sections
    folder = archive.directory(state_dir(ctx.board, ctx.home))
    try:
        kept = _answers(folder, ctx.repo, ctx.now)
        return {name: [_shown(row, kept, ctx) for row in rows] for name, rows in sections.items()}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"check-platform: the last live answers are not shown, the archive in {folder} cannot be read: {exc}",
              file=sys.stderr)
        return sections
