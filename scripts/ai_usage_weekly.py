"""The weekly server reading of the Claude live fit: ONE normalization of a weekly row into a
``WeeklyReading``, judged in isolation; nothing downstream reads the raw row."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import NamedTuple

from ai_usage_common import (
    NS,
    SERVER,
    UNKNOWN,
    Options,
    fallback_wording,
    freshness_problem,
    not_rfc3339,
    number_ns,
    percent,
    rfc3339_ns,
    shown,
)
from claude_usage_burn_calib import WEEK
from claude_usage_burn_fields import instant_ns_in_range
from claude_usage_burn_model import BurnError

WEEK_NS = int(WEEK.total_seconds()) * NS
# Below 5 % a fit is off by more than 20 % (one point of error); compared at float precision (the contract).
LIVE_FIT_MIN_PERCENT = 5.0

#: What one per-row step can raise; it makes that row ineligible, naming the error, never stopping its siblings.
ROW_ERRORS = (ArithmeticError, LookupError, TypeError, ValueError, RecursionError)


def weekly_server_rows(rows: list[dict]) -> list[dict]:
    """EVERY Claude weekly server row, whatever its fields: each is a candidate ``weekly_reading`` diagnoses."""
    return [r for r in rows if (r.get("provider"), r.get("kind"), r.get("window")) == ("claude", SERVER, "weekly")]


@dataclass(frozen=True)
class WeeklyReading:
    """A weekly server row once validated by ``weekly_reading``: the ONLY form the live fit reads."""

    account: str
    used_percent: float  # finite, in [0, 100]
    at_ns: int
    resets_ns: int | None
    reset_problem: str
    where: str

    @property
    def at(self) -> float:
        """The display instant, DERIVED from ``at_ns``: never a second field that could disagree with it."""
        return self.at_ns / NS


class Judged(NamedTuple):
    """One weekly candidate: its valid account (or None), its reading (None when unreadable), why it gives no
    live fit ("" when it gives one) and its malformed-input diagnostic ("" when valid)."""

    account: str | None
    reading: WeeklyReading | None
    reason: str
    malformed: str = ""


def weekly_account(row: dict) -> str:
    account = row.get("account")
    if not isinstance(account, str) or not account:
        raise ValueError(f"account {shown(account)} is not a non-empty string")
    return account


def weekly_reading(row: dict) -> WeeklyReading:
    """THE normalization of one weekly row, main's format or the internal one: each field validated (absent or
    None is the default, else the exact type), an unreadable one a ValueError naming it."""
    reset_problem, where = (text_field(row, name) for name in ("reset_problem", "where"))
    (at, _), (resets, problem) = paired_ns(row, "at", "at_ns"), paired_ns(row, "resets_at", "resets_ns")
    return WeeklyReading(weekly_account(row), percent(row.get("used_percent"), "used_percent"), at, resets,
                         problem if reset_problem == "" else reset_problem,
                         "an API caller's weekly row" if where == "" else where)


def text_field(row: dict, name: str) -> str:
    """A text field of a weekly row: absent or None is "" (the default: no problem, no named source); any other
    value must be a ``str``, else a ValueError naming it."""
    value = row.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{name} {shown(value)} is not a text")
    return value


def paired_ns(row: dict, shown_name: str, ns_name: str) -> tuple[int | None, str]:
    """An instant given as ``ns_name``, ``shown_name`` or both (agreeing to the microsecond), and why no reset."""
    exact, display = row.get(ns_name), row.get(shown_name)
    if exact is not None and (isinstance(exact, bool) or not isinstance(exact, int)):
        raise ValueError(f"{ns_name} {shown(exact)} is not an integer number of nanoseconds")
    if isinstance(display, bool) or (shown_name == "at" and isinstance(display, str)):
        raise ValueError(f"{shown_name} {shown(display)} is not an epoch number")
    derived = (None if display is None else rfc3339_ns(display, shown_name) if isinstance(display, str)
               else number_ns(display, shown_name))
    both = ns_name in row and shown_name in row
    if (both and (exact is None) != (derived is None)) or (
            exact is not None and derived is not None and abs(exact - derived) >= 1000):
        raise ValueError(f"{shown_name} {shown(display)} and {ns_name} {shown(exact)} are not the same instant to "
                         "the microsecond")
    if shown_name == "at" and exact is None and derived is None:
        raise ValueError("the row names no instant (at or at_ns)")
    instant = exact if exact is not None else derived
    if instant is not None and not instant_ns_in_range(instant):  # THE one range check
        raise ValueError(f"{ns_name} {shown(instant)} is not an instant between the years 2 and 9998 (UTC)")
    return instant, not_rfc3339(display, shown_name) if isinstance(display, str) and derived is None else ""


def judge_row(row: dict, options: Options, now_ns: int) -> Judged:
    """A candidate normalized AND judged IN ISOLATION, under one handler, so a bad row is merely ineligible; every
    reason names the row's source (``from``), the cause and the bounded value."""
    source = row_source(row)
    try:
        account = weekly_account(row)
    except ValueError as exc:
        why = f"the weekly row cannot be read (ValueError: {exc}), from {source}"
        return Judged(None, None, why, why)
    try:
        reading = weekly_reading(row)
        reason = unusable(reading, options, now_ns) or no_live_fit(reading, now_ns)
    except ROW_ERRORS as exc:
        why = f"the weekly row cannot be read ({type(exc).__name__}: {exc}), from {source}"
        return Judged(account, None, why, why)
    # A reset text that is no RFC 3339 is malformed input too, whatever else declines the reading.
    malformed = f"{reading.reset_problem}, from {source}" if reading.reset_problem else ""
    sourced = f"{reason}, from {source}" if reason and source not in reason else reason
    return Judged(account, reading, sourced, malformed)


