"""Constants, weights and the per-call tally types of the usage gauge."""

from __future__ import annotations

import argparse
import errno
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import BinaryIO
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

JsonObject = dict[str, object]

EXIT_OK = 0
EXIT_OVER = 1
EXIT_DATA = 2
EXIT_UNCALIBRATED = 3
EXIT_WARN = 4
EXIT_USAGE = 64

DEFAULT_ROOT = "~/.claude/projects"
DEFAULT_STATE_FILE = "~/.hstack/claude-usage-calibration.jsonl"
DEFAULT_SESSIONS_DIR = "~/.claude/sessions"
DEFAULT_HOURS = 3.0
# PROVENANCE: OPERATOR DIRECTIVE 2026-10-21 "burn only 0.5% of weekly limit max per hour".
DEFAULT_BUDGET_PERCENT_PER_HOUR = 0.5
# PROVENANCE: the seven_day rate-limit window; a limit record older than a week is stale.
LIMIT_LOOKBACK_HOURS = 168.0
# PROVENANCE: effective tokens per 1% of the WEEKLY limit at the DEFAULT Weights, fitted 2026-10-23
# with every consumer of the account, CI reviewers included (see Weights; ported from QTP #16184,
# hstack#3327). The gauge uses it, labelled as such, only until two clean readings give a measured
# rate, and never under overridden weights (whose scale it does not describe).
FITTED_TOKENS_PER_PERCENT = 3_400_000.0
# UNVALIDATED: slack so a file whose mtime lags its last line (clock skew) is still read.
MTIME_SLACK = timedelta(seconds=60)
TOP_SESSIONS = 5
TOP_CONSUMERS = 3  # UNVALIDATED: readability cap for `gauge --session` (what to cut first)
LABEL_MAX = 40  # UNVALIDATED: readability cap for session / subagent names in the text tables
MIN_SESSION_PREFIX = 4  # UNVALIDATED: shorter prefixes match unrelated sessions too easily
# PROVENANCE: coordinator brief 2026-10-22 ("--warn-fraction 0.8"); the wrap-up warning level.
DEFAULT_WARN_FRACTION = 0.8
SESSION_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SYNTHETIC_MODEL = "<synthetic>"
# A weight is 0 or within [MIN_WEIGHT, MAX_WEIGHT] (no subnormal totals, no class drowned in rounding).
MIN_WEIGHT, MAX_WEIGHT = Decimal("1e-9"), Decimal("1e6")
# The largest count one usage field may carry (far inside float range); a larger one is bad usage.
MAX_FIELD_TOKENS = 10**12
PARIS_ZONE_NAME = "Europe/Paris"


_DESCRIPTION = "Measure this Mac's Claude Code token burn against the operator's %/h budget."


class NotRegularFile(OSError):
    """A transcript or metadata path that is no regular file (a FIFO, a device, a directory): never read."""


class FileShrank(OSError):
    """A file read to its end held fewer bytes than its size at open: it was truncated while read."""


class RegularFile:
    """An open regular file that counts the bytes read: at its end, fewer than its size at open is ``FileShrank``
    naming the path, the size at open and the bytes read. Growth by appending is fine."""

    def __init__(self, handle: BinaryIO, path: Path, size: int) -> None:
        self.handle, self.path, self.size, self.read_bytes = handle, path, size, 0

    def __enter__(self) -> RegularFile:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self.handle.close()

    def fileno(self) -> int:
        return self.handle.fileno()

    def __iter__(self) -> Iterator[bytes]:
        for line in self.handle:
            self.read_bytes += len(line)
            yield line
        self._check_end()

    def read(self) -> bytes:
        data = self.handle.read()
        self.read_bytes += len(data)
        self._check_end()
        return data

    def _check_end(self) -> None:
        if self.read_bytes < self.size:
            raise FileShrank(f"shrank while it was read ({self.size} bytes at open, {self.read_bytes} read): "
                             f"{self.path}")


