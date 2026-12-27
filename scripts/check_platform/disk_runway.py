"""``host_disk_runway``: hours until this host's free disk reaches its floor, at the measured fill rate (hstack#4684).

The point-in-time floor (``scripts/lib/host_disk_floor.sh``, the ``/clean-disk`` rule) says when the disk IS full;
this row says hours earlier that it is filling. On 2026-11-22 the dev host fell to about 20 GiB free against its
20 GiB floor while several sessions ran, and nothing on the board had said it was coming.

READS ONLY the ledger ``check_platform.disk_runway_ledger`` names: one JSON record per sample, appended by
``scripts/disk_runway_record.py``, whose docstring owns the format, and read with ``scripts/disk_runway_format.py``'s
``records``, the ONE reader the writer's trim uses too (LF-framed, every record numbered and decoded alone, every
field required), so the trim never expires a record this row would report. Nothing is walked or
measured on the board's path. Unset, the row is NA. A symlinked ledger is read through the link, the file the writer
resolves the same link to. The configured path is absolute or ``~/`` (both config readers refuse any other).

The graded series is ONE host and ONE volume: the newest sample of THIS host (``socket.gethostname()``) stamped at
or before the board time names the volume, and only that host's samples of that volume are fitted. Another host's
lines, this host's other volumes and lines stamped after the board time are counted, never fitted, and a future
line never makes the series fresh. Grade, over that series: UNMEASURED when its newest sample is older than
:data:`STALE_AFTER`; FAIL when that fresh sample is already under its floor, whatever the sample count; otherwise the
least-squares slope of free bytes over the last :data:`WINDOW` (at least :data:`MIN_SAMPLES` distinct instants, or
UNMEASURED: never a guessed number) gives the hours until free space reaches the floor the newest sample recorded. The fit takes ONE point per distinct
instant (see :func:`distinct_points`), the points counted. A runway text never shows a number at or past the threshold
of its grade: it reads ``< 6 h`` instead.

A fall counts only if it is STILL falling over the last hour (:data:`RECENT`, :func:`last_hour_anchor`): the newest
reading must be under the reading in force an hour before it, and the rate graded is the slower of the 6 h fit and
that last hour's rate. One step (an image load, a cache fill) that stopped stays in a 6 h fit for hours; without
this rule it read as a fill rate and a runway of a few hours. A disk not falling over the last hour is PASS, named so.
FAIL under ``disk_runway_fail_hours`` (6), WARN under ``disk_runway_warn_hours`` (24), PASS otherwise, a free space
that is not falling included. A record that is not a sample (blank or whitespace only, bytes that are not UTF-8, a
missing ``version`` or one of another version, a missing or empty ``host``, ``volume`` or ``ts``, a relative
``volume``, a key outside the six or one named twice: the trust model of ``disk_runway_format.py``) is UNKNOWN,
naming its number. Every row with a sample of the series names its newest reading (free space,
volume, instant and floor, from :func:`recent`, the one window of every path, a stale reading included). The action
is :data:`RECLAIM` (``/clean-disk`` and the reclaim tick) whenever that reading is under its floor or the grade is
WARN or FAIL; an UNMEASURED row also says the ledger needs its hourly sample back. The row never suggests a writer
command line: the job that wrote the ledger knows its volume and floor, a command built here would not.

Where the host declares growers (version-3 samples), a graded row also names the growers its newest sample could not
measure, and a WARN or FAIL action first names the fastest growers in PRIVATE bytes over the window
(``check_platform/disk_runway_growers.py``, plan row f19d), so the reclaim starts where the disk is filling.

A graded row ends with what the daily list of repository copies in the sessions' temp folders found
(``scripts/host_disk_session_copies.py``, :data:`COPIES`): it removes nothing, so its figure is never in the grade.

Ported from a consumer repository's ``hosts_mac_disk_runway`` row (its window, sample count, staleness and grades).
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

from disk_runway_format import Sample, cause_first, read_ledger_bytes, records, resolve_path

from check_platform.config import BoardConfig
from check_platform.context import Context, guarded
from check_platform.disk_runway_growers import top_clause, unmeasured_clause
from check_platform.rows import MeasureError, Row, Status

ROW_ID = "host_disk_runway"
SECTION = "host"
PLACE = 20
WINDOW = timedelta(hours=6)
#: Distinct instants: two lines stamped alike are one measurement.
MIN_SAMPLES = 3
#: Two missed hourly runs of the writer.
STALE_AFTER = timedelta(hours=2)
#: The last hour: a fall that did not continue into it is a past step, not a trend.
RECENT = timedelta(hours=1)
GIB = 1024**3
COPIES = Path(".hstack/session-copies.json")  #: under the home folder; absent where no tick lists them
RECLAIM = ("reclaim now: follow /clean-disk (.claude/commands/clean-disk.md), run the reclaim tick "
           "`bash scripts/host-disk-reclaim-tick.sh` where .hstack.yaml declares host_disk:, and reap merged worktrees")


@dataclass(frozen=True)
class Series:
    """The one host-and-volume series a row grades, and the clause naming the samples it did not fit."""

    samples: list[Sample]
    skipped: str


def read_ledger(path: Path) -> list[Sample] | None:
    """Every sample of the ledger, or ``None`` when there is no ledger at all; its first malformed record raises.

    The bytes go through the writer's own ``records`` unfiltered: no record is stripped or skipped, so a blank one
    or one that is not UTF-8 is named by its number like any other malformed record.
    """
    try:
        data = read_ledger_bytes(path)
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", cause_first(exc, path)) from exc  # the cause survives the 400-char cut
    if data is None:
        return None
    every = records(data)
    for record in every:
        if record.sample is None:
            raise MeasureError(f"read {path}", f"line {record.number} is not a disk-runway sample: {record.error}")
    return [record.sample for record in every if record.sample is not None]


def exact_slope_per_hour(points: list[tuple[datetime, int]]) -> Fraction | None:
    """The EXACT least-squares slope in units per hour; ``None`` under :data:`MIN_SAMPLES` distinct instants.

    Instants and byte counts are fitted as :class:`fractions.Fraction` and never rounded, so every byte count the
    record accepts (up to 2**63 - 1) keeps its trend and the grade compares exact values."""
    if len({at for at, _ in points}) < MIN_SAMPLES:
        return None
    origin = points[0][0]
    xs = [Fraction((at - origin) // timedelta(microseconds=1), 3600 * 10**6) for at, _ in points]
    ys = [Fraction(value) for _, value in points]
    mean_x, mean_y = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mean_x) ** 2 for x in xs)
    return sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True)) / sxx


def distinct_points(window: list[Sample]) -> list[tuple[datetime, int]]:
    """ONE point per distinct instant, oldest first: the newest record at that instant by ledger order.

    The points fitted are exactly the measurements the row counts, so repeated readings at one instant never
    weight the fit."""
    latest = {s.at: s.free_bytes for s in window}
    return sorted(latest.items())


def last_hour_anchor(points: list[tuple[datetime, int]]) -> tuple[datetime, int]:
    """The reading in force an hour before the newest one: the newest point stamped at or before
    ``newest - RECENT``, else the oldest point (a window shorter than an hour is all recent).

    The donor took the first reading at or after the hour's start from readings about 15 minutes apart. This ledger
    is written about hourly, so that reading is usually the newest itself and no fall would ever be seen; the reading
    in force at the hour's start measures the same last hour at this cadence."""
    start = points[-1][0] - RECENT
    before = [point for point in points if point[0] <= start]
    return before[-1] if before else points[0]


