"""Shared shapes of ``ai_usage``: provider options, reading rows, and the source-kind vocabulary.

A reading row is a plain dict so it serialises as-is (``--json``) and other tools can consume ``read_all``:
``provider``, ``account``, ``window``, ``kind``, ``at`` (epoch seconds), ``used_percent`` (None = UNKNOWN),
``resets_at`` (epoch or None), ``where`` (how it was read) and, once the history is applied, ``burn``.

``kind`` says how much to trust the percentage: ``server`` is read from the provider, ``fitted`` is calibrated
from local tokens, ``uncalibrated`` is raw tokens only, ``unknown`` is a failed read with its reason in ``note``.
"""

from __future__ import annotations

import argparse
import math
import os
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from claude_usage_burn_labels import LabelSet
from claude_usage_burn_model import bounded_repr, open_regular, parse_weights
from claude_usage_json_prefix import refuse_non_json, safe_text, strict_json, strict_utf8

SERVER, FITTED, UNCALIBRATED, UNKNOWN = "server", "fitted", "uncalibrated", "unknown"
# A session's group: an interactive SESSION, or a CI one-shot run (codex exec, grok -p, unnamed claude -p).
SESSION, CI = "session", "ci"
# Where a Claude row's tokens-per-weekly-% scale comes from: a LIVE fit's %/h is an estimate, never graded.
SCALE_LIVE, SCALE_REPO, SCALE_EXPLICIT = "live", "repo", "explicit"
# An explicit tokens-per-weekly-% scale is between these (real fits are millions; 1e-308 made every rate infinite).
SCALE_MIN, SCALE_MAX = 1.0, 1e15
DEFAULT_HISTORY = "~/.hstack/ai-usage/readings.jsonl"
HISTORY_ENV = "HSTACK_AI_USAGE_HISTORY"
TOLERANCE_PCT = 1.0  # each server reading is within one point of the true percentage (whole-point rounding)


@dataclass(frozen=True)
class Options:
    """Everything a provider needs; every path, binary and calibration is configuration, never a constant."""

    timeout: float = 20.0
    codex_sources: str = "~/.config/hstack/codex-usage-sources.json"
    grok_sources: str = "~/.config/hstack/grok-usage-sources.json"
    codex_bin: str = field(default_factory=lambda: os.environ.get("HSTACK_CODEX_BIN", "codex"))
    grok_bin: str = field(default_factory=lambda: os.environ.get("HSTACK_GROK_BIN", "grok"))
    claude_root: str = "~/.claude/projects"
    claude_sessions_dir: str = "~/.claude/sessions"
    claude_statusline: str = field(default_factory=lambda: os.environ.get("HSTACK_CLAUDE_STATUSLINE_FILE", ""))
    claude_account: str = "claude"
    claude_tokens_per_percent: float | None = None  # None: the repo fit at default weights, else UNCALIBRATED
    claude_weights: str = ""  # "input=1,cache_write=1,cache_read=0.0135,output=5"; empty = repo default
    claude_statusline_max_age: float = 900.0
    providers: tuple[str, ...] = ("codex", "claude", "grok")

    def __post_init__(self) -> None:
        """Every number an API caller passes is validated here, once, at entry, as the CLI's
        ``positive`` validates its flags: finite and positive."""
        explicit = self.claude_tokens_per_percent
        for name, value in (("timeout", self.timeout), ("claude_statusline_max_age", self.claude_statusline_max_age),
                            ("claude_tokens_per_percent", 1.0 if explicit is None else explicit)):
            number = isinstance(value, (int, float)) and not isinstance(value, bool)
            try:  # an integer too large for a float is refused by the same named error
                valid = number and math.isfinite(float(value)) and value > 0
            except OverflowError:
                valid = False
            if not valid:
                raise ValueError(f"Options.{name} {shown(value)} is not a finite positive number")
        if explicit is not None and not SCALE_MIN <= explicit <= SCALE_MAX:
            raise ValueError(f"Options.claude_tokens_per_percent {shown(explicit)} is not between {SCALE_MIN:g} and "
                             f"{SCALE_MAX:g} effective tokens per weekly %")
        try:  # the weights too, by the one parser the CLI flag uses: finite, and 0 or >= MIN_WEIGHT
            if self.claude_weights:
                parse_weights(self.claude_weights)
        except argparse.ArgumentTypeError as exc:
            raise ValueError(f"Options.claude_weights {shown(self.claude_weights)}: {exc}") from exc


def history_path(explicit: str | None = None) -> Path:
    return expanded(explicit or os.environ.get(HISTORY_ENV) or DEFAULT_HISTORY, "history file")


