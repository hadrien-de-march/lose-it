"""The last live answer of a row, shown on every board until it is too old; and the one scheduled live run a day.

A board without ``--live`` reads nothing in production, so a row about it reads NA or UNMEASURED and names ``--live`` in
its value. Ported from the reference consumer (2026-12-27): its hourly board forgot what a live run had just found, 21
bad answers within the hour.

* :func:`carried`: such a row shows the newest live answer that the archive holds for it, with the time of that answer,
  for :data:`KEPT`. A row whose answer says nothing an hour later leaves ``--live`` out of its value.
* :func:`due`: with ``check_platform.kpi.live_from`` set, the first scheduled run from that time on reads live, once a
  day.
* :func:`read_again`: a section whose live answer is UNKNOWN is read live again after the next scheduled runs, alone:
  one failed call to production left its rows without an answer until the next day.

``scripts/check-platform --live --archive --section <name>`` renews the answers of one section, after a repair say. A
live reading of some sections only is archived apart (:data:`RENEWED`): the readers of the archive take its newest
reading for the whole board.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo

from check_platform import archive, kpi_schedule
from check_platform.context import Context, parse_instant, state_dir
from check_platform.rows import EXIT_UNKNOWN, VALUE_CHARS, Row, Status

#: UNVALIDATED: a day, plus the hours a deferred run may wait. An older answer is no longer shown.
KEPT: Final = timedelta(hours=30)
#: What the value of a row that was not read names.
NOT_READ: Final = "--live"
#: How the note begins that dates a kept live answer.
READ_LIVE: Final = " [read live "
#: UNVALIDATED: how often a day a section is read again alone. Each time calls GitHub and production.
AGAIN_AT_MOST: Final = 3
#: Beside the archive: the day of the last second readings and how many each section had, archived or not.
AGAIN_FILE: Final = "live-again.json"
#: The archive, inside the board's own, of the live readings of some sections only.
RENEWED: Final = "renewed-sections"
Answers = dict[str, tuple[datetime, dict[str, Any]]]


def _is_live(reading: Mapping[str, Any]) -> bool:
    return bool(reading["flags"]["live"] and not reading["flags"]["offline"])


def place(folder: Path, payload: Mapping[str, Any], sections: Sequence[str]) -> Path:
    """The archive that a finished run belongs in; ``folder`` is the board's own, ``sections`` the whole board."""
    live = payload["live"] and not payload["offline"]
    return folder / RENEWED if live and set(payload["sections"]) != set(sections) else folder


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


def tries(folder: Path, day: str) -> dict[str, int]:
    """``<repository> <section>`` -> its second readings on ``day``. A record nobody can read is refused, never read as
    none: a guess would call production at every tick."""
    path = folder / AGAIN_FILE
    if not path.exists():
        return {}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        counted, written = record["tries"], date.fromisoformat(record["day"])
        if not all(type(count) is int and count >= 0 for count in counted.values()):
            raise ValueError(f"a count is no number of readings: {counted}")
        return dict(counted) if written.isoformat() == day else {}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{path} does not say how often a section was read again today ({exc}): delete it") from exc


def _count(folder: Path, repo: str, day: str, names: Sequence[str]) -> None:
    """One more second reading of each of ``names``, written before it starts, so one that dies counts too."""
    counted = tries(folder, day)
    counted.update({f"{repo} {name}": counted.get(f"{repo} {name}", 0) + 1 for name in names})
    fresh = folder / f"{AGAIN_FILE}.new"
    fresh.write_text(json.dumps({"day": day, "tries": counted}), encoding="utf-8")
    fresh.replace(folder / AGAIN_FILE)


def again(folder: Path, repo: str, day: str, sections: Sequence[str]) -> list[str]:
    """The sections where the newest whole board shows an UNKNOWN live answer: that reading failed. One that was read
    again :data:`AGAIN_AT_MOST` times on ``day`` is left out."""
    readings = archive.readings_of(folder, repo)
    whole = next((one for one in reversed(readings) if one["flags"]["sections"] == list(sections)), None)
    if whole is None:
        return []
    failed = {row["section"] for row in archive.read_snapshot(folder, whole)["rows"]
              if row["status"] == Status.UNKNOWN.value and READ_LIVE in row["value"]}
    counted = tries(folder, day) if failed else {}
    return [name for name in sections if name in failed and counted.get(f"{repo} {name}", 0) < AGAIN_AT_MOST]


def read_again(folder: Path, repo: str, timezone: str, now: datetime, sections: Sequence[str],
               run_board: Callable[[list[str]], int]) -> int:
    """Read the sections of :func:`again` live and archive them; the caller holds the tick's lock.

    0 when that reading was archived, whatever it found, as for the tick's own one: its rows and stderr say whether a
    section still has no answer. 2 when it was not, which stderr names. The tick's own reading is published by then, so
    nothing is raised: the watches that follow it still run."""
    day = now.astimezone(ZoneInfo(timezone)).date().isoformat()
    try:
        failed = again(folder, repo, day, sections)
        if not failed:
            return 0
        print(f"kpi archive: the live reading of {', '.join(failed)} failed; it is read live again", file=sys.stderr)
        asked = ["--archive", "--live", *(part for name in failed for part in ("--section", name))]
        _count(folder, repo, day, failed)
        kept = folder if set(failed) == set(sections) else folder / RENEWED
        newest = kpi_schedule.archive_once(kept, lambda: run_board(asked), failed, live=True)
        without = {row["section"] for row in newest["rows"] if row["status"] == Status.UNKNOWN.value}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"kpi archive: the second live reading was NOT archived, the hourly one stands: {exc}", file=sys.stderr)
        return EXIT_UNKNOWN
    found = f"without an answer still: {', '.join(sorted(without))}" if without else "every section answered"
    print(f"kpi archive: the second live reading is archived; {found}", file=sys.stderr)
    return 0


def _answers(folder: Path, repo: str, now: datetime) -> Answers:
    """Row id -> (when, row) of the newest live reading, of the whole board or of one section, that is still kept."""
    found: Answers = {}
    readings = [(parse_instant(reading["timestamp"]), at, reading) for at in (folder, folder / RENEWED)
                for reading in archive.readings_of(at, repo)]
    for when, at, reading in sorted(readings, key=lambda one: one[0], reverse=True):
        if now - when > KEPT:
            break
        if _is_live(reading):
            for row in archive.read_snapshot(at, reading)["rows"]:
                found.setdefault(row["id"], (when, row))
    return found


def _unread(row: Row) -> bool:
    return row.status in (Status.NA, Status.UNMEASURED) and NOT_READ in row.value


def _shown(row: Row, kept: Answers, ctx: Context) -> Row:
    """The row itself, or the live answer it stands in for."""
    if not _unread(row) or row.id not in kept or kept[row.id][1]["status"] == Status.NA.value:
        return row
    when, old = kept[row.id]
    note = f"{READ_LIVE}{ctx.when(when)}]"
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
