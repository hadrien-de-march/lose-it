#!/usr/bin/env python3
"""The runway guard of ``agent_effort_gate.py`` (retro finding F20261123-3a1d2c).

The weekly limit ran out six times in seven days, once under a release agent that died on "You've hit your weekly
limit". A Fable launch, or a SendMessage resume of a Fable subagent, is REFUSED while the account's measured runway is
shorter than the time to the weekly reset: the runway is what the gauge's ``account`` line prints (the hours of weekly
limit left at the account %/h of the last ``WINDOW_HOURS``, from the last weekly reading ``calibrate`` recorded), via
``claude_usage_burn_account.account_runway``, never a second derivation.

* The refusal names the runway hours, the hours to the reset and the alternative: the same task on Opus.
* A ``Budget override: <reason>`` line passes, logged to ``budget-overrides.jsonl`` like the gate's other budget
  overrides; an empty reason does not pass.
* An UNKNOWN runway only warns and allows: no usable weekly reading, a reading older than its own reset or than a week,
  readings recorded under other weights, a reading with no reset instant, transcript records that cannot be counted, or
  a gauge that cannot run (Python older than the gauge's). The calibration file records no account name, so a reading
  from another account than the active one cannot be told apart: `calibrate` after a switch (a week reset or a lower
  percent opens a new segment).
* A non-Fable launch is never refused or warned here: the guard is about the Fable pool's burn, and a warning on every
  launch would be noise that the long-term gate already covers.
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

# The gate imports this module after putting its own directory on ``sys.path``, so its helpers import back from it.
from agent_effort_gate import BUDGET_KEY, BUDGET_LOG_NAME, append_override

PREFIX = "hstack/agent-effort-gate"
RESUME_TOOL = "SendMessage"
FABLE = "fable"
WINDOW_HOURS = 3.0  # the gauge's default window, over which the account rate is measured
OVERRIDE_FIELDS = ("prompt", "description", "message")  # a launch's two, and a resume's
ALTERNATIVE = ("Run the same task on opus (medium; hard rows high); for a Fable subagent's remaining work, launch an "
               "opus agent handed off from its PROGRESS.md and commits instead of resuming it. A task that must run "
               f"on Fable adds a line `{BUDGET_KEY} <reason>`, which is logged.")


class Measured(NamedTuple):
    """The account's runway: ``hours_left`` and ``to_reset`` in hours (both None when unknown, with ``why``)."""

    hours_left: float | None
    to_reset: float | None
    per_hour: float
    why: str


def measure(now: float) -> Measured:
    """The gauge's account runway at ``now``: its readings, its fit, its scan and ``account_runway``."""
    from agent_effort_gate_window import general_fit
    from claude_usage_burn_account import account_runway, login_calls, usable_reading
    from claude_usage_burn_aggregate import aggregate
    from claude_usage_burn_calib import load_readings
    from claude_usage_burn_model import DEFAULT_ROOT, DEFAULT_STATE_FILE, LIMIT_LOOKBACK_HOURS, Weights
    from claude_usage_burn_scan import scan

    end, weights = datetime.fromtimestamp(now, timezone.utc), Weights()
    state, root = Path(DEFAULT_STATE_FILE).expanduser(), Path(DEFAULT_ROOT).expanduser()
    readings = load_readings(state)
    reading, why = usable_reading(readings, weights, end)
    if reading is None:  # cheap exit first: no transcript is scanned for a runway nothing can back
        return Measured(None, None, 0.0, why)
    start = end - timedelta(hours=WINDOW_HOURS)
    result = scan(root, start, end, end - timedelta(hours=LIMIT_LOOKBACK_HOURS))
    if result.uncounted():
        return Measured(None, None, 0.0, f"{result.uncounted()} transcript record(s) of the account window could not "
                                         "be counted, so the account rate is only a lower bound")
    rate = general_fit(state, now).rate
    per_hour = aggregate(login_calls(result.calls, root), start, end).window.total.effective(weights) / WINDOW_HOURS / rate
    runway = account_runway(root, readings, weights, rate, per_hour, end)
    return Measured(runway.hours_left, runway.to_reset, per_hour, runway.why)


