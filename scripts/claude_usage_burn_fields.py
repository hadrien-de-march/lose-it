"""Field rules shared by every reader of transcripts, metadata, snapshots and weekly rows: ONE
instant range, and identifiers that are non-empty text, with a present value never read as an absent one."""

from __future__ import annotations

import math
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_model import BurnError, JsonObject, LimitEvent, ScanResult, bounded_repr

#: The years every instant read must lie in, INCLUSIVE (``datetime`` holds 1 to 9999; windows reach 8 days back,
#: Paris 2 h ahead).
INSTANT_YEARS = (2, 9998)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
QUOTA_LIMITS, API_ERROR_PARAMS, RATE_LIMIT_INFO, RATE_LIMIT_TYPE = (
    "quotaLimits", "apiErrorParams", "rate_limit_info", "rateLimitType")
#: Every key a limit source is reached by: ``limit_source`` reads them, and the scanner's limit-only prefilter
#: admits any line holding one of them (or a ``\u`` escape), so the two can never diverge.
LIMIT_SOURCE_KEYS = (QUOTA_LIMITS, API_ERROR_PARAMS, RATE_LIMIT_INFO, RATE_LIMIT_TYPE)


def instant_in_range(moment: datetime) -> bool:
    """THE instant-range check: the instant's UTC year is within ``INSTANT_YEARS``, both years whole."""
    return INSTANT_YEARS[0] <= moment.astimezone(UTC).year <= INSTANT_YEARS[1]


def instant_ns_in_range(ns: int) -> bool:
    """``instant_in_range`` of integer nanoseconds since the epoch; one too far to represent is out of range."""
    try:
        moment = _EPOCH + timedelta(microseconds=ns // 1000)
    except OverflowError:
        return False
    return instant_in_range(moment)


def field_path(obj: object, key: str) -> str:
    """``key`` as a diagnostic names it: under its object's path when the object is a lazy view that has one
    (``claude_usage_lazy_read.ReadObject``), else the key alone."""
    path = getattr(obj, "path", None)
    return f"{path}.{key}" if isinstance(path, str) else key


def present_text(obj: JsonObject, key: str, default: str) -> str:
    """An identifier field: ``default`` when the key is ABSENT; a present value must be a non-empty text (an explicit
    null, another type or "" is a ValueError naming the field), never a silent key."""
    if key not in obj:
        return default
    value = obj[key]
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field_path(obj, key)} {bounded_repr(value)} is not a non-empty text")
    return value


# THE fraction and offset ending a line timestamp, read here: by Python version fromisoformat overflows, moves or drops
# offset fields, and it truncates both fractions.
_ZONE = re.compile(r"(?:[.,](\d+))?(?:[Zz]|([+-])(\d\d)(?::?(\d\d)(?::?(\d\d)(?:[.,](\d+))?)?)?)\Z", re.ASCII)
_NINES = str.maketrans("0123456789", "9876543210")


def parse_line_ts(value: object, errors: list[BaseException] | None = None) -> datetime | None:
    """An ISO timestamp WITH an offset as UTC within ``INSTANT_YEARS`` (so every zone printed can show it); else
    None, why appended to ``errors`` (every refusal: a non-text, no offset, a parse error, out of range)."""
    try:  # OverflowError: an instant such as 0001-01-01T00:00:00+01:00 has no UTC datetime
        if not isinstance(value, str):
            raise ValueError(f"timestamp {bounded_repr(value)} is not a text")
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError(f"timestamp {bounded_repr(value)} has no UTC offset")
        moment = _exact_utc(value, parsed)
        if not instant_in_range(moment):
            raise ValueError(f"timestamp {bounded_repr(value)} is outside the years {INSTANT_YEARS}")
        return moment
    except (ValueError, OverflowError) as exc:
        if errors is not None:
            errors.append(exc)
        return None


