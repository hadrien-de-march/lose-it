"""``gauge --json --account-runway``: the account line's weekly-limit runway as numbers, for a machine reader.

The room's Claude run-driver judges a heavy lift a REAL budget risk when the account's weekly runway is shorter than
the hours to the weekly reset (hstack's docs/agent-room/runners.md, "Heavy lifts: the real-risk gate"). The text
gauge prints that runway on its ``account`` line; the JSON carried none, so a reader would have had to parse prose.
This block is the same figure (``claude_usage_burn_account.account_runway``, never a second derivation), over the
gauge's own window and every session of the root, as the ``account`` line reads it. It costs one scan of the root
over the window, so it is emitted only on request.

``hours_left`` and ``hours_to_reset`` are both ``null``, with ``why``, when no usable weekly reading, no fit or an
uncountable record backs them: an unknown runway, never a guess.
"""

from __future__ import annotations

import argparse
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

from claude_usage_burn_account import Runway, account_runway, login_calls
from claude_usage_burn_calib import load_readings
from claude_usage_burn_model import LIMIT_LOOKBACK_HOURS, JsonObject, Weights
from claude_usage_burn_scan import aggregate, scan


def _finite(value: float | None) -> float | None:
    """JSON has no infinity: a runway with nothing burning has no end, written as ``null`` with its own flag."""
    return None if value is None or math.isinf(value) else value


def runway_of(args: argparse.Namespace, rate: float | None) -> Runway:
    """The account runway over ``args.hours`` ending at ``args.now`` (or now), at the general fit ``rate``."""
    if rate is None:
        return Runway(None, None, "no general weekly-limit fit (run `calibrate` first)")
    weights: Weights = args.weights
    hours: float = args.hours
    root = Path(args.root).expanduser()
    now: datetime | None = args.now
    end = now or datetime.now(UTC)
    start = end - timedelta(hours=hours)
    result = scan(root, start, end, end - timedelta(hours=LIMIT_LOOKBACK_HOURS))
    if result.uncounted():
        return Runway(None, None, f"{result.uncounted()} transcript record(s) of the account window could not be "
                                  "counted, so the account rate is only a lower bound")
    per_hour = aggregate(login_calls(result.calls, root), start, end).window.total.effective(weights) / hours / rate
    readings = load_readings(Path(args.state_file).expanduser())
    return account_runway(root, readings, weights, rate, per_hour, end)


def runway_json(args: argparse.Namespace, rate: float | None) -> JsonObject:
    """The ``account`` block of ``gauge --json``: hours left at the account rate, hours to the reset, and why not."""
    runway = runway_of(args, rate)
    endless = runway.hours_left is not None and math.isinf(runway.hours_left)
    return {"hours_left": _finite(runway.hours_left), "hours_to_reset": _finite(runway.to_reset),
            "no_burn": endless, "runs_out": runway.runs_out(), "why": runway.why}