def override_reason(tool_input: object) -> str | None:
    """The text after ``Budget override:`` on the first line carrying it, else None (an empty reason is ``""``)."""
    if not isinstance(tool_input, dict):
        return None
    for name in OVERRIDE_FIELDS:
        text = tool_input.get(name)
        for line in text.splitlines() if isinstance(text, str) else ():
            if (stripped := line.strip()).startswith(BUDGET_KEY):
                return stripped[len(BUDGET_KEY):].strip()
    return None


def _refusal(what: str, runway: Measured, left: float, to_reset: float, empty: bool) -> str:
    stated = " The `Budget override:` line has an empty reason; give the reason on that line." if empty else ""
    return (f"{PREFIX}: {what} refused: the account's weekly-limit runway is {left:.1f} h at the measured account "
            f"rate of {runway.per_hour:.2f} %/h (the gauge's `account` line, last {WINDOW_HOURS:g} h), SHORTER than "
            f"the {to_reset:.1f} h to the weekly reset: it would run out {to_reset - left:.1f} h before the reset, "
            f"and a Fable run burns that limit down faster.{stated} {ALTERNATIVE}")


def _override_logged(what: str, runway: Measured, reason: str, audit: Path, session: object) -> str:
    """The note of an override that passed; an ``OSError`` writing its log refuses, as the tier override does."""
    log = audit / BUDGET_LOG_NAME
    entry: dict[str, object] = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session, "check": "runway",
        "what": what, "reason": reason, "hours_left": runway.hours_left, "hours_to_reset": runway.to_reset,
        "account_percent_per_hour": runway.per_hour}
    append_override(log, entry)
    return (f"{PREFIX}: budget override (the account runway of {runway.hours_left:.1f} h is shorter than the "
            f"{runway.to_reset:.1f} h to the weekly reset); reason: {reason}; logged to {log}.")


def decide(what: str, reason: str | None, audit: Path, session: object, now: float | None = None,
           ) -> tuple[str | None, str]:
    """``(refusal or None, note)`` of one Fable launch or resume ``what``. Never raises: whatever stops the
    measurement leaves the runway unknown, which warns and allows."""
    try:
        runway = measure(time.time() if now is None else now)
    except Exception as error:  # noqa: BLE001 -- an unmeasurable runway only warns (never refuses)
        runway = Measured(None, None, 0.0, f"{type(error).__name__}: {error}")
    if runway.hours_left is None or runway.to_reset is None:
        return None, (f"{PREFIX}: WARNING, {what} allowed: the account's weekly-limit runway is unknown "
                      f"({runway.why}), so the runway guard checked nothing.")
    if runway.hours_left >= runway.to_reset:
        return None, ""
    if reason:
        try:
            return None, _override_logged(what, runway, reason, audit, session)
        except OSError as error:
            return (f"{PREFIX}: {what} refused, its runway override could not be logged to "
                    f"{audit / BUDGET_LOG_NAME}: {error}"), ""
    return _refusal(what, runway, runway.hours_left, runway.to_reset, reason == ""), ""


def launch_verdict(fields: dict[str, object], session: object, audit: Path) -> tuple[str | None, str]:
    """The runway verdict of an Agent launch: only a Fable model is checked."""
    if FABLE not in str(fields.get("model", "")).lower():
        return None, ""
    return decide("Fable Agent launch", override_reason(fields), audit, session)


def resume_verdict(tool_input: object, transcript: object, audit: Path) -> tuple[str | None, str]:
    """The runway verdict of a SendMessage: only a resume of a Fable subagent is checked. The subagent's model is read
    as the Fable sibling reads it; one that cannot be read is not judged here (the sibling's own check refused it)."""
    import agent_effort_gate_fable as fable

    target = tool_input.get("to") if isinstance(tool_input, dict) else None
    try:
        model = fable.resumed_model(transcript, target)
    except Exception:  # noqa: BLE001 -- the Fable cap check (which ran first) refuses and names an unreadable subagent
        return None, ""
    if model is None or FABLE not in model.lower():
        return None, ""
    return decide(f"{RESUME_TOOL} resume of Fable subagent {target}", override_reason(tool_input), audit, transcript)

