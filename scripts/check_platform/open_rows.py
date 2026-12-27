"""``scripts/check-platform --open``: every open row of the newest archived board, by owner, oldest first, with its age.

A row is open unless it is PASS or NA (``kpi.PASSING``). Everything is read from the board's archive: no GitHub, SSH
or subprocess call, and no second store. The board shown is the reading with the most sections among the online ones
that are fresh enough for ``--kpi``, the newest of these, so an archived run of one section never hides the others.

A row is open SINCE the first reading of its current run of open readings. A reading says nothing about a row, and
ends no run, when it was offline, did not run the row's section, or holds that section's own failure row
(``<section>_section``: it raised or ran past its deadline). A row that is only missing, because its reader failed,
may be missing for as long as a reading may be old (``kpi.max_age``); one missing for longer comes back as new. A run
that reaches back to the oldest reading is "at least" that old.

Owners come from ``check_platform.open_rows.owners`` (``open_rows_config.py``); a row nobody is named for is listed
under a heading of its own.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from check_platform import archive, kpi
from check_platform.context import parse_instant
from check_platform.kpi_config import KpiSettings
from check_platform.open_rows_config import KEY, Owners, owner_of


@dataclass(frozen=True)
class OpenRow:
    """One open row of the board, with the start of its current run of open readings."""

    row_id: str
    status: str
    owner: str | None
    since: datetime
    #: The run reaches back to the oldest reading, so the row may be older.
    at_least: bool
    value: str


@dataclass(frozen=True)
class Board:
    """The open rows of one archived reading, oldest first, and every row's status in it."""

    read_at: datetime
    rows: tuple[OpenRow, ...]
    statuses: Mapping[str, str]
    sections: int

    def of(self, owner: str | None) -> tuple[OpenRow, ...]:
        return tuple(row for row in self.rows if row.owner == owner)


@dataclass(frozen=True)
class Reading:
    """What the age of a row needs of one archived reading."""

    at: datetime
    sections: frozenset[str]
    statuses: Mapping[str, str]

    def tells_of(self, row_id: str, section: str) -> bool:
        failure = f"{section}_section"
        return section in self.sections and (row_id == failure or failure not in self.statuses)


def first_seen(row_id: str, section: str, readings: Sequence[Reading], gap: timedelta) -> tuple[datetime, bool]:
    """When the row's current run of open readings began, and whether it reaches back to the oldest reading.
    ``readings`` is oldest first; its last one holds the row open. A section's failure row is never missing by
    accident: a reading without it ran the section."""
    since = readings[-1].at
    for reading in reversed(readings[:-1]):
        if not reading.tells_of(row_id, section):
            continue
        status = reading.statuses.get(row_id)
        gone = status is None and (since - reading.at > gap or row_id == f"{section}_section")
        if gone or status in kpi.PASSING:
            return since, False
        since = since if status is None else reading.at
    return since, True


