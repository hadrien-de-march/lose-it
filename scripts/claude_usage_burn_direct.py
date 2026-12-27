"""The weekly percent and reset the server itself gave, as the account line and the runway guard may use them.

A Claude Code status line command can keep the ``rate_limits`` it receives in a file, and each step of it in
``history.jsonl`` beside that file: ``{"at": <epoch>, "rate_limits": {...}}``. ``ai_usage_claude.statusline_rows`` is
the one reader of that shape. A figure read there needs no conversion from tokens and no scan of the transcripts.

It is used only while it is fresh, names a weekly reset still ahead, and nothing says it is another login's. The file
names no account, so what is known of the login in use is compared with it (``other_login``). What stays undecidable:

* two logins with percents that fit each other's readings, when their weeks reset at the same minute or the readings
  record no reset;
* the time between a change of login and the first answer the new login receives, when neither login has a reading
  recorded this week: the file then still holds the earlier login's figure;
* a login with no reading this week, or a machine that does not name its login: nothing contradicts the file and
  nothing confirms it. ``Direct.whose`` says so;
* a weekly limit the provider restarted early: it reads as another login's until ``calibrate`` records the new reset.

The file has no slot for the Fable limit: the Fable meter keeps its own recorded readings.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import NamedTuple

from ai_usage_claude import SLOT_ERRORS, slot_rows, statusline_rows
from ai_usage_common import NS, TOLERANCE_PCT, Options, expanded, floor_us_ns, number_ns
from ai_usage_weekly import WeeklyReading, weekly_reading, weekly_server_rows
from claude_usage_burn_calib import WEEK, Reading, own_readings, segment_reset
from claude_usage_burn_scan import paris_label
from claude_usage_burn_who import login_account
from claude_usage_json_prefix import strict_json

STATUSLINE_ENV = "HSTACK_CLAUDE_STATUSLINE_FILE"
DEFAULT_STATUSLINE = "~/.hstack/claude-usage/statusline.json"
HISTORY_NAME = "history.jsonl"
#: The steps must cover this share of the window, or the rate comes from the transcripts.
ENOUGH_OF_THE_WINDOW = 0.5
#: The usage view shows a reset to the minute, the server gives it to the second.
SAME_RESET = timedelta(minutes=1)


class Step(NamedTuple):
    """The weekly percent from ``at`` on, in the week that ends at ``resets_at``."""

    at: datetime
    used: float
    resets_at: datetime


class Direct(NamedTuple):
    """The server's own weekly figure. ``per_hour`` is None when its steps do not give a rate; ``rate_why`` says why, or
    which part of the history a rate was drawn without."""

    now: Step
    per_hour: float | None
    rate_why: str
    whose: str

    def source(self, now: datetime) -> str:
        """Where the figure comes from and how old it is, for every line that uses it."""
        age = (now.astimezone(UTC) - self.now.at) / timedelta(minutes=1)
        return (f"the server's figure in the status line file, {max(age, 0.0):.0f} min old: {self.now.used:g}% used, "
                f"reset at {paris_label(self.now.resets_at)}; {self.whose}")


def statusline_file() -> str:
    """The status line file: the variable's, and with no variable the default one where it exists. A variable set to
    nothing means none. ``ai_usage.py`` reads the variable only: a file there makes it scan the whole week."""
    named = os.environ.get(STATUSLINE_ENV)
    if named is not None:
        return named
    return DEFAULT_STATUSLINE if os.path.isfile(os.path.expanduser(DEFAULT_STATUSLINE)) else ""


def _step(weekly: WeeklyReading) -> Step:
    """The server's weekly reading as a step; one with no usable reset belongs to no week."""
    if weekly.resets_ns is None:
        raise ValueError(weekly.reset_problem or "the weekly slot names no reset")
    return Step(floor_us_ns(weekly.at_ns), weekly.used_percent, floor_us_ns(weekly.resets_ns))


def _history_step(line: str, path: Path) -> Step | None:
    """One line of the history; None when it holds no weekly slot."""
    record = strict_json(line, exact=True)
    if not isinstance(record, dict):
        raise ValueError("it is not a JSON object")
    at_ns = number_ns(record.get("at"), "at")
    rows = slot_rows("claude", path, record.get("rate_limits"), at_ns, at_ns / NS)
    weekly = weekly_server_rows(rows)
    if rows and not weekly and rows[-1]["note"]:
        raise ValueError(rows[-1]["note"])
    return _step(weekly_reading(weekly[0])) if weekly else None


