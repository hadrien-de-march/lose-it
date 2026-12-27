"""Fable's own weekly limit as a runway: percent used this week, percent an hour, hours left (QuantTradingPoule#21927).

Fable's limit is a part of the general one and resets with it (``METERS`` in ``claude_usage_burn_meter``). The server
gives its percent to no local file, so it is counted: this login's Fable calls since the week began, and over the last
hours for the rate, both divided by ``meter_fit``. The calls come from ``claude_usage_burn_fable_calls``, as of now.

A figure is counted from every transcript of the week or it is unknown, with the reason. It covers this machine only,
as the account line does, and ``source`` says so, with the number of calls whose session names no login.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path

import claude_usage_burn_scan as scanner
from claude_usage_burn_account import Runway, hours_left, login_readings
from claude_usage_burn_cache import install_or_note
from claude_usage_burn_calib import WEEK, Reading, segment_reset
from claude_usage_burn_direct import direct_reading
from claude_usage_burn_fable_calls import fable_calls
from claude_usage_burn_meter import meter_fit, meter_tally
from claude_usage_burn_model import Call, Weights
from claude_usage_burn_owner import own_calls
from claude_usage_burn_scan import paris_label
from claude_usage_burn_who import login_account, namer

FABLE = "fable"


def week_reset(readings: Sequence[Reading], now: datetime, hours: float) -> tuple[datetime | None, str]:
    """(the end of the login's week, where it was read), or (None, why): the status line file's when the general check
    can use it, else the last one ``calibrate`` recorded for this login. Fable's week is the same one."""
    direct, unused = direct_reading(readings, now, hours)
    own, why = login_readings(readings)
    reset, where = segment_reset(own), "the last recorded reading"
    if direct is not None:
        reset, where, why = direct.now.resets_at, "the status line file", ""
    elif own and reset is None:
        why = "the last reading records no weekly reset instant"
    if reset is not None and not now < reset <= now + WEEK:
        why = f"the reset at {paris_label(reset)} ({where}) does not end the current week"
    if reset is None or why:
        return None, "; ".join(filter(None, (f"no weekly reset is known: {why}", unused)))
    return reset, where


@contextmanager
def _kept_logins() -> Iterator[None]:
    """The logins of a session are kept between runs only through the scan's cache: without it every session's
    transcript is read again in full. The gate has none, so it is turned on for this read alone."""
    before = scanner.CACHE
    if before is None:
        install_or_note()
    try:
        yield
    finally:
        scanner.CACHE = before


def login_calls(calls: Sequence[Call], root: Path, account: str | None,
                deadline: float) -> tuple[list[Call] | None, int]:
    """(the calls of ``account``, how many of them are of sessions that name no login); None when ``deadline`` came
    first. Every call counts when this machine names no login."""
    if account is None or not calls:
        return list(calls), 0
    mine: list[Call] = []
    unnamed = 0
    name_of: Callable[[str], str] = namer()
    with _kept_logins():
        for _, group in groupby(sorted(calls, key=_session), key=_session):
            if time.monotonic() >= deadline:
                return None, 0
            kept, _, without = own_calls(group, root, account, name_of)
            mine.extend(kept)  # never a new list per session: a week holds thousands of them
            unnamed += without
    return mine, unnamed


def _session(call: Call) -> tuple[str, str]:
    return call.project, call.session


def _between(calls: Sequence[Call], start: datetime, end: datetime, weights: Weights) -> float:
    return meter_tally((call for call in calls if start <= call.ts < end), FABLE).effective(weights)


def fable_runway(root: Path, state: Path, readings: Sequence[Reading], general_rate: float | None, hours: float,
                 now: datetime, deadline: float) -> Runway:
    """The runway of Fable's own weekly limit at ``now``, its rate over the last ``hours``. ``deadline`` is an instant
    of ``time.monotonic``; past it the figure is unknown."""
    weights = Weights()
    rate, fit = meter_fit(state, FABLE, weights, general_rate, now)
    reset, where = week_reset(readings, now, hours)
    if rate is None or reset is None:
        return Runway(None, None, where if reset is None else "no fit of Fable's weekly limit")
    began, window = reset - WEEK, now - timedelta(hours=hours)
    found = fable_calls(root, now.timestamp(), deadline)
    if found.missing:
        return Runway(None, None, "; ".join(found.missing))
    account = login_account()
    calls = [call for call in found.merge.calls() if began <= call.ts < now or window <= call.ts < now]
    mine, unnamed = login_calls(calls, root, account, deadline)
    if mine is None:
        return Runway(None, None, "the time limit came while the login of each session was read")
    used, per_hour = _between(mine, began, now, weights) / rate, _between(mine, window, now, weights) / hours / rate
    whose = f"account {account}" if account else "every login (this machine names none)"
    earlier = sum(call.ts < began for call in mine)
    crossed = f"; the rate also counts {earlier} call(s) from before that reset" if earlier else ""
    source = (f"this Mac's transcripts, read now: {used:.1f}% used by {len(mine) - earlier} Fable call(s) of {whose} "
              f"since {paris_label(began)}{crossed}; {unnamed} of the calls read are in sessions that name no login; "
              f"{fit}; reset from {where}")
    return Runway(hours_left(per_hour, used), (reset.astimezone(UTC) - now) / timedelta(hours=1), "", per_hour, used,
                  source)
