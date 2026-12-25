"""Calibration readings: effective tokens per 1% of ONE account's weekly limit, inside ONE week.

Each login has its own weekly limit, and one machine changes login. So a reading carries the short name of its
account and counts that account's tokens only (:mod:`claude_usage_burn_owner`), and a rate comes from two readings
of the same account and week. A reading that names no account gives no rate.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_model import BurnError, JsonObject, Weights
from claude_usage_burn_report import _n
from claude_usage_burn_scan import _as_obj, _parse_line_ts, paris_label

#: The weekly limit resets once a week, so two readings at least this far apart always have a reset between them.
WEEK = timedelta(days=7)
#: An account's short name. No ``@`` and no space: an e-mail address is never stored.
_ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,39}")


def account_problem(name: str) -> str:
    """Why ``name`` cannot name an account, or ``""``; the refused text is not repeated (it may be an address)."""
    return "" if _ACCOUNT.fullmatch(name) else (
        "an account is a short name of at most 40 letters, digits, dots, dashes or underscores, never an "
        "e-mail address")


@dataclass(frozen=True)
class Reading:
    at: datetime
    weekly_percent: float
    effective_since_last: float | None
    weights: Weights
    # When the weekly limit next resets, as the usage view showed it at this reading (hstack#3327).
    week_resets_at: datetime | None = None
    # Effective tokens from the start of this reading's week (``week_resets_at`` minus 7 days) to the reading:
    # recorded on the first reading of a week, it pairs that reading with an implicit 0 % one (hstack#4560).
    effective_since_week_start: float | None = None
    account: str | None = None  # the short name of the login it was read on; None: recorded without a name


@dataclass(frozen=True)
class SegmentRate:
    readings: int
    first_percent: float
    last_percent: float
    effective: float
    delta_percent: float
    week: int = 0  # 1-based position among ALL the week segments, readings or not
    pairs: int = 0  # the pairs that CONTRIBUTED to the rate: a skipped pair (other weights, no delta) is not one

    @property
    def tokens_per_percent(self) -> float | None:
        return self.effective / self.delta_percent if self.delta_percent > 0 else None


@dataclass(frozen=True)
class Calibration:
    segments: list[SegmentRate]
    ignored_other_weights: int
    #: Consecutive readings a week or more apart: a reset certainly lies between them, so they start a new segment.
    week_gaps: tuple[tuple[datetime, datetime], ...] = ()
    weeks: int = 0  # how many week segments the readings fall into, the newest being the current week
    #: The weekly reset recorded in the newest segment: once it has passed with no reading since, that segment is
    #: last week, not the current one (hstack#4566).
    newest_reset: datetime | None = None
    as_of: datetime | None = None  # the instant the label describes: past ``newest_reset``, that segment has expired
    #: When the newest segment's week begins, KNOWN only from its recorded reset (minus 7 days): a report that ends
    #: before it describes no week of this fit (review of d65e7a825). Without a reset the start is unknown (the week
    #: may begin up to 7 days before its first reading), so no such judgment is made.
    newest_start: datetime | None = None
    account: str | None = None  # whose rate this is; None when no reading names an account

    @property
    def fit(self) -> SegmentRate | None:
        """The NEWEST week segment with a rate (hstack#4560). Weeks are never pooled: the tokens that move 1 % of
        the weekly limit differ by an order of magnitude from week to week, so an old week poisons the new one.
        No transcripts between readings (effective 0) is no rate, never "0 tokens per 1%"."""
        return next((s for s in reversed(self.segments) if (s.tokens_per_percent or 0) > 0), None)

    @property
    def tokens_per_percent(self) -> float | None:
        fit = self.fit
        return None if fit is None else fit.tokens_per_percent

    @property
    def source(self) -> str:
        """Which week the rate comes from, for every output that prints it."""
        fit = self.fit
        if fit is None:
            return "no week segment has a rate"
        # The pairs that gave the rate, never the readings minus one (hstack#4567), and whose they are.
        pairs = f"{fit.pairs} pair(s) of account {self.account}"
        expired = self.newest_reset is not None and self.as_of is not None and self.as_of >= self.newest_reset
        later = self.newest_start is not None and self.as_of is not None and self.as_of < self.newest_start
        if fit.week == self.weeks and later:
            return (f"LATER: week segment {fit.week} of {self.weeks}, {pairs}: it begins after the instant this report "
                    "ends, so the report's own week has no rate")
        if fit.week == self.weeks and not expired:
            return f"current week segment {fit.week} of {self.weeks}, {pairs}; older weeks are not pooled"
        if fit.week == self.weeks:
            return (
                f"EXPIRED: week segment {fit.week} of {self.weeks}, {pairs}: its recorded weekly reset has passed "
                "and the new week has no reading yet (`calibrate --weekly-percent P --week-resets-at T` records one)"
            )
        return (
            f"FALLBACK to week segment {fit.week} of {self.weeks}, {pairs}: the current week has no rate yet "
            "(one `calibrate --weekly-percent P --week-resets-at T` this week replaces it)"
        )

    @property
    def pairs(self) -> int:
        return sum(s.readings - 1 for s in self.segments)


def _week_segments(readings: Sequence[Reading]) -> list[list[Reading]]:
    """Consecutive readings of ONE week; a weekly reset between two readings starts a new segment.

    A reset is known four ways: a reading at or after the latest reset instant recorded in the segment, a
    LOWER weekly percent (hstack#3327), and a reading a full week after the previous one (hstack#3921). The
    second alone misses a reset that is followed by more usage than the week before had (5% Monday, reset
    Tuesday, 8% Thursday). The third catches that case when no reset instant was recorded.
    The fourth is a reading whose own reset instant puts the start of its week after the previous reading.
    """
    segments: list[list[Reading]] = []
    rollover: datetime | None = None
    for reading in readings:
        crossed = rollover is not None and reading.at >= rollover
        if not segments or crossed or _another_week(segments[-1][-1], reading):
            segments.append([])
            rollover = None
        segments[-1].append(reading)
        rollover = reading.week_resets_at or rollover
    return segments


def segment_reset(readings: Sequence[Reading]) -> datetime | None:
    """The weekly reset that applies to the LAST reading: the latest one recorded within its week segment.

    A later reading that omits ``week_resets_at`` does not forget a reset an earlier reading of the same week
    recorded (the same carry-over ``_week_segments`` uses to split weeks).
    """
    if not readings:
        return None
    last_segment = _week_segments(readings)[-1]
    return next((r.week_resets_at for r in reversed(last_segment) if r.week_resets_at is not None), None)


def _week_apart(previous: Reading, reading: Reading) -> bool:
    """ELAPSED time, in UTC: two Europe/Paris instants subtract as wall clock, so a DST change would move it."""
    return reading.at.astimezone(UTC) - previous.at.astimezone(UTC) >= WEEK


def _another_week(previous: Reading, reading: Reading) -> bool:
    began = None if reading.week_resets_at is None else reading.week_resets_at.astimezone(UTC) - WEEK
    return (reading.weekly_percent < previous.weekly_percent or _week_apart(previous, reading)
            or (began is not None and previous.at < began))


def opens_a_week(readings: Sequence[Reading], reading: Reading) -> bool:
    """Whether ``reading``, appended to ``readings``, is the first reading of its week."""
    return len(_week_segments([*readings, reading])[-1]) == 1


def _implicit_pair(first: Reading, weights: Weights) -> tuple[float, float] | None:
    """(effective, delta %) of the implicit pair, 0 % at the start of the week to ``first``, when ``first``
    carries its week's reset instant and the tokens since that week began (hstack#4560)."""
    if first.week_resets_at is None or first.effective_since_week_start is None or first.weights != weights:
        return None
    return first.effective_since_week_start, first.weekly_percent


def own_readings(readings: Sequence[Reading], account: str | None) -> list[Reading]:
    """The readings of ``account``, in order; none for an account that is not known (None)."""
    return [reading for reading in readings if account is not None and reading.account == account]


def _segment_rate(segment: list[Reading], weights: Weights, week: int) -> tuple[SegmentRate | None, int]:
    """The segment's pooled pairs, plus how many pairs were ignored (other weights / no delta)."""
    first = segment[0]
    implicit = _implicit_pair(first, weights)
    # A week-start baseline recorded under other weights is one more ignored pair, like any other.
    has_baseline = first.week_resets_at is not None and first.effective_since_week_start is not None
    ignored = int(has_baseline and implicit is None)
    usable_effective, usable_delta = implicit or (0.0, 0.0)
    used = int(implicit is not None)
    for previous, reading in zip(segment, segment[1:], strict=False):
        if reading.weights != weights or reading.effective_since_last is None:
            ignored += 1
        else:
            used += 1
            usable_effective += reading.effective_since_last
            usable_delta += reading.weekly_percent - previous.weekly_percent
    readings = len(segment) + (implicit is not None)
    if readings < 2:
        return None, ignored
    start_percent = 0.0 if implicit else first.weekly_percent
    rate = SegmentRate(readings, start_percent, segment[-1].weekly_percent, usable_effective, usable_delta, week,
                       pairs=used)
    return rate, ignored


def compute_calibration(readings: Sequence[Reading], weights: Weights, as_of: datetime | None = None,
                        account: str | None = "") -> Calibration:
    """Pool one account's consecutive readings per week segment; a lower reading (week reset) starts a new one.
    ``as_of`` is the instant the label describes (a reading just recorded, a gauge's now); without one, no expiry is
    judged. ``account`` is whose rate is wanted: None is a login that is not known, so no rate; left out, it is the
    newest reading's account."""
    if account == "":
        account = readings[-1].account if readings else None
    readings = own_readings(readings, account)
    segments: list[SegmentRate] = []
    ignored = 0
    weeks = _week_segments(readings)
    for week, segment in enumerate(weeks, 1):
        rate, skipped = _segment_rate(segment, weights, week)
        ignored += skipped
        if rate is not None:
            segments.append(rate)
    gaps = tuple((a.at, b.at) for a, b in zip(readings, readings[1:], strict=False) if _week_apart(a, b))
    reset = segment_reset(readings)
    start = reset - WEEK if reset is not None else None
    return Calibration(segments, ignored, gaps, len(weeks), reset, as_of, start, account)


def _weights_from_record(raw: JsonObject, where: str) -> Weights:
    values = asdict(Weights())
    if set(raw) != set(values):
        raise BurnError(f"{where}: 'weights' must have exactly the keys {sorted(values)}")
    for name in values:
        value = raw[name]
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise BurnError(f"{where}: weight {name} is not a number")
        values[name] = float(value)
    return Weights(**values)


def _reading_from_line(line: str, where: str) -> Reading:
    """One calibration record; every malformed field is a named BurnError."""
    try:
        loaded: object = json.loads(line)
    except ValueError as exc:
        raise BurnError(f"{where} is not valid JSON: {exc}") from exc
    obj = _as_obj(loaded)
    if obj is None:
        raise BurnError(f"{where} is not a JSON object")
    at = _parse_line_ts(obj.get("at"))
    percent = obj.get("weekly_percent")
    since = obj.get("effective_tokens_since_last_calibration")
    raw_weights = _as_obj(obj.get("weights"))
    if at is None:
        raise BurnError(f"{where}: 'at' is missing or not a timezone-aware ISO instant")
    if isinstance(percent, bool) or not isinstance(percent, int | float):
        raise BurnError(f"{where}: 'weekly_percent' is missing or not a number")
    if since is not None and (isinstance(since, bool) or not isinstance(since, int | float)):
        raise BurnError(f"{where}: 'effective_tokens_since_last_calibration' is not a number")
    if raw_weights is None:
        raise BurnError(f"{where}: 'weights' is missing")
    weights = _weights_from_record(raw_weights, where)
    rollover = _optional_rollover(obj, at, where)
    from_start = obj.get("effective_tokens_since_week_start")
    if from_start is not None and (isinstance(from_start, bool) or not isinstance(from_start, int | float)):
        raise BurnError(f"{where}: 'effective_tokens_since_week_start' is not a number")
    since = None if since is None else float(since)
    return Reading(at, float(percent), since, weights, rollover, None if from_start is None else float(from_start),
                   _optional_account(obj, where))


def _optional_account(obj: JsonObject, where: str) -> str | None:
    """The recorded account; None in a reading recorded before accounts were kept."""
    account = obj.get("account")
    if account is not None and (not isinstance(account, str) or account_problem(account)):
        raise BurnError(f"{where}: 'account' is not a short name (letters, digits, dots, dashes, underscores)")
    return account


def _optional_rollover(obj: JsonObject, at: datetime, where: str) -> datetime | None:
    """A recorded weekly reset instant; one at or before its own reading would split every pair."""
    raw = obj.get("week_resets_at")
    if raw is None:
        return None
    rollover = _parse_line_ts(raw)
    if rollover is None or rollover <= at:
        raise BurnError(f"{where}: 'week_resets_at' must be a timezone-aware ISO instant after 'at'")
    return rollover


def load_readings(path: Path) -> list[Reading]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise BurnError(f"cannot read calibration file {path}: {exc}") from exc
    readings: list[Reading] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = f"calibration file {path} line {lineno}"
        reading = _reading_from_line(line, where)
        if readings and reading.at <= readings[-1].at:
            raise BurnError(f"{where}: readings must be in strictly increasing 'at' order")
        readings.append(reading)
    return readings


def append_reading(path: Path, reading: Reading) -> None:
    record: JsonObject = {
        "at": reading.at.isoformat().replace("+00:00", "Z"),
        "weekly_percent": reading.weekly_percent,
        "effective_tokens_since_last_calibration": reading.effective_since_last,
        "weights": asdict(reading.weights),
    }
    if reading.week_resets_at is not None:
        record["week_resets_at"] = reading.week_resets_at.isoformat().replace("+00:00", "Z")
    if reading.effective_since_week_start is not None:
        record["effective_tokens_since_week_start"] = reading.effective_since_week_start
    if reading.account is not None:
        record["account"] = reading.account
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:
        raise BurnError(f"cannot append to calibration file {path}: {exc}") from exc


def _segment_line(index: int, segment: SegmentRate, percents: bool) -> str:
    rate = segment.tokens_per_percent
    outcome = (
        f"=> {_n(rate)} effective tokens per 1%"
        if rate is not None
        else "=> no rate (weekly % did not advance in this segment)"
    )
    span = f" weekly {segment.first_percent:g}% -> {segment.last_percent:g}%" if percents else ""
    return f"  segment {index}: readings={segment.readings}{span} effective={_n(segment.effective)} {outcome}"


def calibration_lines(calibration: Calibration, weights: Weights, *, percents: bool = True) -> list[str]:
    """The per-segment and pooled rate lines; ``percents=False`` leaves out each segment's weekly percents, so a
    desktop-history import prints no sample value."""
    lines = [_segment_line(index, segment, percents) for index, segment in enumerate(calibration.segments, 1)]
    lines.extend(
        f"  week_gap: {paris_label(first)} -> {paris_label(second)} is "
        f"{(second.astimezone(UTC) - first.astimezone(UTC)) / timedelta(hours=1):.0f} h apart: a weekly reset "
        "lies between them, so that pair is not fitted"
        for first, second in calibration.week_gaps
    )
    if calibration.ignored_other_weights:
        lines.append(
            f"  ignored_pairs={calibration.ignored_other_weights} (recorded under other weights "
            f"or with no baseline; current weights: {weights.describe()})"
        )
    pooled = calibration.tokens_per_percent
    if pooled is None:
        lines.append(
            f"calibration: no rate yet for account {calibration.account or 'not recorded'} (need two readings of "
            "that account in one week, with the % advancing"
            " and transcript usage between them)"
        )
    else:
        lines.append(
            f"calibration: {_n(pooled)} effective tokens per 1% weekly "
            f"({calibration.source}; "
            f"a lower bound: other machines and the web app move the % without moving transcripts)"
        )
    return lines
