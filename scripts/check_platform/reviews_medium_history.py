"""The weekly record behind the trend of ``review_medium_inflow``.

The verdict window holds 7 days, and the row grades the trend across weeks. Each online run records its reading under
the ISO week of the board's time zone; a later run of the week replaces it. ``--offline`` reads and never writes.
One file beside the board's cache: ``{repo: {"<YYYY>-W<ww>": {"mediums": n, "reviews": n, "at": "<instant>"}}}``.
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo

from check_platform.context import Context, state_dir
from check_platform.rows import MeasureError

FILE_NAME = "review-medium-inflow-weeks.json"
#: The weeks the trend shows, the current one included.
TREND_WEEKS = 4
_ONE_WEEK = timedelta(weeks=1)


@dataclass(frozen=True)
class Week:
    """One week's 7-day reading: own MEDIUMs, and the reviews (never 0) they came from."""

    week: str
    mediums: int
    reviews: int

    @property
    def per_review(self) -> Fraction:
        return Fraction(self.mediums, self.reviews)

    @property
    def monday(self) -> date:
        return datetime.strptime(f"{self.week}-1", "%G-W%V-%u").date()


def week_of(ctx: Context) -> str:
    year, week, _ = ctx.now.astimezone(ZoneInfo(ctx.board.timezone)).isocalendar()
    return f"{year}-W{week:02d}"


def path_for(ctx: Context) -> Path:
    return state_dir(ctx.board, ctx.home) / FILE_NAME


def _count(entry: object, key: str, least: int) -> int:
    value = entry.get(key) if isinstance(entry, dict) else None
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise ValueError(f"{key} is {value!r}, not a count of at least {least}")
    return value


def _held(path: Path, repo: str) -> tuple[dict[str, object], dict[str, object]]:
    """The whole record and this repository's weeks in it; no file is an empty record."""
    try:
        whole = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        whole = {}
    except (OSError, ValueError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}; delete it to restart the trend") from exc
    weeks = whole.setdefault(repo, {}) if isinstance(whole, dict) else None
    if not isinstance(weeks, dict):
        raise MeasureError(f"read {path}", f"it holds no object of weeks for {repo}; delete it to restart the trend")
    return whole, weeks


def _weeks(path: Path, held: dict[str, object], repo: str) -> list[Week]:
    """The recorded weeks, oldest first; a malformed one is named, never skipped."""
    weeks = []
    for key, entry in held.items():
        try:
            week = Week(key, _count(entry, "mediums", 0), _count(entry, "reviews", 1))
            weeks.append((week.monday, week))
        except ValueError as exc:
            raise MeasureError(f"read {path}", f"week {key!r} of {repo} is {entry!r:.120}: {exc}; remove that week "
                               "from the file") from exc
    return [week for _, week in sorted(weeks, key=lambda item: item[0])]


def load(ctx: Context) -> list[Week]:
    """Every recorded week of this repository, oldest first."""
    path = path_for(ctx)
    return _weeks(path, _held(path, ctx.repo)[1], ctx.repo)


def _replace(path: Path, whole: dict[str, object]) -> None:
    fd, tmp = tempfile.mkstemp(prefix=f".{FILE_NAME}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(whole, handle, indent=2, sort_keys=True)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def record(ctx: Context, week: Week) -> None:
    """Write ``week`` over an earlier reading of the same week, under a lock and by a renamed temporary file."""
    path = path_for(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{FILE_NAME}.lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        whole, held = _held(path, ctx.repo)
        _weeks(path, held, ctx.repo)  # an unreadable record is named, never written over
        held[week.week] = {"mediums": week.mediums, "reviews": week.reviews, "at": ctx.now.isoformat()}
        _replace(path, whole)


def trend(weeks: list[Week], current: Week) -> list[Week]:
    """The readings of the :data:`TREND_WEEKS` calendar weeks that end with the current one, oldest first. A week
    without a reading is absent, never filled."""
    start = current.monday - (TREND_WEEKS - 1) * _ONE_WEEK
    return [*(week for week in weeks if start <= week.monday < current.monday), current]


def rising_two_weeks(weeks: list[Week]) -> bool:
    """Whether the figure rose in each of the last two weeks: three readings of three consecutive calendar weeks."""
    if len(weeks) < 3:
        return False
    first, second, third = weeks[-3:]
    consecutive = second.monday - first.monday == third.monday - second.monday == _ONE_WEEK
    return consecutive and first.per_review < second.per_review < third.per_review
