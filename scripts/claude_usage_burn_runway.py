"""``gauge --json --account-runway``: the account line's weekly-limit runway as numbers, for a machine reader.

The room's Claude run-driver judges a heavy lift a REAL budget risk when the account's weekly runway is shorter than
the hours to the weekly reset (hstack's docs/agent-room/runners.md, "Heavy lifts: the real-risk gate"). The text
gauge prints that runway on its ``account`` line; the JSON carried none, so a reader would have had to parse prose.
This block is the same figure (``claude_usage_burn_account.account_runway``, never a second derivation), over the
gauge's own window and every session of the root, as the ``account`` line reads it. It can cost one scan of the root
over the window, so it is emitted only on request. ``source`` says which reading it rests on and how old that is.

``hours_left`` and ``hours_to_reset`` are both ``null``, with ``why``, when no usable weekly reading, no fit or an
uncountable record backs them: an unknown runway, never a guess.
"""

from __future__ import annotations

import argparse
import math
from datetime import UTC, datetime
from pathlib import Path

from claude_usage_burn_account import Runway, account_runway, scanned_burn
from claude_usage_burn_calib import load_readings
from claude_usage_burn_model import JsonObject, Weights


def _finite(value: float | None) -> float | None:
    """JSON has no infinity: a runway with nothing burning has no end, written as ``null`` with its own flag."""
    return None if value is None or math.isinf(value) else value


def runway_of(args: argparse.Namespace, rate: float | None) -> Runway:
    """The account runway over ``args.hours`` ending at ``args.now`` (or now), at the general fit ``rate``."""
    weights: Weights = args.weights
    hours: float = args.hours
    root = Path(args.root).expanduser()
    now: datetime | None = args.now
    end = now or datetime.now(UTC)
    readings = load_readings(Path(args.state_file).expanduser())
    return account_runway(root, readings, weights, rate, lambda: scanned_burn(root, weights, rate, hours, end), hours,
                          end)


def runway_json(args: argparse.Namespace, rate: float | None) -> JsonObject:
    """The ``account`` block of ``gauge --json``: hours left at the account rate, hours to the reset, and why not."""
    runway = runway_of(args, rate)
    if runway.to_reset is None:  # hours with no reset to compare them with decide nothing
        return {"hours_left": None, "hours_to_reset": None, "no_burn": False, "runs_out": False, "why": runway.why,
                "source": runway.source}
    endless = runway.hours_left is not None and math.isinf(runway.hours_left)
    return {"hours_left": _finite(runway.hours_left), "hours_to_reset": _finite(runway.to_reset),
            "no_burn": endless, "runs_out": runway.runs_out(), "why": runway.why,
            "source": runway.source}
