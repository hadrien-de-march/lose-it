#!/usr/bin/env python3
"""What the CONVERGER says about the slot, and about giving up.

The same split ``scripts/main_ci_report.py`` makes for the batch DECIDER, for
the same reason: the narration is where a wrong CLAIM does its damage, and it
is not the loop's job. ``scripts/main_ci_converge.py`` decides; this says what
each round SAW.

The load-bearing message here is ``yielding``. Measured 2026-08-28, run
33134341251 covering SIX pending ledger SHAs sat at ``jobs=2`` for the whole
open-PR-CI yield — those two being the yield's OWN bookkeeping jobs, so a naive
"jobs > 0 means it is running" reading calls that progress toward a verdict
when NO test lane has started (#7288). It is expected, it is bounded by the
75-minute backstop, and it must NEVER be answered by dispatching again: another
entrant would evict the only run covering the batch.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_gh import ProbeError  # noqa: E402 — bootstrap first
from main_ci_slot import live_runs, log  # noqa: E402 — same bootstrap

#: One reading of the one-slot ``-full`` group, or the reason it was unreadable.
SlotReading = list[dict[str, object]] | str


def observe_slot() -> SlotReading:
    """What is CURRENTLY in the one-slot ``-full`` group, or why we cannot say.

    Recorded per round so ``status`` answers the question an operator actually
    has — "why has nothing been verified yet?". The load-bearing field is
    ``yielding``: measured 2026-08-28, run 33134341251 covering SIX pending
    ledger SHAs sat ``jobs=2`` for the whole open-PR-CI yield. Those two are
    the yield's OWN bookkeeping jobs, so a naive "jobs > 0 means it is running"
    reading calls that progress toward a verdict when NO test lane has started.
    It is expected, bounded by the 75-minute backstop, and must NEVER be
    answered by dispatching again — another entrant would evict the only run
    covering the batch.
    """
    try:
        return [
            {
                "run_id": run.run_id, "head": run.head_sha, "status": run.status,
                "executing": run.executing, "yielding": run.yielding,
            }
            for run in live_runs()
        ]
    except ProbeError as exc:
        return f"slot UNREADABLE: {exc}"


def report_slot(slot: SlotReading) -> None:
    if isinstance(slot, str):
        log(f"  {slot} — the next round re-reads it.")
        return
    for entry in slot:
        if entry["yielding"]:
            log(
                f"  run {entry['run_id']} is YIELDING to open-PR CI — it has jobs but has "
                "reached NO test lane. Expected, bounded by the 75m backstop, and NOT"
            )
            log("    progress toward a verdict. Waiting IS the correct action (#7480).")
        elif entry["executing"]:
            log(f"  run {entry['run_id']} is EXECUTING lanes — waiting for its VERDICT.")
        else:
            log(f"  run {entry['run_id']} is queued with NO jobs — waiting for the slot.")


def report_unconverged(pending: Sequence[str], reason: str) -> None:
    log(f"ERROR main_ci_converge_gave_up — {reason}")
    log(f"  {len(pending)} waiver merge(s) STILL owe a full Main CI VERDICT:")
    for sha in pending:
        log(f"    {sha}")
    log("  Their test lanes never ran and Main CI is push-light, so they are UNVERIFIED.")
    log("  Take it over by hand and own the result: bash scripts/main-ci-batch-flush.sh")