def open_regular(path: Path, follow_symlinks: bool = False) -> RegularFile:
    """THE open of a transcript, metadata or snapshot file: non-blocking, regular only, no symlink unless asked."""
    flags = os.O_RDONLY | os.O_NONBLOCK | (0 if follow_symlinks else os.O_NOFOLLOW)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP and not follow_symlinks:
            raise NotRegularFile(f"{path} is not a regular file (a symbolic link)") from exc
        raise
    try:
        status = os.fstat(fd)
        if not stat.S_ISREG(status.st_mode):
            raise NotRegularFile(f"{path} is not a regular file (mode {stat.filemode(status.st_mode)})")
        return RegularFile(os.fdopen(fd, "rb"), path, status.st_size)
    except BaseException:
        os.close(fd)
        raise


class BurnError(Exception):
    """A named, fatal data problem (exit 2). The message says which object broke."""


try:
    PARIS = ZoneInfo(PARIS_ZONE_NAME)
except ZoneInfoNotFoundError as exc:  # pragma: no cover - environment without tzdata
    raise BurnError(
        f"time zone {PARIS_ZONE_NAME} is not available on this host (install tzdata): {exc}"
    ) from exc


# --------------------------------------------------------------------------- weights


@dataclass(frozen=True)
class Weights:
    """Relative cost of each token class, input = 1."""

    # PROVENANCE: fitted 2026-10-23 (QTP #16184, hstack#3327) against six weekly-% readings since the
    # 10-21 reset (desktop samples and the claude.ai page) with every consumer's transcripts (the
    # operator's Mac, the Air, CI reviewers): weekly % = (input + cache_write + 5*output
    # + 0.0135*cache_read) / FITTED_TOKENS_PER_PERCENT, RMS 0.18 pt. The cache_read weight is
    # 0.0135 +- 0.0018. The 2026-10-22 set (cache_read 0, 2.9 M per point) was measured on one Mac
    # only; the older 1 / 1.25 / 0.1 / 5 (API price ratios) missed the readings by 2 pt per interval.
    input: float = 1.0
    cache_write: float = 1.0
    cache_read: float = 0.0135
    output: float = 5.0

    def describe(self) -> str:
        return (
            f"input={self.input:g} cache_write={self.cache_write:g} "
            f"cache_read={self.cache_read:g} output={self.output:g}"
        )


def parse_weights(text: str) -> Weights:
    """``input=1,cache_write=1.25,...``: unnamed classes keep the default."""
    values = asdict(Weights())
    for part in text.split(","):
        name, sep, raw = part.strip().partition("=")
        if not sep or name not in values:
            raise argparse.ArgumentTypeError(
                f"bad weight {bounded_repr(part)}: expected name=value with name in {sorted(values)}"
            )
        # Main's grammar first (``float``), then the EXACT value (float() rounds 1e-400 to 0).
        try:
            float(raw)
            exact = Decimal(raw)
        except (ValueError, InvalidOperation) as exc:
            raise argparse.ArgumentTypeError(f"weight {name} is not a number: {bounded_repr(raw)}") from exc
        # Any minus sign is refused, "-0" included: a weight is spelled non-negative.
        if not exact.is_finite() or exact.is_signed() or (exact != 0 and not MIN_WEIGHT <= exact <= MAX_WEIGHT):
            raise argparse.ArgumentTypeError(
                f"weight {name} must be 0 or between {MIN_WEIGHT:g} and {MAX_WEIGHT:g}, got {bounded_repr(raw)}")
        values[name] = float(exact)
    return Weights(**values)


def bounded_repr(value: object, limit: int = 40) -> str:
    """THE bounded repr of a rejected input in a diagnostic, cut to ``limit`` characters, or its type when it has
    no repr; it never raises (a diagnostic must never become the failure it reports)."""
    try:
        text = repr(value)
    except Exception:  # any repr failure is reported by type, never propagated
        return f"<a {type(value).__name__} too large to show>"
    return text if len(text) <= limit else f"{text[:limit - 3]}..."