def expanded(configured: str, what: str) -> Path:
    """``configured`` with ``~`` expanded; a ``~user`` naming no user is a ValueError naming the configured text."""
    try:
        return Path(configured).expanduser()
    except RuntimeError as exc:
        raise ValueError(f"{what} {configured!r}: cannot expand '~': {exc}") from exc


def shown(value: object) -> str:
    """A value as an error message quotes it: the ONE bounded repr (``bounded_repr``), which never raises."""
    return bounded_repr(value)


def no_slot_text(limits: object) -> str:
    """Why a snapshot gave no slot row: no ``rate_limits`` object, or one with no known slot (its keys named)."""
    if not isinstance(limits, dict):
        return "has no rate_limits object"
    return f"rate_limits has no {' or '.join(SNAPSHOT_SLOTS)} slot (its keys: {shown(sorted(map(str, limits)))})"


def label_problem(labels: LabelSet) -> str:
    """Why the session names are incomplete ("" when every label source was read), naming the counts and the
    first failure's file and error, so the named/CI split is never a silent figure."""
    meta, lines = labels.meta_files_malformed, labels.transcript_lines_malformed
    if meta == 0 and lines == 0:
        return ""
    return (f"session names: {meta} sessions metadata file(s) and {lines} transcript name line(s) unreadable, the "
            f"first {safe_text(labels.first_problem, 2000)}; a session named only there counts as CI, so the session "
            "and CI figures may be wrong")


def finite(value: object) -> tuple[object, int]:
    """``value`` with each non-finite float, at any dict depth, made None (UNKNOWN), and how many: no inf or nan."""
    if isinstance(value, float) and not math.isfinite(value):
        return None, 1
    if not isinstance(value, dict):
        return value, 0
    cleaned = {key: finite(item) for key, item in value.items()}
    return {key: item for key, (item, _) in cleaned.items()}, sum(count for _, count in cleaned.values())


# PRECISION CONTRACT of the live fit. Its window boundaries are exact to the MICROSECOND, the
# transcript scanner's resolution (transcripts record milliseconds): a record in the same microsecond as a boundary
# counts as AT that boundary, at a start as at an end. Server percentages are compared at float precision, after
# their exact parse. A reset given as text is read exactly ONLY in canonical RFC 3339 (``RFC3339``); any other
# spelling, even one ``fromisoformat`` accepts, is no usable reset. Below those resolutions nothing is promised.
# Internally an instant is integer nanoseconds, converted once at its entry (``st_mtime_ns``, a JSON number as
# ``Decimal``, RFC 3339 digits) and FLOORED to the scanner's microsecond when a window is handed to it.
NS = 10**9
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
# The 5 h and weekly windows reset within 7 days of any reading; a day of margin, and nothing further is a window.
RESET_BOUND_NS = 8 * 86400 * NS
# Canonical RFC 3339: YYYY-MM-DD[Tt ]HH:MM:SS[.f](Z|+HH:MM), every part fixed-width, ASCII digits only.
RFC3339 = re.compile(r"(\d{4})-(\d\d)-(\d\d)[Tt ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(?:Z|([+-])(\d\d):(\d\d))",
                     re.ASCII)
# A snapshot's mtime may lead this clock by this much (server row only; the live fit refuses any lead).
CLOCK_SKEW_NS = 60 * NS
SECOND = timedelta(seconds=1)


