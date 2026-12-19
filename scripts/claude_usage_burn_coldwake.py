"""Cold-wake RECORDS: main-context calls that re-wrote a whole context as cache_creation (hstack#4315).

``claude_usage_burn_drill.cold_wake_lines`` prices a cold wake that MAY happen (the latest context, re-written
after the cache TTL). This module finds the ones that DID: a main-context call whose cache_creation tokens alone
cost at least a threshold. The Portfolio audit of 2026-11-14 found four such single records of 0.17-0.27 % of
the weekly limit each, where one wake after a long idle re-wrote an entire context.
"""

from __future__ import annotations

import argparse
import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from claude_usage_burn_model import Call, Weights
from claude_usage_burn_report import _n
from claude_usage_burn_scan import paris_label

# UNVALIDATED: 0.15 % of the weekly limit sits just under the smallest of the four 2026-11-14 records
# (0.17 %) and well above a normal turn (a few thousandths of a percent).
DEFAULT_COLD_WAKE_PERCENT = 0.15
COLD_WAKE_ADVICE = (
    "  /compact before a planned long idle (the next wake re-writes the whole context), "
    "or hand off to a fresh session"
)
SHOWN_RECORDS = 5


@dataclass(frozen=True)
class ColdWake:
    """One main-context call whose cache_creation re-wrote the context."""

    at: datetime
    session: str
    cache_write: int
    effective: float


def cold_wake_percent(text: str) -> float:
    """The ``--cold-wake-percent`` value type: a finite number > 0 and at most 100."""
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from exc
    if not math.isfinite(value) or not 0 < value <= 100:
        raise argparse.ArgumentTypeError(f"must be in (0, 100], got {text!r}")
    return value


def add_threshold_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cold-wake-percent",
        type=cold_wake_percent,
        default=DEFAULT_COLD_WAKE_PERCENT,
        help="a main-context call whose cache_creation alone costs at least this %% of the weekly limit "
        "is a cold-wake record (default %(default)s)",
    )


def cold_wake_records(calls: Sequence[Call], weights: Weights, threshold_effective: float) -> list[ColdWake]:
    """Main-context calls whose cache_creation costs at least ``threshold_effective``, costliest first."""
    found = [
        ColdWake(call.ts, call.session, call.cache_write, call.cache_write * weights.cache_write)
        for call in calls
        if call.role == "main" and call.cache_write * weights.cache_write >= threshold_effective
    ]
    return sorted(found, key=lambda w: (-w.effective, w.at))


def cost_text(effective: float, rate: float | None) -> str:
    """A cost: % of the weekly limit when a rate exists, else raw effective tokens."""
    return f"{effective / rate:.2f}% of weekly" if rate else f"{_n(effective)} effective (UNCALIBRATED)"


def cold_wake_record_lines(
    records: Sequence[ColdWake], rate: float | None, threshold_percent: float, where: str
) -> list[str]:
    """The records line(s) of ``gauge --session``; nothing when there is none."""
    if not records:
        return []
    total = cost_text(sum(r.effective for r in records), rate)
    lines = [
        f"cold-wake records {where}: {len(records)} main-context call(s) re-wrote the context "
        f"(cache_creation >= {threshold_percent:g}% of weekly each), {total} in all:"
    ]
    lines.extend(
        f"  {paris_label(r.at)}: cache_write {r.cache_write:,} tokens = {cost_text(r.effective, rate)}"
        for r in records[:SHOWN_RECORDS]
    )
    if len(records) > SHOWN_RECORDS:
        lines.append(f"  ... and {len(records) - SHOWN_RECORDS} more")
    return [*lines, COLD_WAKE_ADVICE]
