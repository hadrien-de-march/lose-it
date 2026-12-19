#!/usr/bin/env python3
"""What the batch DECIDER says to the operator, and nothing it decides.

Split out of ``main_ci_batch.py``: that module answers "dispatch, defer, wait
or supersede", this one turns each answer into lines an operator can act on
without opening the code. Every message here is written against the
DISCHARGE-ON-VERDICT-NEVER-ON-START contract, so a dispatched or executing run
is reported as STARTED and the SHAs as still PENDING; none of these functions
touches the ledger.

Three rules the wording is held to:

  * ``jobs == 0`` is never reported as a failure without saying WHICH of its
    four causes it is (:data:`FOUR_CAUSES`). Only one of them is benign, and
    the run's own status separates none of them.
  * coverage that could not be PROVEN locally is said to be unprovable, never
    folded into "not covered" or "covered".
  * an eviction our own dispatch caused names BOTH runs and says plainly that
    nothing can undo it.

The reading half is ``main_ci_slot.py``, the ledger and its discharge
``main_ci_ledger.py``, the lock ``main_ci_lock.py``.

Ported from the porting program's donor ``main_ci_report.py`` by Prompt 14 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_batch.py
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_slot import Run, covers, log  # noqa: E402

FOUR_CAUSES = (
    "  jobs=0 has FOUR causes and the run status alone separates none of them:\n"
    "    1. reaped by a runner-health watchdog;\n"
    "    2. selected nothing (completed+success — wrong dispatch inputs);\n"
    "    3. EVICTED from the one-slot main-ci-<ref>-full group (completed+cancelled);\n"
    "    4. legitimately queued behind the slot (NOT completed — the benign one).\n"
)


def report_coverage(sha: str, run: Run, repo_root: Path) -> None:
    if covers(sha, run.head_sha, repo_root) is False:
        log(f"  {sha} is NOT covered by {run.describe()} — it must be flushed later.")
    else:
        log(
            f"  coverage of {sha} by {run.describe()} is UNPROVABLE locally (objects not present) "
            "— treating it as NOT covered."
        )


def report_started(run: Run, sha: str) -> None:
    """A CONFIRMED start, said in the only terms that are true: the run exists,
    and NOTHING has been verified yet."""
    log(f"CONFIRMED started: {run.describe()}.")
    if run.yielding:
        log("  It has reached NO test lane yet — it is in the pool-fairness yield (waiting for")
        log("  open-PR CI to drain first). This is EXPECTED, not a fault, and NOT progress toward a")
        log("  verdict. Do NOT re-dispatch: another entrant would EVICT it.")
    log(f"  {sha} and every other ledger SHA remain PENDING until run {run.run_id}")
    log("  COMPLETES with a verdict — a started run can still be CANCELLED mid-pytest, which is the")
    log("  very eviction this mechanism exists for. Discharge on verdict:")
    log("    bash scripts/main-ci-batch-flush.sh")


def report_queued(run: Run, sha: str, ledger: Path, holder: bool) -> None:
    """Cause 4 — legitimately queued behind the slot, the HEALTHY jobs==0 state."""
    log(f"{run.describe()} is queued with no jobs yet — cause 4, and CORRECT.")
    log("  Do NOT re-dispatch it: another entrant would EVICT this valid mitigation.")
    if not holder:
        log("  No job-bearing full run holds the slot; if runners are free this wait is UNEXPLAINED")
        log("  — escalate rather than dispatching again.")
    log(f"  {sha} stays in {ledger}; a later flush DEFERS to this run, it never evicts it.")


def report_completed_no_jobs(run: Run, sha: str, ledger: Path) -> None:
    """Causes 1-3 — the run is over and it executed nothing. Named explicitly:
    a default-case "completed with no jobs" would hide WHICH failure this is."""
    reason = {
        "cancelled": "was EVICTED from the one-slot group (cause 3) — flush again later",
        "success": "SELECTED NOTHING (cause 2) — the dispatch inputs are wrong; fix them, do NOT re-dispatch",
    }.get(run.conclusion, f"completed '{run.conclusion}' with no jobs")
    log(f"ERROR — {run.describe()} {reason}. {sha} stays in {ledger}.")


def report_eviction(victims: Sequence[Run], our_run_id: int) -> None:
    for run in victims:
        log(
            f"ERROR main_ci_batch_evicted_an_unseen_run — our dispatch (run {our_run_id}) EVICTED "
            f"{run.describe()}, which was EXECUTING and was ABSENT from the pre-dispatch survey."
        )
    log("  It started inside the survey->dispatch window, so a dispatcher OUTSIDE this host's batch")
    log("  lock made it (another host, or a hand-run `gh workflow run`).")
    log("  A cancel cannot be undone: whatever that run was verifying is now UNVERIFIED, and its")
    log("  owner must re-dispatch it once this slot frees.")