def _exact_utc(value: str, parsed: datetime) -> datetime:
    """The UTC instant of ``value`` (``parsed``: fromisoformat's reading), floored ONCE from both exact
    fractions; a ValueError unless an offset in range ends it."""
    match = _ZONE.search(value)
    if match is None:
        raise ValueError(f"timestamp {bounded_repr(value)}: its UTC offset is not Z or +-HH[:MM[:SS[.f]]]")
    hours, minutes, seconds = (int(part or 0) for part in match.groups()[2:5])
    if not (hours < 24 and minutes < 60 and seconds < 60):
        raise ValueError(f"timestamp {bounded_repr(value)}: its UTC offset is out of range")
    extra = match[1][6:] if match[1] and _is_fraction(value, match.start(), match[1], parsed) else ""
    time, zone = f"{parsed.microsecond:06d}{extra}", match[6] or ""
    size = max(len(time), len(zone), 6)
    time, zone = time.ljust(size, "0"), zone.ljust(size, "0")
    wall = parsed.replace(tzinfo=None, microsecond=0)
    offset = timedelta(hours=hours, minutes=minutes, seconds=seconds, microseconds=int(zone[:6]))
    if match[2] == "-":  # the wall time is behind UTC: wall + offset, a carry when the parts past 1 us sum to 1 us
        wall, carry = wall + offset, int(time[6:] > zone[6:].translate(_NINES))
    else:
        wall, carry = wall - offset, -int(time[6:] < zone[6:])
    return (wall + timedelta(microseconds=int(time[:6]) + carry)).replace(tzinfo=UTC)


def _is_fraction(value: str, start: int, digits: str, parsed: datetime) -> bool:
    """Whether ``.<digits>`` at ``start`` is the time's fraction, not a separator: without it the text reads as
    the same whole second, its microsecond the first six."""
    try:
        rest = datetime.fromisoformat(value[:start] + value[start + 1 + len(digits):])
    except ValueError:
        return False
    return rest == parsed.replace(microsecond=0) and parsed.microsecond == int(digits[:6].ljust(6, "0"))


#: Above this an epoch number is read as milliseconds, else as seconds.
EPOCH_MS_FROM = 10**12


def epoch_instant(value: int | float) -> datetime | None:
    """An epoch number (milliseconds above ``EPOCH_MS_FROM``) as a UTC instant; None for a bool. An integer is
    EXACT (integer ``timedelta``, no float division); a float keeps ``fromtimestamp``. Out of range raises."""
    if isinstance(value, bool):
        return None
    # The whole units are added with integer arithmetic and only the fraction is converted, so an int, an integral
    # float and a fractional one keep every microsecond they denote (reviews of 3f1369b6e and ea2bcab38:
    # 253370764799000.5 read .000488Z). A non-finite float raises here, and the caller reports it.
    unit = timedelta(milliseconds=1) if value > EPOCH_MS_FROM else timedelta(seconds=1)
    whole = math.trunc(value)  # toward zero, so the signed remainder keeps its precision (review of 7f7ffe8d5)
    return _EPOCH + unit * whole + unit * (value - whole)


def reset_of(found: JsonObject) -> tuple[datetime | None, str]:
    """A limit event's reset and, when a PRESENT value (a null included) is no usable instant, why; never raises."""
    if "resetsAt" not in found:
        return None, ""
    value = found["resetsAt"]
    errors: list[BaseException] = []  # the parser's own reason for a text it refuses (review of 7f7ffe8d5)
    try:
        moment = epoch_instant(value) if isinstance(value, int | float) else parse_line_ts(value, errors)
    except (OverflowError, OSError, ValueError):
        moment = None
    if moment is not None and instant_in_range(moment):
        return moment, ""
    why = f": {errors[0]}" if errors else ""
    return None, (f"{field_path(found, 'resetsAt')} {bounded_repr(value)} is not an instant between the years "
                  f"{INSTANT_YEARS[0]} and {INSTANT_YEARS[1]} (UTC){why}")


class MalformedRead(Exception):
    """A value an extractor READ that strict JSON decoding refuses (``claude_usage_label_json.ReadObject``): counted
    malformed for that extractor's output alone, never caught as a ValueError inside it."""


def limit_source(obj: JsonObject, key: str) -> tuple[str, object] | None:
    """The limit source ``key`` names, read; None when there is none. A present null or non-object
    ``apiErrorParams`` is a source; an object without ``rate_limit_info`` is another API error."""
    if key not in obj:
        return None
    found = obj[key]
    if key == QUOTA_LIMITS or not isinstance(found, dict):
        return key, found
    return (f"{API_ERROR_PARAMS}.{RATE_LIMIT_INFO}", found[RATE_LIMIT_INFO]) if RATE_LIMIT_INFO in found else None


