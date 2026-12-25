"""The account line of every ``gauge``: the account %/h and the hours of weekly limit left at that rate (hstack#4315).

OPERATOR RULING 2026-11-14 ~15:05 Paris, "Burn reporting: what should the burn tool do?": "Audit + account rate".
The account rate sits BESIDE the per-session figure (the 2026-10-22 ruling that every comparable figure is per
session stands); it never replaces it. "Account" here is every transcript under the root, i.e. THIS Mac: other
machines and the web app move the weekly percentage without moving these transcripts, so the rate is a lower bound.

The hours left need the last weekly reading recorded by ``calibrate`` (the state file): its percent, plus what this
Mac burned since it, taken from 100. With no usable reading the hours read ``unknown``; there is no guess.
A reading is usable for ``FRESH`` only, and only for the login in use.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_calib import WEEK, Reading, own_readings, segment_reset
from claude_usage_burn_model import Call, Tally, Weights
from claude_usage_burn_owner import own_calls
from claude_usage_burn_report import _n
from claude_usage_burn_scan import paris_label, scan
from claude_usage_burn_who import login_account, namer

#: Founders' decision, 2026-12-23 ("none stale, real numbers"): past a day, a reading no longer says what is left.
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


@dataclass(frozen=True)
class Runway:
    """The account line's runway as numbers: ``hours_left`` at the account rate against ``to_reset``, the hours to the
    weekly limit's next renewal. Both are None, with ``why``, when no usable weekly reading backs them (never a
    guess)."""

    hours_left: float | None
    to_reset: float | None
    why: str = ""

    def runs_out(self) -> bool:
        """True when the limit is spent BEFORE the renewal; an unknown runway never does."""
        return self.hours_left is not None and self.to_reset is not None and self.hours_left < self.to_reset


def account_runway(root: Path, readings: Sequence[Reading], weights: Weights, rate: float,
                   per_hour: float, now: datetime) -> Runway:
    """The ``account:`` line's hours left at ``per_hour`` (the account %/h) and the hours to the renewal, from the same
    usable reading and the same percent-used-now the line prints."""
    reading, why = usable_reading(readings, weights, now)
    renewal = segment_reset(login_readings(readings)[0])
    if reading is None or renewal is None:
        return Runway(None, None, why or "the last reading records no weekly reset instant")
    used, bad = percent_used_now(reading, root, weights, now, rate)
    if bad:
        return Runway(None, None, f"{bad} transcript record(s) since the last reading could not be counted")
    to_reset = (renewal.astimezone(UTC) - now.astimezone(UTC)) / timedelta(hours=1)
    return Runway(hours_left(per_hour, used), to_reset)


def account_lines(
    root: Path, readings: Sequence[Reading], weights: Weights, rate: float | None,
    hours: float, now: datetime, effective: float, sessions: int, uncounted: int = 0,
) -> list[str]:
    """The ``account:`` line: the rate over the gauge's window and the hours of weekly limit left at that rate."""
    head = f"account (this Mac, {sessions} active session(s))"
    if uncounted:
        return [f"{head}: INCOMPLETE: {uncounted} transcript record(s) in the last {hours:g} h could not be "
                "counted, so the account %/h and the hours of weekly limit left are unknown"]
    if rate is None:
        return [f"{head}: UNCALIBRATED: {_n(effective / hours)} effective tokens/h over the last {hours:g} h; "
                "weekly limit left: unknown (no rate to convert it)"]
    per_hour = effective / hours / rate
    reading, why = usable_reading(readings, weights, now)
    if reading is None:
        left = f"unknown ({why})"
    else:
        used, bad = percent_used_now(reading, root, weights, now, rate)
        left = (f"unknown ({bad} transcript record(s) since the last reading could not be counted)" if bad else
                f"{hours_left_text(per_hour, used)}; last reading of account {reading.account}: "
                f"{reading.weekly_percent:g}% at "
                f"{paris_label(reading.at)}, {used:.1f}% now; this Mac only")
    return [f"{head}: {per_hour:.2f} %/h over the last {hours:g} h; weekly limit left at that rate: {left}"]