def utf8_display(text: str) -> str:
    """THE display form of text that may hold a filesystem path: a surrogate-escaped byte (``os.fsdecode`` of a
    non-UTF-8 name) becomes its ``\\udcXX`` escape, so a strict UTF-8 stream never raises; everything else is
    unchanged. Data keeps the raw text; only what is shown passes here."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


USAGE_COUNTERS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def usage_field_counts(usage: JsonObject) -> tuple[int, int, int, int] | None:
    """(input, cache_write, cache_read, output); None if no known key; ValueError if bad."""
    if not any(key in usage for key in USAGE_COUNTERS):
        return None
    counts: list[int] = []
    for key in USAGE_COUNTERS:
        value = usage.get(key)
        if key not in usage:  # absent: zero, as on main; a present null is unreadable
            counts.append(0)
        elif value is None:
            raise ValueError(f"usage field {key} is null")
        elif isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_FIELD_TOKENS:
            raise ValueError(f"usage field {key} {bounded_repr(value)} is not an integer in [0, {MAX_FIELD_TOKENS}]")
        else:
            counts.append(value)
    return counts[0], counts[1], counts[2], counts[3]


# --------------------------------------------------------------------------- tallies


@dataclass(frozen=True)
class Call:
    """One API message after per-message merging."""

    ts: datetime
    project: str
    session: str
    role: str  # "main" | "subagent"
    agent: str  # subagent id; "" for the main context
    model: str
    input: int
    cache_write: int
    cache_read: int
    output: int
    # The distinct activity kinds of the message's tool calls (claude_usage_burn_kinds), for ``audit``.
    tool_kinds: tuple[str, ...] = ()


@dataclass
class Tally:
    calls: int = 0
    input: int = 0
    cache_write: int = 0
    cache_read: int = 0
    output: int = 0

    def add(self, call: Call) -> None:
        self.calls += 1
        self.input += call.input
        self.cache_write += call.cache_write
        self.cache_read += call.cache_read
        self.output += call.output

    def merge(self, other: Tally) -> None:
        self.calls += other.calls
        self.input += other.input
        self.cache_write += other.cache_write
        self.cache_read += other.cache_read
        self.output += other.output

    def effective(self, weights: Weights) -> float:
        return (
            self.input * weights.input
            + self.cache_write * weights.cache_write
            + self.cache_read * weights.cache_read
            + self.output * weights.output
        )

    def as_json(self, weights: Weights) -> JsonObject:
        return {
            "calls": self.calls,
            "input": self.input,
            "cache_write": self.cache_write,
            "cache_read": self.cache_read,
            "output": self.output,
            "effective": self.effective(weights),
        }


def _bump(groups: dict[str, Tally], key: str, call: Call) -> None:
    groups.setdefault(key, Tally()).add(call)


@dataclass
class Slice:
    """A tally plus its breakdown per model, per project and main vs subagent."""

    total: Tally = field(default_factory=Tally)
    by_model: dict[str, Tally] = field(default_factory=dict)
    by_project: dict[str, Tally] = field(default_factory=dict)
    by_role: dict[str, Tally] = field(default_factory=dict)

    def add(self, call: Call) -> None:
        self.total.add(call)
        _bump(self.by_model, call.model, call)
        _bump(self.by_project, call.project, call)
        _bump(self.by_role, call.role, call)

    def as_json(self, weights: Weights) -> JsonObject:
        def group(groups: dict[str, Tally]) -> JsonObject:
            return {k: t.as_json(weights) for k, t in sorted(groups.items())}

        return {
            "total": self.total.as_json(weights),
            "by_model": group(self.by_model),
            "by_project": group(self.by_project),
            "by_role": group(self.by_role),
        }


# --------------------------------------------------------------------------- scanning


@dataclass(frozen=True)
class LimitEvent:
    ts: datetime
    rate_limit_type: str
    status: str
    resets_at: datetime | None
    project: str
    session: str
    reset_problem: str = ""  # why a present resetsAt is no usable instant
    other_problems: str = ""  # the diagnoses of a record's NON-preferred limit sources, each named by its source



@dataclass
class ScanResult:
    calls: list[Call] = field(default_factory=list)
    limits: list[LimitEvent] = field(default_factory=list)
    files_full: int = 0
    files_limit_only: int = 0
    lines: int = 0
    skipped_malformed: int = 0
    skipped_bad_timestamp: int = 0
    skipped_bad_usage: int = 0
    duplicates_merged: int = 0
    partial_tail: int = 0  # an unterminated last line still being appended: not malformed (#3439)
    uncounted_at: list[str] = field(default_factory=list)
    partial_tail_at: list[str] = field(default_factory=list)
    first_error: str = ""  # the first uncounted record's exception, type and message
    # The (project, session) keys the scan counted usage for (main or subagent transcript).
    counted_sessions: set[tuple[str, str]] = field(default_factory=set)
    key_sessions: dict[tuple[str, str, str], set[tuple[str, str]]] = field(default_factory=dict)  # call -> loggers
    listed: list[Path] = field(default_factory=list)  # EVERY transcript the scan's ONE listing found
    other_meter_keys: set[tuple[str, str, str]] = field(default_factory=set)  # calls another meter's model logged

    def note_error(self, error: BaseException | None, *more: BaseException) -> None:
        """Keep the FIRST uncounted record's exception (type and message, cut to 120 characters) for the reports, and
        each further cause ``more`` found on the same record (the second was dropped)."""
        if error is not None and not self.first_error:
            self.first_error = "; ".join(f"{type(cause).__name__}: {str(cause)[:120]}" for cause in (error, *more))

    def sample(self, before: tuple[int, int], where: str) -> None:
        """Record ``where`` (file:line) when this line added an uncounted record or a partial tail (first five each),
        ``before`` being ``(uncounted(), partial_tail)`` ahead of it."""
        if self.uncounted() > before[0] and len(self.uncounted_at) < 5:
            self.uncounted_at.append(where)
        if self.partial_tail > before[1] and len(self.partial_tail_at) < 5:
            self.partial_tail_at.append(where)

    def scan_line(self) -> str:
        return utf8_display(
            f"scan: files={self.files_full} limit_only_files={self.files_limit_only} "
            f"lines={self.lines} skipped_malformed={self.skipped_malformed} "
            f"skipped_bad_timestamp={self.skipped_bad_timestamp} "
            f"skipped_bad_usage={self.skipped_bad_usage} "
            f"duplicates_merged={self.duplicates_merged} partial_tail={self.partial_tail}"
            + (f" first_error={self.first_error!r}" if self.first_error else "")
            + (f" first_at={self.uncounted_at[0]}" if self.uncounted_at else "")
            + (f" partial_tail_at={self.partial_tail_at[0]}" if self.partial_tail_at else "")
            + f" counted_sessions={len(self.counted_sessions)}"
        )

    def uncounted_report(self, what: str) -> str:
        """The stderr line that names where the uncounted records are (the first few) and the scan counters."""
        tail = (f"; {self.partial_tail} partial tail record(s) (a truncated last line, which may hold usage), at "
                f"{self.partial_tail_at}" if self.partial_tail else "")
        return (f"{what}: {self.uncounted()} uncounted record(s), first at {self.uncounted_at}{tail}; "
                f"{self.scan_line()}")

    def uncounted(self) -> int:
        """Records whose usage could not be counted, so a total read from this scan is only a lower bound."""
        return self.skipped_malformed + self.skipped_bad_timestamp + self.skipped_bad_usage