def exact_rate_between(start: tuple[datetime, int], end: tuple[datetime, int]) -> Fraction:
    """The EXACT rate in units per hour from ``start`` to ``end``; ``ValueError`` unless ``start`` is earlier."""
    if start[0] >= end[0]:
        raise ValueError(f"disk runway: the reading at {start[0].isoformat()} is not before {end[0].isoformat()}")
    return Fraction(end[1] - start[1]) / Fraction((end[0] - start[0]) // timedelta(microseconds=1), 3600 * 10**6)


def slope_per_hour(points: list[tuple[datetime, int]]) -> float | None:
    """:func:`exact_slope_per_hour` rounded to a float once, for display only (never graded)."""
    exact = exact_slope_per_hour(points)
    return None if exact is None else float(exact)


def target(ctx: Context) -> str:
    warn, fail = ctx.board.disk_runway_warn_hours, ctx.board.disk_runway_fail_hours
    return (f"free disk lasts >= {warn} h before the floor at the 6 h least-squares fill rate; "
            f"WARN < {warn} h, FAIL < {fail} h or under the floor")


def reading(ctx: Context, newest: Sample) -> str:
    """``40.0 GiB free on /v at 11:00 Paris ... (floor 20 GiB)``: the measured free space and its floor."""
    return (f"{newest.free_bytes / GIB:.1f} GiB free on {newest.volume} at {ctx.when(newest.at)} "
            f"(floor {newest.floor_bytes / GIB:.0f} GiB)")


def recent(ctx: Context, series: list[Sample]) -> list[Sample]:
    """The ONE window every row path reports: the series' samples of the last :data:`WINDOW` before the board time,
    or its newest sample alone when none is that recent (a row then names that reading, never an empty window)."""
    return [s for s in series if ctx.now - WINDOW <= s.at] or series[-1:]


def _unmeasured(ctx: Context, path: Path, value: str, window: list[Sample] | None = None) -> Row:
    """An UNMEASURED row; with the :func:`recent` ``window`` it also names the newest reading and its floor.

    A newest reading under its floor (a stale one: a fresh one FAILs) adds :data:`RECLAIM`.
    """
    action = (f"restore the hourly sample of {path} by the job that writes it (docs/check_platform.md \"host\"); "
              f"free disk with /clean-disk and the reclaim tick if it falls")
    if window:
        newest = window[-1]
        value = f"{reading(ctx, newest)}; {value}"
        if newest.free_bytes < newest.floor_bytes:
            action += f"; {RECLAIM}"
    return Row(ROW_ID, SECTION, Status.UNMEASURED, value, target(ctx), (str(path),), action)


def _skipped(counts: tuple[tuple[int, str], ...]) -> str:
    return "".join(f"; {count} sample(s) {what} not fitted" for count, what in counts if count)


def select_series(ctx: Context, samples: list[Sample], host: str) -> Series:
    """``host``'s samples of the volume its newest sample at or before the board time read, oldest first."""
    eligible = [s for s in samples if s.at <= ctx.now]
    mine = sorted((s for s in eligible if s.host == host), key=lambda sample: sample.at)
    volume = mine[-1].volume if mine else None
    series = [s for s in mine if s.volume == volume]
    skipped = _skipped(((len(samples) - len(eligible), "dated after the board time"),
                        (len(eligible) - len(mine), "of other hosts"),
                        (len(mine) - len(series), f"of other volumes of {host}")))
    return Series(series, skipped)


def _grade(ctx: Context, newest: Sample, rate: Fraction, last_hour: Fraction) -> tuple[Status, str]:
    """(grade, the runway clause of the value) for an EXACT fitted ``rate`` and the EXACT ``last_hour`` rate, in
    bytes per hour, above the floor: PASS unless both fall, then graded at the slower of the two.

    The runway is an exact :class:`~fractions.Fraction` compared with the thresholds as Fractions; only the text
    rounds it to a float."""
    if rate >= 0:
        return Status.PASS, "not falling"
    if last_hour >= 0:
        return Status.PASS, "not falling over the last hour (a past drop, not a trend)"
    rate = max(rate, last_hour)
    since_newest_h = Fraction((ctx.now - newest.at) // timedelta(microseconds=1), 3600 * 10**6)
    hours = max(Fraction(0), Fraction(newest.free_bytes - newest.floor_bytes) / -rate - since_newest_h)
    board = ctx.board
    status = (Status.FAIL if hours < board.disk_runway_fail_hours else
              Status.WARN if hours < board.disk_runway_warn_hours else Status.PASS)
    return status, f"the {newest.floor_bytes / GIB:.0f} GiB floor {_runway_text(status, hours, board)}"


def _runway_text(status: Status, hours: Fraction, board: BoardConfig) -> str:
    """``in 5.3 h``; ``in < 6 h`` when rounding to one decimal would reach the threshold of the grade the row got.

    A FAIL or WARN runway is below its threshold by construction, so the text never shows a number at or past it."""
    shown = f"{float(hours):.1f}"
    limit = (board.disk_runway_fail_hours if status is Status.FAIL else
             board.disk_runway_warn_hours if status is Status.WARN else None)
    if limit is not None and float(shown) >= limit:
        return f"in < {limit:g} h"
    return f"in {shown} h"


def copies_clause(ctx: Context) -> str:
    """How many repository copies in the sessions' temp folders nothing needs, or ``""`` where none were listed."""
    path = ctx.home / COPIES
    if not path.exists():
        return ""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        last, at = record["history"][-1], datetime.fromtimestamp(record["at"], ctx.now.tzinfo)
        found, since = f"{last['free']} ({last['free_bytes'] / GIB:.1f} GiB)", last["again"]
        return (f"; repository copies in session temp folders nothing needs: {found} at {ctx.when(at)}, listed only; "
                f"{since['written']} of the {since['listed']} listed before were used again"
                + (f", {unknown} not looked at" if (unknown := since.get("unknown")) else ""))
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        return f"; the list of repository copies at {path} cannot be read: {type(exc).__name__}"


def _graded(ctx: Context, path: Path, window: list[Sample], status: Status, clause: str) -> Row:
    """The row for a fresh series: its newest reading, ``clause`` and its unmeasured growers, and unless PASS the
    fastest private growers of the window (``check_platform/disk_runway_growers.py``) before :data:`RECLAIM`."""
    newest = window[-1]
    top = top_clause(window, exact_slope_per_hour, MIN_SAMPLES) if status is not Status.PASS else ""
    action = "" if status is Status.PASS else f"{top}; {RECLAIM}" if top else RECLAIM
    value = f"{reading(ctx, newest)}; {clause}{unmeasured_clause(newest)}{copies_clause(ctx)}"
    return Row(ROW_ID, SECTION, status, value, target(ctx), (str(path),), action)


def runway_row(ctx: Context, path: Path, host: str) -> Row:
    samples = read_ledger(path)
    if not samples:
        return _unmeasured(ctx, path, f"no disk-runway ledger at {path}" if samples is None else f"{path} is empty")
    series = select_series(ctx, samples, host)
    if not series.samples:
        return _unmeasured(ctx, path, f"no sample of host {host} at or before the board time in {path}"
                                      f"{series.skipped}")
    newest, window = series.samples[-1], recent(ctx, series.samples)
    if ctx.now - newest.at > STALE_AFTER:
        return _unmeasured(ctx, path, f"newest sample of {newest.volume} on {host} ({ctx.when(newest.at)}) is older "
                                      f"than 2 h{series.skipped}", window)
    if newest.free_bytes < newest.floor_bytes:
        return _graded(ctx, path, window, Status.FAIL,
                       f"under the {newest.floor_bytes / GIB:.0f} GiB floor now ({newest.free_bytes} B free < "
                       f"{newest.floor_bytes} B floor){series.skipped}")
    points = distinct_points(window)
    rate = exact_slope_per_hour(points)
    if rate is None:
        return _unmeasured(ctx, path, f"{len(points)} sample(s) of {newest.volume} at distinct instants in the last "
                                      f"6 h; {MIN_SAMPLES} are needed{series.skipped}", window)
    anchor = last_hour_anchor(points)
    last_hour = exact_rate_between(anchor, points[-1])
    status, runway = _grade(ctx, newest, rate, last_hour)
    return _graded(ctx, path, window, status, f"{float(rate / GIB):+.2f} GiB/h over the last 6 h ({len(points)} "
                                              f"distinct instants), {float(last_hour / GIB):+.2f} GiB/h since "
                                              f"{ctx.when(anchor[0])}; {runway}{series.skipped}")


def collect(ctx: Context, hostname: Callable[[], str] = socket.gethostname) -> list[Row]:
    ledger = ctx.board.disk_runway_ledger
    if ledger is None:
        return [Row(ROW_ID, SECTION, Status.NA, "no ledger declared: check_platform.disk_runway_ledger is unset",
                    "no target")]
    return guarded(ROW_ID, SECTION, target(ctx), lambda: runway_row(ctx, resolve_path(ledger, ctx.home, file=True),
                                                                  hostname()))