#: One source's extracted limit: its type, status, reset and reset problem, EXACT (escaped only where shown).
LimitFields = tuple[str, str, datetime | None, str]


def source_fields(name: str, found: object) -> LimitFields | None:
    """One limit source's fields, from the decoded object alone (None: it names no ``rateLimitType``); a malformed
    source is a ValueError naming it."""
    if not isinstance(found, dict):
        raise ValueError(f"{name} {bounded_repr(found)} is not an object")
    if RATE_LIMIT_TYPE not in found:
        return None
    try:
        kind, status = present_text(found, RATE_LIMIT_TYPE, ""), present_text(found, "status", "unknown")
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc
    return kind, status, *reset_of(found)


def extract_limits(obj: JsonObject,
                   sources: tuple[str, ...] | None = None) -> list[tuple[str, LimitFields | ValueError]]:
    """THE limit extraction: each source (``quotaLimits``, then ``apiErrorParams``) judged on its OWN, its fields
    or its problem; a record carries a limit exactly when this is non-empty."""
    extracted: list[tuple[str, LimitFields | ValueError]] = []
    for key in (QUOTA_LIMITS, API_ERROR_PARAMS) if sources is None else sources:  # ``sources``: those a line can feed
        try:
            source = limit_source(obj, key)
            fields = None if source is None else source_fields(*source)
        except (ValueError, MalformedRead) as exc:
            extracted.append((key, exc if isinstance(exc, ValueError) else ValueError(str(exc))))
            continue
        extracted += [] if source is None or fields is None else [(source[0], fields)]
    return extracted


def limit_event(fields: LimitFields, ts: datetime, where: tuple[str, str]) -> LimitEvent:
    kind, status, resets, problem = fields
    return LimitEvent(ts=ts, rate_limit_type=kind, status=status, resets_at=resets, reset_problem=problem,
                      project=where[0], session=where[1])


#: One failure of a record's extraction: the ``ScanResult`` counter it counts in, and its error.
RecordFailure = tuple[str, BaseException]
RECORD_COUNTERS = ("skipped_malformed", "skipped_bad_timestamp", "skipped_bad_usage", "partial_tail")


def count_record(result: ScanResult, failures: list[RecordFailure], where: str) -> None:
    """THE one place a record (or an unreadable file) is counted: at most ONCE, in its FIRST failure's counter,
    with that failure's error and ``where``."""
    if not failures:
        return
    counter, error = failures[0]
    if counter not in RECORD_COUNTERS:
        raise ValueError(f"record failure counter {counter!r} is not one of {RECORD_COUNTERS}")
    before = (result.uncounted(), result.partial_tail)
    setattr(result, counter, getattr(result, counter) + 1)
    if counter != "partial_tail":  # every cause is named, the record counted once
        result.note_error(error, *(cause for _, cause in failures[1:]))
    result.sample(before, where)


def _transcript_dir(root: Path, path: Path) -> bool:
    """Whether a ``*.jsonl`` directory entry sits at a TRANSCRIPT position: a symbolic link always does;
    otherwise not a project (depth 1) and holding no entries."""
    if path.is_symlink():
        return True
    if len(path.relative_to(root).parts) == 1:
        return False
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return True  # unreadable: recorded, so its open names it


def list_transcripts(root: Path) -> list[Path]:
    """THE listing the scan and the label lookup share: EVERY entry under ``root`` at a TRANSCRIPT position."""
    if not root.is_dir():
        raise BurnError(f"transcript root {root} is not a readable directory")
    errors: list[OSError] = []
    found: list[Path] = []
    walked: list[Path] = []  # ``*.jsonl`` directories below a project, walked into as levels
    for dirpath, dirs, names in os.walk(root, onerror=errors.append):
        found.extend(Path(dirpath) / n for n in names if n.endswith(".jsonl"))
        for path in (Path(dirpath) / n for n in dirs if n.endswith(".jsonl")):
            if _transcript_dir(root, path):
                found.append(path)
            elif len(path.relative_to(root).parts) > 1:
                walked.append(path)
    if errors:  # the first in the SORTED order the scan reads, never the walk's own order
        first = min(errors, key=lambda error: str(error.filename))
        raise BurnError(f"cannot list transcript directory under {root}: {first} ({len(errors)} unlistable)")
    # one walked into that holds no transcript was a transcript position
    return sorted(found + [path for path in walked if not any(path in item.parents for item in found)])