def floor_us_ns(ns: int) -> datetime:
    """A window boundary for the microsecond scanner, start or end: the nanoseconds FLOORED to their microsecond,
    so a record in that microsecond counts as at the boundary (the precision contract)."""
    return EPOCH + timedelta(microseconds=ns // 1000)


def clock_ns(now: float) -> int:
    """An observation time given as a float (``time.time()``) in nanoseconds, floored."""
    return math.floor(Fraction(now) * NS)


def number_ns(value: object, what: str) -> int:
    """A JSON epoch number (``Decimal`` or ``int``) in nanoseconds, floored from its exact value (``Fraction``);
    beyond 1e16 s no instant is in reach, which also bounds the arithmetic."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal, float)):
        raise ValueError(f"{what} {shown(value)} is neither an epoch number nor an ISO instant")
    if isinstance(value, int):
        return value * NS
    number = Decimal(value)  # exact, a float included
    if not number.is_finite() or number.adjusted() >= 16:
        raise ValueError(f"{what} {shown(value)} is not a finite instant within reach (|epoch| < 1e16 s)")
    if number.adjusted() < -10:  # below a nanosecond in size: its floor needs no arithmetic
        return 0 if number >= 0 else -1
    return math.floor(Fraction(number) * NS)


def rfc3339_ns(value: str, what: str) -> int | None:
    """A canonical RFC 3339 instant in nanoseconds, floored once; None for any other spelling, even one
    ``fromisoformat`` accepts. An out-of-range field is a ValueError naming it."""
    match = RFC3339.fullmatch(value)
    if match is None:
        return None
    try:
        wall = (datetime(*(int(part) for part in match.groups()[:6])) - EPOCH.replace(tzinfo=None)) // SECOND
        if match[9] is not None and not (int(match[9]) < 24 and int(match[10]) < 60):
            raise ValueError("its UTC offset is out of range")
    except ValueError as exc:
        raise ValueError(f"{what} {shown(value)} is not an RFC 3339 instant: {exc}") from exc
    offset = 0 if match[8] is None else (int(match[9]) * 3600 + int(match[10]) * 60) * (1 if match[8] == "+" else -1)
    return (wall - offset) * NS + int((match[7] or "")[:9].ljust(9, "0"))


def slot_reset(limit: dict, at_ns: int, what: str) -> tuple[int | None, str]:
    """A slot's ``resets_at``: ABSENT is no reset; a PRESENT null, or any value ``reset_ns`` refuses, is no reset with
    its named reason: an unusable reset drops only the reset, never the slot's percent (as main)."""
    if "resets_at" not in limit:
        return None, ""
    if limit["resets_at"] is None:
        return None, f"{what} null is no reset instant"
    try:
        return reset_ns(limit["resets_at"], at_ns, what)
    except ValueError as exc:
        return None, str(exc)


def reset_ns(value: object, at_ns: int, what: str) -> tuple[int | None, str]:
    """THE reset validation, both slots: ``(nanoseconds or None, why unusable)``; absent: None and ""; else a
    canonical RFC 3339 instant within 8 days of the reading, a refusal naming field and value."""
    if value is None:
        return None, ""
    ns = rfc3339_ns(value, what) if isinstance(value, str) else number_ns(value, what)
    if ns is None:
        return None, not_rfc3339(value, what)
    if abs(ns - at_ns) > RESET_BOUND_NS:
        raise ValueError(f"{what} {shown(value)} is not an instant within {RESET_BOUND_NS // (86400 * NS)} days of "
                         "the reading")
    return ns, ""


def not_rfc3339(value: object, source: str) -> str:
    """THE diagnostic of a reset text that is not canonical RFC 3339, on the snapshot and the row path alike: its
    source (the field), the reason and the bounded value."""
    return f"{source}: reset is not RFC 3339 ({shown(value)})"


def _iso(epoch: float) -> str:
    try:  # never raises on a file mtime
        return datetime.fromtimestamp(epoch, UTC).isoformat(timespec="seconds")
    except (OverflowError, ValueError, OSError):
        return f"<invalid instant {epoch!r}>"


def freshness_problem(path: object, mtime_ns: int, now_ns: int, max_age: float) -> str:
    """Why the snapshot written at ``mtime_ns`` is no fresh reading at ``now_ns`` (empty when it is); one dated
    ahead of this clock by more than ``CLOCK_SKEW_NS`` is refused, never re-dated."""
    age_ns = now_ns - mtime_ns
    if age_ns < -CLOCK_SKEW_NS:
        return (f"{path} mtime {_iso(mtime_ns / NS)} is later than the observation time {_iso(now_ns / NS)} (more "
                f"than {CLOCK_SKEW_NS // NS} s ahead); a snapshot from the future is no reading")
    if age_ns > Fraction(max_age) * NS:
        return f"{path} is {age_ns / NS / 60:.0f} min old (max {max_age / 60:.0f}); no fresh statusline reading"
    return ""


def read_snapshot(path: Path) -> tuple[int, str]:
    """The snapshot's mtime and text from ONE open file, never a separate lookup an atomic replace
    could move on; a file whose mtime or size changes while it is read is refused as unstable."""
    with open_regular(path, follow_symlinks=True) as handle:  # a configured file: a link to it is followed
        before = os.fstat(handle.fileno())
        data = handle.read()
        after = os.fstat(handle.fileno())
    if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
        raise ValueError(f"{path} changed while it was read (mtime or size moved): unstable read, no reading")
    return before.st_mtime_ns, strict_utf8(data)  # integer nanoseconds, as the filesystem stores it


def snapshot_limits(text: str) -> object:
    """The snapshot's ``rate_limits``, every JSON number parsed exactly as a ``Decimal``. A number beyond Decimal's
    range is a ``NonJson`` marker, refused with the one slot holding it."""
    try:
        # Integers too (int() refuses 4,300+ digits): as Decimals they reach their own slot's checks.
        loaded = strict_json(text, exact=True)  # THE strict decode; NaN and Infinity never pass a slot
    except RecursionError as exc:  # a deeply nested document: the decoder's own recursion limit
        raise ValueError(f"the JSON nests too deeply to parse ({type(exc).__name__})") from exc
    refuse_non_json(outside_slots(loaded), "snapshot")  # outside a slot: the whole document is not acceptable
    return loaded.get("rate_limits")


#: The statusline snapshot's slots: a marker inside one refuses that slot only (``refuse_non_json`` per slot).
SNAPSHOT_SLOTS = ("five_hour", "seven_day")


def outside_slots(loaded: object) -> object:
    """The snapshot document with the slots' own values left out: a ``NaN``, ``Infinity`` or duplicate key in what
    remains is outside every slot, so it makes EVERY slot of the snapshot unusable."""
    limits = loaded.get("rate_limits") if isinstance(loaded, dict) else None
    if not isinstance(limits, dict):
        return loaded
    return {**loaded, "rate_limits": {k: v for k, v in limits.items() if k not in SNAPSHOT_SLOTS}}


def scale_source(options: Options) -> str | None:
    """Where ``scale_for``'s scale comes from: the explicit value, the repo fit, or None (custom weights: none)."""
    if options.claude_tokens_per_percent:
        return SCALE_EXPLICIT
    return None if options.claude_weights else SCALE_REPO


def fallback_wording(options: Options) -> str:
    """What a row with no live fit actually uses, from ``scale_source``, never assumed to be the repo fit."""
    return {SCALE_REPO: "the repo fit is used", SCALE_EXPLICIT: "the explicit --claude-tokens-per-percent is used",
            None: "custom weights have no repo fit, so the figures are UNCALIBRATED effective tokens"}[
        scale_source(options)]


def fit_text(fit: float) -> str:
    """A live fit shown so it reproduces the rate: whole tokens with separators from 10,000 up, else 4 significant
    digits, so a fit below 0.5 never reads 0."""
    return f"{fit:,.0f}" if fit >= 10_000 else f"{fit:.4g}"


def make_row(provider: str, account: str, window: str, kind: str, at: float, **extra: object) -> dict:
    """A reading row; unset measures are None (UNKNOWN), never zero."""
    row: dict = dict(provider=provider, account=account, window=window, kind=kind, at=at, used_percent=None,
                     resets_at=None, where="", note="")
    row.update(extra)
    return row


def slot_object(value: object, where: str) -> dict:
    """A snapshot slot as the object it must be, with no NaN or Infinity anywhere in it: anything else is a
    ValueError naming the value and the expected shape (a list raised a bare TypeError)."""
    refuse_non_json(value, where)
    if not isinstance(value, dict):
        raise ValueError(f"{where} {shown(value)} is not an object with used_percentage and resets_at")
    return value


def percent(value: object, what: str) -> float:
    """A server-reported percentage: a finite number in [0, 100]. Anything else is refused by name, so it is
    never trusted as a reading nor recorded to the history (hstack#3442). An integer too large for a float is
    refused the same way, never an OverflowError without the field."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):  # Decimal: the snapshot's JSON
        raise ValueError(f"{what} {shown(value)} is not a finite number")
    try:
        finite = math.isfinite(value)
    except (OverflowError, ValueError):  # a huge integer; a signalling-NaN Decimal
        finite = False
    if not finite:
        raise ValueError(f"{what} {shown(value)} is not a finite number")
    if not 0 <= value <= 100:
        raise ValueError(f"{what} {shown(value)} is outside [0, 100]")
    return float(value)


def unknown_row(provider: str, account: str, at: float, reason: str) -> dict:
    """A provider that could not be read says so; it never disappears and is never zero."""
    return make_row(provider, account, "-", UNKNOWN, at, note=reason)


def window_name(minutes: object) -> str:
    if minutes == 10080:
        return "weekly"
    if minutes == 300:
        return "5h"
    return f"{minutes}min" if isinstance(minutes, int) else "unknown window"


def session_display_keys(keys: Iterable[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """The shown name of each FULL ``(project, session)`` key: the session id, as on main, unless the same id is
    in more than one project, where it is ``project/session``."""
    keys = list(keys)
    ids = Counter(session for _project, session in keys)
    return {(project, session): session if ids[session] == 1 else f"{project}/{session}" for project, session in keys}
