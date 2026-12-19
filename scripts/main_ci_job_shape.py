#!/usr/bin/env python3
"""The job and step vocabulary a Main CI full-run reading is keyed on.

``main_ci_slot_run.Run.proved_nothing`` answers "did this completed run measure
anything about the code?" from the run's JOB list, never from its conclusion.
That question needs four vocabularies, kept here so every reader of a Main CI
run (the slot today; the batch ledger and the verdict watchdog in later prompts
of the porting program) asks it with the same words:

  * which conclusions mean a job RAN and did not pass (:data:`LANE_FAILED`);
  * which jobs are CONTROL jobs that run before any test lane (the selector and
    the pool-fairness yield), which are ADVISORY, and which only AGGREGATE;
  * which step obtains the code (:data:`CODE_CHECKOUT_STEP_NAME`), so a failing
    control job can be PROVEN to have died before it had any code to test;
  * which jobs are TEST jobs. That one is consumer policy — a lane matrix is a
    consumer's own — so it is never a constant here: it arrives as the
    ``.hstack.yaml`` ``main_ci.test_job_prefixes`` list (:func:`is_test_job`).

The control, advisory and aggregate names are the job names of the push-light
Main CI workflow this program ports (``templates/ci/workflows/main-ci.yml.j2``,
porting-program Prompt 16, which pins them with a guard test when it lands). A
workflow that does not declare them loses nothing: an unknown control job is
simply never exempted, which KEEPS a verdict rather than discarding one.

Ported from the porting program's donor (``main_verdict_state.py`` and
``main_ci_slot.py``) by Prompt 13 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_false_red_no_lanes.py
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_gh import ProbeError  # noqa: E402

#: Conclusions that mean a job RAN and did not pass. ``timed_out`` and
#: ``startup_failure`` are terminal failures as much as ``failure`` is: reading
#: only the literal ``failure`` makes the other two look like "nothing failed",
#: the direction that discards a genuine RED.
LANE_FAILED: frozenset[str] = frozenset({"failure", "timed_out", "startup_failure"})
#: A job carrying this NEVER ran (its ``if:`` was false or a dependency failed).
#: The EMPTY string is deliberately absent: a completed job always carries a
#: conclusion, so a blank one is an unreadable job, not a skipped one.
SKIPPED_CONCLUSIONS: frozenset[str] = frozenset({"skipped"})
#: A job the runner could not BEGIN: GitHub serves it with an empty ``steps``
#: list, so it executed nothing, the checkout included.
NEVER_STARTED_CONCLUSIONS: frozenset[str] = frozenset({"startup_failure"})
#: The pool-fairness yield: a non-push run waits here for open-PR CI to drain.
YIELD_JOB_NAME = "wait for open-PR CI (main yields)"
#: Jobs that run BEFORE any test lane. A run showing only these has started and
#: is verifying nothing yet.
CONTROL_JOB_NAMES: frozenset[str] = frozenset({"select-main-lanes", YIELD_JOB_NAME})
#: Jobs whose failure is not a Main CI failure, by the workflow's own decree.
ADVISORY_JOBS: frozenset[str] = frozenset({YIELD_JOB_NAME})
#: Jobs that REPORT on other jobs and measure nothing themselves.
AGGREGATE_JOBS: frozenset[str] = frozenset({"ci"})
#: The ``name:`` of the step in which a job obtains the code.
CODE_CHECKOUT_STEP_NAME = "Checkout"


def is_advisory(name: str) -> bool:
    """Is this job's failure explicitly not a run failure?"""
    return name in ADVISORY_JOBS


def is_aggregate(name: str) -> bool:
    """Does this job only report on other jobs?"""
    return name in AGGREGATE_JOBS


def is_test_job(name: str, test_job_prefixes: Sequence[str]) -> bool:
    """Is ``name`` one of the consumer's declared test jobs?

    PREFIXES, not exact names: GitHub renders a matrix job as ``pytest-db (3)``,
    so equality would miss every shard of a sharded lane and read a full run as
    one that ran no test. Over-matching errs toward "a test ran", which KEEPS a
    verdict; that is the safe direction for every caller.
    """
    return any(name.startswith(prefix) for prefix in test_job_prefixes if prefix)


def require_finished_job(run_id: int, job: dict[str, object], conclusion: str) -> None:
    """A FINISHED job must carry a conclusion, and steps each with a name, a number
    and a conclusion. Measured 2026-09-11: GitHub serves every finished job and
    its steps concluded (a job cancelled before it began serves ``steps: []``);
    anything else would be guessed at, so it fails loud."""
    if not conclusion:
        raise ProbeError(f"gh run view {run_id}: finished job {job['name']!r} carries no conclusion: {job!r}")
    steps = job.get("steps")
    if not isinstance(steps, list):
        raise ProbeError(f"gh run view {run_id}: finished job {job['name']!r} carries no steps list: {steps!r}")
    for step in steps:
        readable = (
            isinstance(step, dict)
            and isinstance(step.get("name"), str)
            and isinstance(step.get("number"), int)
            and isinstance(step.get("conclusion"), str)
            and bool(step.get("conclusion"))
        )
        if not readable:
            raise ProbeError(
                f"gh run view {run_id}: finished job {job['name']!r} has an unreadable step {step!r}; "
                f"its failure cannot be placed before or after the checkout."
            )


def failed_before_code(job: object) -> bool:
    """Did this job PROVABLY fail before it obtained the code?

    A step-level question, because the job-level answer is ambiguous: the
    selector concludes ``failure`` both when the checkout dies on a stale
    ``.git/index.lock`` (no code, no verdict) and when a script it runs AFTER
    the checkout fails over the code (a real RED). Two proofs are accepted: a
    ``startup_failure`` job whose steps show nothing executed, and a job whose
    every failing step is at or before :data:`CODE_CHECKOUT_STEP_NAME`.

    Every clause that cannot be established returns ``False`` — "not proven
    pre-code" — which leaves the job's failure standing as a verdict.
    """
    if not isinstance(job, dict):
        return False
    steps = job.get("steps")
    if not isinstance(steps, list):
        return False
    if job.get("conclusion") in NEVER_STARTED_CONCLUSIONS:
        # Checked against the steps, not taken on trust: every step shown must
        # be EXPLICITLY skipped. An executed step contradicts the label, and a
        # step we cannot read (not an object, no conclusion) proves nothing —
        # neither may grant the proof.
        return all(isinstance(step, dict) and step.get("conclusion") in SKIPPED_CONCLUSIONS for step in steps)
    return _failures_precede_checkout(steps)


def _failures_precede_checkout(steps: list[object]) -> bool:
    """Every failing step is numbered at or before the FIRST checkout step.

    The FIRST, because the code is in hand from that step on: in a job that
    checks out again later, every step in between already had the code, and a
    failure there is a statement about it.
    """
    checkout_number: int | None = None
    failed_numbers: list[int] = []
    for step in steps:
        if not isinstance(step, dict):
            return False
        name, number, conclusion = step.get("name"), step.get("number"), step.get("conclusion")
        if not isinstance(name, str) or not isinstance(number, int) or not isinstance(conclusion, str):
            # An unreadable step may be a failure AFTER the checkout.
            return False
        if name == CODE_CHECKOUT_STEP_NAME:
            checkout_number = number if checkout_number is None else min(checkout_number, number)
        if isinstance(conclusion, str) and conclusion in LANE_FAILED:
            failed_numbers.append(number)
    if checkout_number is None or not failed_numbers:
        # No checkout to position against, or a failure no step reports: the
        # failure cannot be proven to predate the code.
        return False
    return all(number <= checkout_number for number in failed_numbers)
