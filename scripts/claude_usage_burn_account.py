"""The account line of every ``gauge``: the account %/h and the hours of weekly limit left at that rate (hstack#4315).

OPERATOR RULING 2026-11-14 ~15:05 Paris: the burn tool reports the audit and the account rate.
The account rate sits BESIDE the per-session figure (the 2026-10-22 ruling that every comparable figure is per
session stands); it never replaces it. "Account" here is every transcript under the root, i.e. THIS Mac: other
machines and the web app move the weekly percentage without moving these transcripts, so the rate is a lower bound.

The hours left (``account_runway``, the one derivation for this line, its JSON and the agent gate) come from the
server's own percent and steps in the status line file (``claude_usage_burn_direct``) when that file is fresh and not
another login's. Otherwise they need the last weekly reading recorded by ``calibrate`` (the state file): its percent,
plus what this Mac burned since it, taken from 100. With neither the hours read ``unknown``; there is no guess.
A recorded reading is usable for ``FRESH`` only, and only for the login in use.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

from claude_usage_burn_aggregate import aggregate
from claude_usage_burn_calib import WEEK, Reading, own_readings, segment_reset
from claude_usage_burn_direct import Direct, direct_reading
from claude_usage_burn_model import LIMIT_LOOKBACK_HOURS, Call, Tally, Weights
from claude_usage_burn_owner import own_calls
from claude_usage_burn_report import _n
from claude_usage_burn_scan import paris_label, scan
from claude_usage_burn_who import login_account, namer

#: Founders' decision, 2026-12-23 (real numbers, none stale): past a day, a reading no longer says what is left.
FRESH = timedelta(hours=24)


def login_calls(calls: Sequence[Call], root: Path) -> Sequence[Call]:
    """The calls of the login in use; every call when this machine does not say which login that is."""
    login = login_account()
    return calls if login is None else _own_or_unnamed(calls, root, login)


def _own_or_unnamed(calls: Sequence[Call], root: Path, account: str) -> Sequence[Call]:
    """``account``'s calls and those of sessions that name no account, whose number is said: they may be another's."""
    kept, _, unnamed = own_calls(calls, root, account, namer())
    if unnamed:
        print(f"gauge account line: {unnamed} of {len(kept)} call(s) counted for account {account} are of sessions "
              f"that name no account, under {root}", file=sys.stderr)
    return kept


def login_readings(readings: Sequence[Reading]) -> tuple[list[Reading], str]:
    """(the login's own readings, ""), or ([], why) when none of the recorded ones is known to be the login's."""
    if not readings:
        return [], "no weekly reading recorded (run `calibrate --weekly-percent P --week-resets-at T`)"
    login, last = login_account(), readings[-1]
    own = own_readings(readings, login)
    if own:
        return own, ""
    whose = f"is of account {last.account}" if last.account else "does not say which account it is of"
    wanted = f"account {login}" if login else "the login in use, which this machine does not name"
    return [], f"no weekly reading of {wanted}: the last one ({paris_label(last.at)}) {whose}"


def usable_reading(readings: Sequence[Reading], weights: Weights, now: datetime) -> tuple[Reading | None, str]:
    """(the last reading, "") when it is under a day old, of the login in use, of the current week and at these
    weights, else (None, why)."""
    readings, why = login_readings(readings)
    if not readings:
        return None, why
    last = readings[-1]
    if now < last.at:
        return None, f"the last reading ({paris_label(last.at)}) is after the reference instant {paris_label(now)}"
    known_reset = segment_reset(readings)
    if known_reset is not None and now >= known_reset:
        reset = paris_label(known_reset)
        return None, f"the last reading ({paris_label(last.at)}) predates the weekly reset at {reset}"
    if now.astimezone(UTC) - last.at.astimezone(UTC) >= WEEK:
        return None, f"the last reading ({paris_label(last.at)}) is a week old or more"
    if now.astimezone(UTC) - last.at.astimezone(UTC) > FRESH:
        return None, f"not measured since {paris_label(last.at)}"
    if last.weights != weights:
        return None, "the last reading was recorded under other weights"
    return last, ""


def percent_used_now(
    reading: Reading, root: Path, weights: Weights, now: datetime, rate: float
) -> tuple[float, int]:
    """(the weekly percent now, transcript records since the reading that could not be counted).

    The percent is the reading plus what this Mac's transcripts burned since it on the reading's own account; with
    uncounted records it is only a lower bound, so the caller must not turn it into hours left.
    """
    result = scan(root, reading.at, now, reading.at)
    calls = _own_or_unnamed(result.calls, root, reading.account) if reading.account else result.calls
    since = Tally()
    for call in calls:
        since.add(call)
    if result.uncounted():
        print(result.uncounted_report("gauge account line (records since the last reading)"), file=sys.stderr)
    return reading.weekly_percent + since.effective(weights) / rate, result.uncounted()


def hours_left(percent_per_hour: float, used_percent: float) -> float:
    """The hours until 100 % at ``percent_per_hour``: 0 once reached, infinite when nothing burns (one formula for the
    account line and the agent gate's runway guard)."""
    remaining = 100.0 - used_percent
    if remaining <= 0:
        return 0.0
    return math.inf if percent_per_hour <= 0 else remaining / percent_per_hour


def hours_left_text(percent_per_hour: float, used_percent: float) -> str:
    """The hours until 100 % at ``percent_per_hour``."""
    hours = hours_left(percent_per_hour, used_percent)
    if hours == 0.0:
        return "0 h (the weekly limit is reached)"
    if math.isinf(hours):
        return "no limit at 0 %/h (nothing burned in the window)"
    return f"{hours:.1f} h ({100.0 - used_percent:.1f}% left)"


class Burn(NamedTuple):
    """The login's percent per hour by this machine's transcripts; None, with ``why``, when they cannot say."""

    per_hour: float | None
    why: str = ""


def scanned_burn(root: Path, weights: Weights, rate: float | None, hours: float, now: datetime) -> Burn:
    """The burn over the last ``hours``: one scan of every transcript under ``root``, minutes on a busy machine."""
    if rate is None:
        return Burn(None, "no general weekly-limit fit (run `calibrate` first)")
    start = now - timedelta(hours=hours)
    result = scan(root, start, now, now - timedelta(hours=LIMIT_LOOKBACK_HOURS))
    if result.uncounted():
        return Burn(None, f"{result.uncounted()} transcript record(s) of the account window could not be counted, so "
                          "the account rate is only a lower bound")
    burned = aggregate(login_calls(result.calls, root), start, now).window.total.effective(weights)
    return Burn(burned / hours / rate)


@dataclass(frozen=True)
class Runway:
    """The account line's runway as numbers: ``hours_left`` at ``per_hour`` with ``used`` percent spent, against
    ``to_reset``, the hours to the weekly limit's next renewal. A figure nothing backs is None, with ``why`` (never a
    guess). ``source`` says which reading it is and how old; ``server`` that the server's own figure was used;
    ``weaker`` what of the server's figures could not be used, though the runway stands."""

    hours_left: float | None
    to_reset: float | None
    why: str = ""
    per_hour: float | None = None
    used: float | None = None
    source: str = ""
    server: bool = False
    weaker: str = ""

    def runs_out(self) -> bool:
        """True when the limit is spent BEFORE the renewal; an unknown runway never does."""
        return self.hours_left is not None and self.to_reset is not None and self.hours_left < self.to_reset


def _hours_to(instant: datetime, now: datetime) -> float:
    return (instant.astimezone(UTC) - now.astimezone(UTC)) / timedelta(hours=1)


def _server_runway(direct: Direct, burn: Callable[[], Burn], hours: float, now: datetime) -> Runway:
    """The runway of the server's figure; the transcripts are asked only when its steps give no rate."""
    to_reset, used, source = _hours_to(direct.now.resets_at, now), direct.now.used, direct.source(now)
    if direct.per_hour is not None:
        source += f"; rate from the server's own steps over the last {hours:g} h"
        weaker = f"a part of the history was not read ({direct.rate_why})" if direct.rate_why else ""
        return Runway(hours_left(direct.per_hour, used), to_reset, "", direct.per_hour, used,
                      "; ".join(filter(None, (source, weaker))), True, weaker)
    burned = burn()
    if burned.per_hour is None:
        return Runway(None, None, f"{burned.why}; {direct.rate_why}", None, used, source, True)
    weaker = f"rate from this Mac's transcripts ({direct.rate_why})"
    return Runway(hours_left(burned.per_hour, used), to_reset, "", burned.per_hour, used, f"{source}; {weaker}", True,
                  weaker)


def _recorded_runway(root: Path, readings: Sequence[Reading], weights: Weights, rate: float | None,
                     burn: Callable[[], Burn], now: datetime) -> Runway:
    """The runway of the last reading ``calibrate`` recorded. Nothing is scanned when no reading can back it."""
    reading, why = usable_reading(readings, weights, now)
    if reading is None:
        return Runway(None, None, why)
    burned = burn()
    if burned.per_hour is None or rate is None:
        return Runway(None, None, burned.why)
    used, bad = percent_used_now(reading, root, weights, now, rate)
    if bad:
        return Runway(None, None, f"{bad} transcript record(s) since the last reading could not be counted")
    source = (f"last reading of account {reading.account}: {reading.weekly_percent:g}% at {paris_label(reading.at)} "
              f"({-_hours_to(reading.at, now):.1f} h ago), {used:.1f}% now; this Mac only")
    left, renewal = hours_left(burned.per_hour, used), segment_reset(login_readings(readings)[0])
    if renewal is None:
        return Runway(left, None, "the last reading records no weekly reset instant", burned.per_hour, used, source)
    return Runway(left, _hours_to(renewal, now), "", burned.per_hour, used, source)


#: What a runway from the last recorded reading rests on when this Mac's status line writes no file.
NO_STATUS_LINE = "no status line file in use; the last recorded reading and this Mac's transcripts"


def account_runway(root: Path, readings: Sequence[Reading], weights: Weights, rate: float | None,
                   burn: Callable[[], Burn], hours: float, now: datetime) -> Runway:
    """The hours of weekly limit left and the hours to the renewal: from the server's own figure when it can be used,
    else from the last recorded reading, with the reason the server's was not. ``burn`` gives the transcripts' rate
    over ``hours`` and is called only when it is needed."""
    direct, unused = direct_reading(readings, now, hours)
    if direct is not None:
        return _server_runway(direct, burn, hours, now)
    runway = _recorded_runway(root, readings, weights, rate, burn, now)
    if not unused:
        return replace(runway, weaker=NO_STATUS_LINE)
    note = f"status line file not used: {unused}"
    return replace(runway, why=runway.why and f"{runway.why}; {note}",
                   source=runway.source and f"{runway.source}; {note}", weaker=note)


def _left_text(runway: Runway) -> str:
    """The end of the ``account:`` line: the hours left and what they rest on."""
    if runway.per_hour is None or runway.used is None:
        reason = "; ".join(filter(None, (runway.why, runway.source)))
        return f"weekly limit left at that rate: unknown ({reason})"
    rate = f"the account's {runway.per_hour:.2f} %/h" if runway.server else "that rate"
    return f"weekly limit left at {rate}: {hours_left_text(runway.per_hour, runway.used)}; {runway.source}"


def account_lines(
    root: Path, readings: Sequence[Reading], weights: Weights, rate: float | None,
    hours: float, now: datetime, effective: float, sessions: int, uncounted: int = 0,
) -> list[str]:
    """The ``account:`` line: the rate over the gauge's window and the hours of weekly limit left."""
    head = f"account (this Mac, {sessions} active session(s))"
    per_hour = None if uncounted or rate is None else effective / hours / rate
    missing = "this Mac's %/h is unknown"
    runway = account_runway(root, readings, weights, rate, lambda: Burn(per_hour, missing), hours, now)
    if uncounted:
        return [f"{head}: INCOMPLETE: {uncounted} transcript record(s) in the last {hours:g} h could not be "
                f"counted, so {missing}; {_left_text(runway)}"]
    if per_hour is None:
        return [f"{head}: UNCALIBRATED: {_n(effective / hours)} effective tokens/h over the last {hours:g} h; "
                f"{_left_text(runway)}"]
    return [f"{head}: {per_hour:.2f} %/h over the last {hours:g} h; {_left_text(runway)}"]