def words(age: timedelta) -> str:
    """``40 minutes``, ``5 hours``, ``3 days``: whole units, rounded down."""
    minutes = int(age.total_seconds() // 60)
    if minutes < 60:
        count, unit = minutes, "minute"
    elif minutes < 48 * 60:
        count, unit = minutes // 60, "hour"
    else:
        count, unit = minutes // (24 * 60), "day"
    return f"{count} {unit}{'' if count == 1 else 's'}"


def age_words(row: OpenRow, now: datetime) -> str:
    return f"{'at least ' if row.at_least else ''}{words(now - row.since)}"


def _shown(online: Sequence[dict[str, Any]], now: datetime, settings: KpiSettings) -> int:
    """The index of the reading to show: the most sections among the fresh ones, then the newest."""
    fresh = [index for index, reading in enumerate(online)
             if now - parse_instant(reading["timestamp"]) <= kpi.max_age(settings)]
    return max(fresh, key=lambda index: (len(online[index]["flags"]["sections"]), index))


def read(archive_dir: Path, now: datetime, settings: KpiSettings, owners: Owners, *, repo: str,
         timezone: str) -> Board | str:
    """The board, or why there is none: no online reading of ``repo``, or the newest one is stale or future-dated.
    A damaged archive raises, naming its file."""
    online = [row for row in archive.readings_of(archive_dir, repo) if not row["flags"]["offline"]]
    if not online:
        return f"no archived online reading of {repo} in {archive_dir}; run `{kpi.ARCHIVE_COMMAND}` once"
    reason = kpi.staleness(parse_instant(online[-1]["timestamp"]), now, settings, timezone)
    if reason:
        return reason
    shown = online[:_shown(online, now, settings) + 1]
    readings = [Reading(parse_instant(row["timestamp"]), frozenset(row["flags"]["sections"]), row["row_statuses"])
                for row in shown]
    try:
        rows = [OpenRow(row["id"], row["status"], owner_of(row["id"], owners),
                        *first_seen(row["id"], row["section"], readings, kpi.max_age(settings)), str(row["value"]))
                for row in archive.read_snapshot(archive_dir, shown[-1])["rows"] if row["status"] not in kpi.PASSING]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"{archive_dir / 'runs' / shown[-1]['archive']}: {type(exc).__name__}: {exc}") from exc
    return Board(readings[-1].at, tuple(sorted(rows, key=lambda row: (row.since, row.row_id))),
                 readings[-1].statuses, len(readings[-1].sections))


def _table(rows: Iterable[OpenRow], now: datetime, timezone: str) -> list[str]:
    lines = ["| Row | Status | Open since | Age | Reading |", "|---|---|---|---|---|"]
    for row in rows:
        value = " ".join(row.value.split()).replace("|", "/")
        clipped = value if len(value) <= kpi.VALUE_CHARS else value[:kpi.VALUE_CHARS - 1] + "…"
        lines.append(f"| `{row.row_id}` | {row.status} | {kpi.stamp(row.since, timezone)} | {age_words(row, now)} "
                     f"| {clipped} |")
    return lines


def render(board: Board, owners: Owners, owner: str | None, now: datetime, timezone: str) -> str:
    """The tables: one owner's, or every owner's and then the rows without one."""
    names, nobody = [owner] if owner else sorted({name for _, name in owners}), board.of(None)
    lines = [f"{len(board.rows)} open rows, {len(nobody)} of them without an owner. Board read "
             f"{kpi.stamp(board.read_at, timezone)} ({words(now - board.read_at)} ago), {board.sections} sections."]
    for name in names:
        mine = board.of(name)
        lines += ["", f"{name}: {len(mine)} open", *(_table(mine, now, timezone) if mine else [])]
    if nobody and not owner:
        lines += ["", f"NO OWNER: {len(nobody)} open. Name one in .hstack.yaml under `{KEY}`.",
                  *_table(nobody, now, timezone)]
    unused = [start for start, _ in owners if not any(row_id.startswith(start) for row_id in board.statuses)]
    if unused:
        lines += ["", f"`{KEY}` entries that fit no row of this reading: {', '.join(unused)}"]
    return "\n".join(lines)


def answer(archive_dir: Path, now: datetime, settings: KpiSettings, owners: Owners, owner: str | None, *, repo: str,
           timezone: str) -> tuple[int, str]:
    """``(exit code, text)``: the tables, or the named refusal."""
    names = sorted({name for _, name in owners})
    if owner is not None and owner not in names:
        return kpi.EXIT_STALE, (f"check-platform --open: REFUSED, `{KEY}` names no owner {owner!r}; it names: "
                                f"{', '.join(names) or 'nobody'}")
    board = read(archive_dir, now, settings, owners, repo=repo, timezone=timezone)
    if isinstance(board, str):
        return kpi.EXIT_STALE, f"check-platform --open: REFUSED, {board}"
    return kpi.EXIT_OK, render(board, owners, owner, now, timezone)