def read_history(path: Path) -> tuple[list[Step], str]:
    """(the steps in order of time, why some are missing or ""). An unreadable line hides what was before it: the steps
    after it stand alone, so a rate is never drawn across a hole. Two windows can append in the wrong order."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"{path}: {type(exc).__name__}"
    steps: list[Step] = []
    unread = ""
    for number, line in enumerate(text.splitlines(), 1):
        try:
            step = _history_step(line, path) if line.strip() else None
        except SLOT_ERRORS as exc:
            steps, unread = [], f"{path} line {number}: {type(exc).__name__}: {exc}"
            continue
        if step is not None:
            steps.append(step)
    return sorted(steps), unread


def same_reset(first: datetime, second: datetime) -> bool:
    return abs(first.astimezone(UTC) - second.astimezone(UTC)) <= SAME_RESET


def fell(before: Step, after: Step) -> bool:
    return after.used < before.used - TOLERANCE_PCT


def since_restart(week: Sequence[Step]) -> list[Step]:
    """``week`` from its last fall on. The provider can restart a login's count inside a week and leave the reset where
    it was: on 2026-12-26 one login stood at 4 % after 54, another went from 99 to 86."""
    falls = [number for number, (before, after) in enumerate(pairwise(week), 1) if fell(before, after)]
    return list(week[falls[-1]:] if falls else week)


def mixed(steps: Sequence[Step], last: Step, since: datetime) -> str:
    """Why the steps since ``since`` are not one login's, or "". Another week still open at ``last`` is another
    login's, whether the two take turns (windows still open on an earlier login write its figure again) or the login
    changed once; an earlier week that has ended is this login's own. In one week a percent that falls is a restarted
    count (``since_restart``), and one that then climbs back to a level it fell from, all since ``since``, is two
    logins; ``top`` is the lowest such level, the first it can reach."""
    mine = [step for step in steps if same_reset(step.resets_at, last.resets_at)]
    for step in steps:
        if step.at > since and step.resets_at > last.at and not same_reset(step.resets_at, last.resets_at):
            return f"two weekly resets stand in its recent history, the other at {paris_label(step.resets_at)}"
    top: Step | None = None
    for before, after in pairwise([*mine, last]):
        if after.at > since and fell(before, after):
            top = before if top is None or before.used < top.used else top
        elif top is not None and not fell(top, after):
            return f"its percent fell from {top.used:g} and climbed back to {after.used:g} within hours: two logins"
    return ""


def fits(reading: Reading, steps: Sequence[Step]) -> bool:
    """Whether ``reading`` can lie on ``steps`` (one week, in order): between the step before it and the next one,
    each within the rounding of a whole percent."""
    low = max((step.used for step in steps if step.at <= reading.at), default=0.0)
    high = min((step.used for step in steps if step.at > reading.at), default=100.0)
    return low - TOLERANCE_PCT <= reading.weekly_percent <= high + TOLERANCE_PCT


def held(reading: Reading, steps: Sequence[Step]) -> bool:
    """Whether ``steps`` speak FOR ``reading``: it fits, a step came before it, and with no step after it its percent is
    the last one's. Before the first step nearly every percent fits, so that says nothing of whose figure it is."""
    before = [step.used for step in steps if step.at <= reading.at]
    if not before or not fits(reading, steps):
        return False
    return len(before) < len(steps) or abs(before[-1] - reading.weekly_percent) <= TOLERANCE_PCT


def _said(reading: Reading) -> str:
    return f"account {reading.account}'s reading of {reading.weekly_percent:g}% at {paris_label(reading.at)}"


