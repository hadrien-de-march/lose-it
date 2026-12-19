#!/usr/bin/env python3
"""Derived FLOOR for a sharded lane's ``timeout-minutes`` -- a regression guard, not a sizing tool.

WHY. GitHub reports a job that hit its own ``timeout-minutes`` as ``cancelled``
with no failing step, so a cap that is structurally too tight reads as a mystery
cancel every time (the donor's lane was bumped 15 -> 25 -> 35 -> 45 -> 60 minutes,
each bump chasing one). This module makes the arithmetic explicit: a lane whose
job runs ``partitions`` pytest processes at most ``max_concurrent`` at a time
needs ``waves = ceil(partitions / max_concurrent)`` sequential waves -- a
structural fact independent of test count and host load -- so its HEALTHY run
needs at least ``waves * per_wave + overhead`` minutes.

WHAT IT IS NOT. It does not size a cap for a stale duration map (balance collapse
is unbounded; ``ci_unit_shard_files.py`` warns on it) or for a starved host. And
it NEVER licenses raising a cap: ``docs/ci_optimization_audit.md`` "Dropped during
review" bars ``timeout-minutes`` above the janitor bound
(``max_timeout_minutes*60 + 900 <= 3600``). Use ``--cap`` to fail loud when a
shape change (fewer concurrent slots, more partitions) would outgrow the cap
already configured -- the direction that silently cancels lanes.

The per-wave and overhead defaults are the donor's measured provenance (QTP run
30324625039: a healthy 16-partition job's makespan was 121 s through 8 slots, so
5 minutes PER WAVE is deliberately generous; setup plus the worst healthy
host-gate wait was ~50 s + 262 s, rounded up to 10 minutes). A lane that
measures differently passes its own values.

Donor: lose-it ``scripts/ci_unit_timeout_floor.py``; its hardcoded lane
shape (3 partitions through 3 slots) is now ``--partitions``/``--max-concurrent``.
``ci_lanes[].timeout_floor_minutes`` is the consumer-declared counterpart.

Usage::

    python3 scripts/ci_unit_timeout_floor.py --partitions 16 --max-concurrent 8 --cap 45

Exit codes: 0 the floor fits (or no ``--cap``); 1 the cap is below the floor;
2 bad arguments.

Guard test: tests/test_ci_unit_timeout_floor.py
"""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence

PER_WAVE_FLOOR_MINUTES = 5
SETUP_AND_GATE_OVERHEAD_MINUTES = 10


def waves(partitions: int, max_concurrent: int) -> int:
    """Minimum sequential batches ``partitions`` processes need at ``max_concurrent``."""

    if partitions < 1:
        raise ValueError(f"waves: partitions={partitions} must be >= 1")
    if max_concurrent < 1:
        raise ValueError(f"waves: max_concurrent={max_concurrent} must be >= 1")
    return math.ceil(partitions / max_concurrent)


def derived_floor_minutes(
    partitions: int,
    max_concurrent: int,
    per_wave_floor_minutes: int = PER_WAVE_FLOOR_MINUTES,
    overhead_minutes: int = SETUP_AND_GATE_OVERHEAD_MINUTES,
) -> int:
    """The least ``timeout-minutes`` a HEALTHY run of this shape can need."""

    if per_wave_floor_minutes < 1 or overhead_minutes < 0:
        raise ValueError(
            f"per-wave minutes must be >= 1 and overhead >= 0; got {per_wave_floor_minutes}, {overhead_minutes}"
        )
    return waves(partitions, max_concurrent) * per_wave_floor_minutes + overhead_minutes


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--partitions", type=int, required=True, help="pytest processes one job runs")
    parser.add_argument("--max-concurrent", type=int, required=True, help="how many run at once")
    parser.add_argument("--per-wave-minutes", type=int, default=PER_WAVE_FLOOR_MINUTES)
    parser.add_argument("--overhead-minutes", type=int, default=SETUP_AND_GATE_OVERHEAD_MINUTES)
    parser.add_argument("--cap", type=int, default=None, help="the job's configured timeout-minutes to check")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        floor = derived_floor_minutes(
            args.partitions, args.max_concurrent, args.per_wave_minutes, args.overhead_minutes
        )
    except ValueError as exc:
        print(f"ci_unit_timeout_floor: {exc}", file=sys.stderr)
        return 2
    count = waves(args.partitions, args.max_concurrent)
    print(f"derived floor: {count} wave(s) x {args.per_wave_minutes}m + {args.overhead_minutes}m overhead = {floor}m")
    if args.cap is not None and args.cap < floor:
        print(
            f"ci_unit_timeout_floor: timeout-minutes {args.cap} is BELOW the {floor}m floor of this shape "
            f"({args.partitions} partitions through {args.max_concurrent} slots) -- a healthy run will be cancelled "
            "at the cap. Restore the shape rather than raise the cap past the janitor bound.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