def row_source(row: dict) -> str:
    """Where a weekly row came from, for its diagnostics: its ``where`` when that is a non-empty text, else the
    default label. It reads the one field without raising, whatever the row carries."""
    where = row.get("where")
    return where if isinstance(where, str) and where != "" else "an API caller's weekly row"


class Skipped(NamedTuple):
    """What the selection set aside: for the live-fit note, and for the one stderr warning line."""

    note: str
    warning: str


NOTHING_SKIPPED = Skipped("", "")


def skipped_of(judged: list[Judged], chosen: WeeklyReading | None, account: str, told: str = "") -> Skipped:
    """THE rule for what the selection sets aside: MALFORMED input is named in the note AND on stderr; a policy
    decline of VALID input is note-only."""
    relevant = [j for j in judged if j.account is None or j.account == account]
    aside = [text for text in (aside_text(j, chosen, told) for j in relevant) if text != ""]
    note = f"skipped {len(aside)} weekly reading(s): {'; '.join(aside)}" if aside else ""
    return Skipped(note, "\n".join(dict.fromkeys(j.malformed for j in relevant if j.malformed != "")))


def aside_text(judged: Judged, chosen: WeeklyReading | None, told: str) -> str:
    """How the note names one set-aside candidate ("" when not set aside): its reason and its malformed
    diagnostic, each unless already given, so neither cause hides the other."""
    newer = chosen is not None and judged.reading is not None and judged.reading.at_ns > chosen.at_ns
    if not (judged.malformed != "" or newer):
        return ""
    parts = [judged.reason] if judged.reason != "" and judged.reason != told else []
    if judged.malformed != "" and judged.malformed not in judged.reason:
        parts.append(f"malformed: {judged.malformed}")
    return ", and ".join(parts)


def recency(reading: WeeklyReading) -> tuple[int, float, int, str, str, str]:
    """The order of readings: the EXACT ``at_ns``; at the same nanosecond, the higher percent, then the later
    reset, then the texts, so the listing order never decides. Only validated fields are read."""
    resets = -1 if reading.resets_ns is None else reading.resets_ns
    return (reading.at_ns, reading.used_percent, resets, reading.account, reading.where, reading.reset_problem)


