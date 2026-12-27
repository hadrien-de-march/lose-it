#!/usr/bin/env python3
"""The runway guard of ``agent_effort_gate.py`` (retro finding F20261123-3a1d2c).

The weekly limit ran out six times in seven days, once under a release agent that died on "You've hit your weekly
limit". A Fable launch, or a SendMessage resume of a Fable subagent, is REFUSED while the account's measured runway is
shorter than the time to the weekly reset: the runway is what the gauge's ``account`` line prints, via
``claude_usage_burn_account.account_runway``, never a second derivation. It rests on the server's own percent and steps
in the status line file when that file is fresh and nothing gives it to another login (``claude_usage_burn_direct``),
which needs no scan of the transcripts; else on the last weekly reading ``calibrate`` recorded and the account %/h of
the last ``WINDOW_HOURS``.

Fable's OWN weekly limit is checked the same way (QuantTradingPoule#21927). The server's file has no slot for it, so
``claude_usage_burn_fable_week`` counts this login's Fable calls of the week, within ``FABLE_SECONDS``. Both checks
run at each launch, and either one refuses.

* The refusal names the limit that ends first, its runway hours, the hours to the reset and the alternative: the same
  task on Opus.
* A ``Budget override: <reason>`` line passes, logged to ``budget-overrides.jsonl`` like the gate's other budget
  overrides; an empty reason does not pass.
* An UNKNOWN runway only warns and allows: no usable weekly reading (older than its own reset or than ``FRESH``, of
  another account than the login in use, under other weights, with no reset instant), transcript records that cannot be
  counted, a gauge that cannot run (Python older than the gauge's), or, for Fable's limit, a week not read in time.
  An unknown limit never hides the other one's answer.
* The refusal, the warning and the logged override name the reading used and its age, and why the status line file was
  not used when there is one.
* A runway that stands on less than the server's own figures passes too, and the note says what could not be used.
* A non-Fable launch is never refused or warned here: the guard is about the Fable pool's burn, and a warning on every
  launch would be noise that the long-term gate already covers.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

# The gate imports this module after putting its own directory on ``sys.path``, so its helpers import back from it.
from agent_effort_gate import BUDGET_KEY, BUDGET_LOG_NAME, append_override

PREFIX = "hstack/agent-effort-gate"
RESUME_TOOL = "SendMessage"
FABLE, GENERAL = "fable", "general"
WINDOW_HOURS = 3.0  # the gauge's default window, over which the account rate is measured
#: Fable's week is counted within this: the gate's other checks may take 40 of the hook's 60 s (two of 20 s).
FABLE_SECONDS = 12.0
OVERRIDE_FIELDS = ("prompt", "description", "message")  # a launch's two, and a resume's
ALTERNATIVE = ("Run the same task on opus (medium; hard rows high); for a Fable subagent's remaining work, launch an "
               "opus agent handed off from its PROGRESS.md and commits instead of resuming it. A task that must run "
               f"on Fable adds a line `{BUDGET_KEY} <reason>`, which is logged.")


class Measured(NamedTuple):
    """One limit's runway: ``hours_left`` and ``to_reset`` in hours (both None when unknown, with ``why``); ``weaker``
    is what of the server's figures it could not use."""

    hours_left: float | None
    to_reset: float | None
    per_hour: float
    why: str
    source: str = ""
    weaker: str = ""

    def short(self) -> bool:
        """True when the limit ends before its reset; an unknown runway never does."""
        return self.hours_left is not None and self.to_reset is not None and self.hours_left < self.to_reset


def measure(now: float) -> Measured:
    """The gauge's account runway at ``now``: its readings, its fit and ``account_runway``, which scans the transcripts
    only when the server's own steps give no rate."""
    from agent_effort_gate_window import general_fit
    from claude_usage_burn_account import account_runway, scanned_burn
    from claude_usage_burn_calib import load_readings
    from claude_usage_burn_model import DEFAULT_ROOT, DEFAULT_STATE_FILE, Weights

    end, weights = datetime.fromtimestamp(now, timezone.utc), Weights()
    state, root = Path(DEFAULT_STATE_FILE).expanduser(), Path(DEFAULT_ROOT).expanduser()
    rate = general_fit(state, now).rate
    runway = account_runway(root, load_readings(state), weights, rate,
                            lambda: scanned_burn(root, weights, rate, WINDOW_HOURS, end), WINDOW_HOURS, end)
    return Measured(runway.hours_left, runway.to_reset, runway.per_hour or 0.0, runway.why, runway.source,
                    runway.weaker)


def measure_fable(now: float) -> Measured:
    """The runway of Fable's own weekly limit at ``now``, counted from the transcripts within ``FABLE_SECONDS``."""
    from agent_effort_gate_window import decision_deadline, general_fit

    deadline = decision_deadline(FABLE_SECONDS)
    from claude_usage_burn_calib import load_readings
    from claude_usage_burn_fable_week import fable_runway
    from claude_usage_burn_model import DEFAULT_ROOT, DEFAULT_STATE_FILE

    state, root = Path(DEFAULT_STATE_FILE).expanduser(), Path(DEFAULT_ROOT).expanduser()
    runway = fable_runway(root, state, load_readings(state), general_fit(state, now).rate, WINDOW_HOURS,
                          datetime.fromtimestamp(now, timezone.utc), deadline)
    return Measured(runway.hours_left, runway.to_reset, runway.per_hour or 0.0, runway.why, runway.source)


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