def other_login(readings: Sequence[Reading], week: Sequence[Step]) -> tuple[str, str]:
    """(why the figure is not the login's, or "", what is known of whose it is). ``week`` is the file's own week since
    its count last restarted, its last step the file itself. A reading from before that count can be higher than it;
    the reset recorded with that reading, when it is the file's, then says whose the figure is."""
    last, login = week[-1], login_account()
    own = own_readings(readings, login)
    reset = segment_reset(own)
    if reset is not None and reset > last.at and not same_reset(reset, last.resets_at):
        return (f"it resets at {paris_label(last.resets_at)}, and account {login}'s week at {paris_label(reset)}: "
                "another login's figure"), ""
    this_week = [reading for reading in readings if last.resets_at - WEEK <= reading.at < last.resets_at]
    mine = own_readings(this_week, login)
    unlike = [reading for reading in mine if not fits(reading, week)]
    for reading in unlike:
        its_reset = reading.week_resets_at
        if reading.at >= week[0].at or its_reset is None or not same_reset(its_reset, last.resets_at):
            return f"it does not fit {_said(reading)}: another login's figure", ""
    if unlike and unlike[-1] is mine[-1]:
        return "", f"it resets with account {login}'s week, whose count restarted after {_said(mine[-1])}"
    if mine:
        return "", f"it fits {_said(mine[-1])}"
    for reading in reversed(this_week if login else []):
        its_week = reading.week_resets_at is None or same_reset(reading.week_resets_at, last.resets_at)
        if reading.account and its_week and held(reading, week):
            return f"it fits {_said(reading)}, and account {login} has none this week", ""
    return "", f"the file names no account, and no reading of account {login or 'not known'} this week confirms it"


def percent_at(week: Sequence[Step], when: datetime) -> float:
    """The percent at ``when``, on the line between the steps around it: a machine that saw no step for hours then
    spreads the next one over those hours, not over the end of the window."""
    before = [step for step in week if step.at <= when][-1]
    after = next((step for step in week if step.at > when), before)
    if after.at == before.at:
        return before.used
    return before.used + (after.used - before.used) * ((when - before.at) / (after.at - before.at))


def steps_rate(week: Sequence[Step], hours: float) -> tuple[float | None, str]:
    """(percent per hour over the ``hours`` that end at the file's own step, ""), or (None, why)."""
    last = week[-1]
    start = max(week[0].at, last.at - timedelta(hours=hours))
    covered = (last.at - start) / timedelta(hours=1)
    if covered < hours * ENOUGH_OF_THE_WINDOW:
        return None, f"its history covers {covered:.1f} h of the last {hours:g} h"
    return max(last.used - percent_at(week, start), 0.0) / covered, ""


def direct_reading(readings: Sequence[Reading], now: datetime, hours: float) -> tuple[Direct | None, str]:
    """(the server's figure, ""), or (None, why it is not used; "" when this machine keeps no status line file)."""
    options = Options(claude_statusline=statusline_file())
    if not options.claude_statusline:
        return None, ""
    rows = statusline_rows(options, now.timestamp())
    weekly = weekly_server_rows(rows)
    if not weekly:
        return None, "; ".join(row["note"] for row in rows if row["note"]) or "it has no seven_day slot"
    try:
        last = _step(weekly_reading(weekly[0]))
    except ValueError as exc:
        return None, str(exc)
    if last.resets_at <= now:
        return None, f"its week ended at {paris_label(last.resets_at)}"
    path = expanded(options.claude_statusline, "statusline file").with_name(HISTORY_NAME)
    steps, unread = read_history(path)
    return _checked(readings, [step for step in steps if step.at <= last.at], last, hours, unread)


def _checked(readings: Sequence[Reading], steps: Sequence[Step], last: Step, hours: float,
             unread: str) -> tuple[Direct | None, str]:
    """``last`` with its rate, once neither the history nor the recorded readings give it to another login."""
    why = mixed(steps, last, last.at - timedelta(hours=hours))
    whole = [step for step in steps if same_reset(step.resets_at, last.resets_at)] + [last]
    week, whose = since_restart(whole), ""
    if not why:
        why, whose = other_login(readings, week)
    if why:
        return None, "; ".join(filter(None, (why, unread)))
    if len(week) < len(whole):
        whose += f"; its count restarted, so its steps are read from {paris_label(week[0].at)} on"
    per_hour, rate_why = steps_rate(week, hours)
    return Direct(last, per_hour, "; ".join(filter(None, (rate_why, unread))), whose), ""