def accounts_seen(candidates: list[Judged]) -> list[str]:
    """The accounts of the candidates, for a diagnostic; one with no valid account is named with its reason."""
    return sorted({f"a row with no valid account ({j.reason})" if j.account is None else j.account
                   for j in candidates})


def unusable(row: WeeklyReading, options: Options, now_ns: int) -> str:
    """Why a weekly reading cannot be used now: stale (the reader's ``freshness_problem``) or dated after this clock."""
    stale = freshness_problem(row.where, row.at_ns, now_ns, options.claude_statusline_max_age)
    return stale or ("snapshot dated ahead of this clock" if row.at_ns > now_ns else "")


def no_live_fit(row: WeeklyReading, now_ns: int) -> str:
    """Why this usable weekly reading gives no live fit; empty when it gives one."""
    pct, at, resets = row.used_percent, row.at_ns, row.resets_ns
    if pct < LIVE_FIT_MIN_PERCENT:
        return (f"the server weekly reading {pct:g}% is below {LIVE_FIT_MIN_PERCENT:g}% (a week just begun: one "
                "point of rounding would move the fit by more than 20 %)")
    if row.reset_problem:
        return row.reset_problem
    if resets is None or not at < resets <= at + WEEK_NS:
        return (f"the reading names no weekly reset within the 7 days after it (resets_ns {shown(resets)}, at_ns "
                f"{at}), so no week start")
    return ""


@dataclass(frozen=True)
class LiveFit:
    """The fit one fresh server weekly reading gives, or why it gives none (``tokens_per_percent`` None)."""

    tokens_per_percent: float | None
    note: str
    partial: bool = False  # a failed weekly calculation (uncounted records, non-finite): the row is INCOMPLETE
    warning: str = ""  # one line per cause (a failed weekly READ, a malformed candidate): the CLI warns, exit unchanged
    # Why the weekly transcript read failed (hstack#4871). It marks the OUTPUT incomplete in the ``weekly_read`` field
    # and a text line, and is NOT ``partial``: "DECIDED: A. Keep exit 0" (hstack#4580, 2026-11-19) keeps the exit 0.
    weekly_read_why: str = ""


def live_fields(live: LiveFit | None) -> dict[str, str]:
    """The row's ``live_note`` and ``weekly_read_why`` (hstack#4871: a failed weekly read marks the output incomplete
    without ``partial``, so the exit stays 0), empty without a live plan."""
    return dict(live_note=live.note if live else "", weekly_read_why=live.weekly_read_why if live else "")


def with_skipped(live: LiveFit | None, skipped: Skipped) -> LiveFit | None:
    """``live`` with what the selection skipped: its note gains the skipped candidates, its warning the invalid ones
   , so neither is lost when another reading is used or main's row stands."""
    if live is None or skipped == NOTHING_SKIPPED:
        return live
    note = f"{live.note}; {skipped.note}" if skipped.note else live.note
    return replace(live, note=note, warning="\n".join(text for text in (live.warning, skipped.warning) if text))


def after(live: LiveFit | None, exc: Exception, what: str) -> Exception:
    """A later failure that KEEPS the live plan's earlier diagnostic (the week's read, the fallback): its cause is
    appended, never a replacement. With no plan, the failure itself."""
    return exc if live is None else BurnError(f"{live.note}; then {what} ({type(exc).__name__}: {exc})")


def without_weekly(rows: list[dict], options: Options) -> LiveFit | None:
    """Why no live fit when a snapshot gave a ``five_hour`` row and no usable weekly one (none, or its UNKNOWN row's
    cause); None when no slot was read (the snapshot's own UNKNOWN row is the reason)."""
    claude = [row for row in rows if row.get("provider") == "claude"]
    if not any(row.get("kind") == SERVER for row in claude):
        return None
    unread = next((row.get("note", "") for row in claude if row.get("kind") == UNKNOWN), "")
    why = f"its weekly reading is unreadable ({unread})" if unread else "it holds no weekly reading"
    return LiveFit(None, f"no live fit: the statusline snapshot: {why}; {fallback_wording(options)}")