def _measured(read: Callable[[float], Measured], now: float) -> Measured:
    """``read``'s runway; whatever stops it leaves the runway unknown, with the error."""
    try:
        return read(now)
    except Exception as error:  # noqa: BLE001 -- an unmeasurable runway only warns (never refuses)
        return Measured(None, None, 0.0, f"{type(error).__name__}: {error}")


def _sentence(limit: str, runway: Measured, left: float, to_reset: float) -> str:
    """What is short: the limit, its hours, the hours to the reset, and where the figure comes from."""
    whose, rate, tail = ("the account's", f"account rate of {runway.per_hour:.2f} %/h (the gauge's `account` line,",
                         ", and a Fable run burns that limit down faster")
    if limit == FABLE:
        whose, rate, tail = "Fable's own", f"rate of {runway.per_hour:.2f} %/h of that limit (Fable calls only,", ""
    return (f"{whose} weekly-limit runway is {left:.1f} h at the measured {rate} last {WINDOW_HOURS:g} h), SHORTER "
            f"than the {to_reset:.1f} h to the weekly reset: it would run out {to_reset - left:.1f} h before the "
            f"reset{tail}. Read from: {runway.source or 'not stated'}.")


def _unknown(limit: str, runway: Measured) -> str:
    whose = "Fable's own" if limit == FABLE else "the account's"
    return f"{whose} weekly-limit runway is unknown ({runway.why})"


def _warning(what: str, limits: list[tuple[str, Measured]], unknown: list[str]) -> str:
    """What the guard could not check, and what a runway it did check could not use; "" when nothing is missing."""
    said = []
    if unknown:
        said.append(f"{'; '.join(unknown)}, so the runway guard did not check {'them' if len(unknown) > 1 else 'it'}.")
    said += [f"{name} weekly limit checked on a weaker reading: {runway.weaker}." for name, runway in limits
             if runway.weaker and None not in (runway.hours_left, runway.to_reset)]
    return f"{PREFIX}: WARNING, {what} allowed: {' '.join(said)}" if said else ""


def _override_logged(what: str, short: list[tuple[str, Measured]], reason: str, audit: Path, session: object) -> str:
    """The note of an override that passed; an ``OSError`` writing its log refuses, as the tier override does. The
    figures logged are those of the limit that ends first; ``limits`` names every short one, that one first."""
    log, (limit, runway) = audit / BUDGET_LOG_NAME, short[0]
    entry: dict[str, object] = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "session": session, "check": "runway",
        "limits": [name for name, _ in short], "what": what, "reason": reason, "hours_left": runway.hours_left,
        "hours_to_reset": runway.to_reset, "account_percent_per_hour": runway.per_hour, "source": runway.source}
    append_override(log, entry)
    whose = "Fable's own weekly-limit" if limit == FABLE else "the account"
    return (f"{PREFIX}: budget override ({whose} runway of {runway.hours_left:.1f} h is shorter than the "
            f"{runway.to_reset:.1f} h to the weekly reset); reason: {reason}; logged to {log}.")


def decide(what: str, reason: str | None, audit: Path, session: object, now: float | None = None,
           ) -> tuple[str | None, str]:
    """``(refusal or None, note)`` of one Fable launch or resume ``what``. Never raises: whatever stops one
    measurement leaves that runway unknown, which warns and allows, and the other limit is judged all the same."""
    at = time.time() if now is None else now
    limits = [(FABLE, _measured(measure_fable, at)), (GENERAL, _measured(measure, at))]
    unknown = [_unknown(name, runway) for name, runway in limits if None in (runway.hours_left, runway.to_reset)]
    short = sorted((one for one in limits if one[1].short()), key=lambda one: one[1].hours_left or 0.0)
    warning = _warning(what, limits, unknown)
    if not short:
        return None, warning
    if reason:
        try:
            return None, f"{_override_logged(what, short, reason, audit, session)} {warning}".strip()
        except OSError as error:
            return (f"{PREFIX}: {what} refused, its runway override could not be logged to "
                    f"{audit / BUDGET_LOG_NAME}: {error}"), ""
    return _refusal(what, short, unknown, reason == ""), ""


def _refusal(what: str, short: list[tuple[str, Measured]], unknown: list[str], empty: bool) -> str:
    """The limit that ends first, then the other one when it is short or unknown too."""
    ends = " Also, ".join(_sentence(name, runway, runway.hours_left or 0.0, runway.to_reset or 0.0)
                          for name, runway in short)
    said = [ends, *(f"Not checked: {text}." for text in unknown)]
    if empty:
        said.append("The `Budget override:` line has an empty reason; give the reason on that line.")
    return f"{PREFIX}: {what} refused: {' '.join(said)} {ALTERNATIVE}"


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

