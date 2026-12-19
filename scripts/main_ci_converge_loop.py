#!/usr/bin/env python3
"""Drive the Main CI batch ledger to a VERDICT without an agent babysitting it.

WHY THIS EXISTS
===============
A merge taken under the focus-review waiver merged code whose test lanes never
ran, so it owes a full Main CI run whose result the merging agent OWNS. The
donor measured that the obligation cannot be discharged by DISPATCHING: the
one-slot ``main-ci-<ref>-full`` group cancels EXECUTING runs too, so a burst of
waiver merges — precisely what a focus window produces — guarantees its own
mitigations kill each other.

``main_ci_batch.py`` makes the DECISION correct: it never evicts an executing
run and discharges strictly on a COMPLETED verdict. What it does not make
correct is CONVERGENCE: every path that cannot dispatch ends by telling a human
to "run main-ci-batch-flush.sh later", and nothing runs it. An obligation whose
discharge depends on an agent polling for hours is one people learn to ignore.

This module is that missing half: a bounded, single-instance, detached loop
that re-runs the SAME flush decision until every ledger SHA has a VERDICT.
Retrying is SAFE only because each round re-reads the slot and defers rather
than evicting. It adds NO discharge path: the flush is still the one place a
SHA leaves the ledger.

A DETACHED PROCESS'S EXIT CODE GOES NOWHERE. So every TERMINAL outcome is
appended to a durable ledger (``main_ci_converge_outcomes.py``) and stays
OUTSTANDING until someone acknowledges having ACTED on it; ``report`` exits
non-zero while anything is.

WHAT IT DOES NOT DO. It discharges and dispatches nothing directly — both go
through ``main_ci_batch_flush``. It never spins on a condition only an operator
can clear (``OPERATOR_RCS`` stops the loop). It never runs forever: the
deadline (``main_ci.converge_timeout_minutes``) is bounded and its expiry is a
LOUD ``RC_UNCONVERGED`` naming every SHA still owed. And it never runs twice:
its lock is deliberately NOT the batch lock — this one is held for the
daemon's whole life, and the batch lock must be free between rounds so a
merging agent's ``dispatch-or-defer`` never queues behind our sleep.

Split out of the entry point ``main_ci_converge.py`` on the 400-line cap.
Ported from the donor's ``main_ci_converge.py`` by Prompt 15 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_converge.py
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_batch  # noqa: E402
import main_ci_batch_cli  # noqa: E402
from main_ci_converge_report import observe_slot, report_slot, report_unconverged  # noqa: E402
from main_ci_converge_review import report_outstanding  # noqa: E402
from main_ci_converge_state import ConvergerBusy, ConvergeRun, converger_is_live, converger_lock  # noqa: E402
from main_ci_ledger import observe_discharges, read_ledger  # noqa: E402
from main_ci_slot import log  # noqa: E402

#: A refusal no waiting can clear. The loop STOPS and names it.
RC_NEEDS_OPERATOR = 27

#: Flush codes a LATER round can legitimately turn into a verdict: the
#: dispatch was unaccounted for, no run survived, a run from outside this
#: host's lock was evicted, or a failed fetch left a SHA's existence unproven.
TRANSIENT_RCS = (
    main_ci_batch.RC_UNACCOUNTED,
    main_ci_batch.RC_NO_RUN,
    main_ci_batch.RC_EVICTED_UNSEEN_RUN,
    main_ci_batch.RC_SHA_UNDETERMINED,
)
#: Flush codes only an operator can clear. Never retried: a ledger row naming
#: a commit that does not exist can never be proven covered, so retrying it
#: would grind to the deadline burying every genuinely pending SHA.
OPERATOR_RCS = (
    main_ci_batch.RC_LEDGER_NOT_ON_MAIN,
    main_ci_batch.RC_GIT_PROBE_FAILED,
    main_ci_batch.RC_SHA_UNRESOLVABLE,
)
CONTINUE_RCS = (main_ci_batch.RC_CONVERGED, main_ci_batch.RC_VERIFIED_RED, *TRANSIENT_RCS)

#: How long ``spawn`` waits for the detached child to PROVE it started by
#: taking the converger lock.
SPAWN_PROOF_SECONDS = 20.0
SPAWN_PROOF_POLL_SECONDS = 0.25
#: The entry point a detached converger is started as.
ENTRY_POINT = Path(__file__).resolve().parent / "main_ci_converge.py"


def flush_round(args: argparse.Namespace) -> int:
    """ONE flush — the same decision ``main-ci-batch-flush.sh`` makes, in-process,
    so there is exactly one implementation of discharge, ancestry and slot
    arbitration. It takes and releases the batch lock itself."""
    argv = ["flush", "--ledger", str(args.ledger), "--repo-root", str(args.repo_root)]
    if Path(args.config).is_file():
        # Only an EXISTING file: the flush treats --config as explicit and
        # would refuse a missing one, where its own discovery would not.
        argv += ["--config", str(args.config)]
    return int(main_ci_batch_cli.main(argv))


def _converged(state: ConvergeRun, ledger: Path) -> int:
    log(f"CONVERGED — the batch ledger {ledger} is empty after {state.rounds} round(s).")
    rc = main_ci_batch.RC_VERIFIED_RED if state.saw_red else main_ci_batch.RC_CONVERGED
    return state.finish("converged", rc, [])


def _stopped_for_operator(state: ConvergeRun, remaining: Sequence[str], why: str) -> int:
    report_unconverged(remaining, why)
    return state.finish("needs_operator", RC_NEEDS_OPERATOR, remaining)


def _one_round(state: ConvergeRun, pending: Sequence[str]) -> tuple[int, list[str]]:
    state.rounds += 1
    log(f"round {state.rounds}: {len(pending)} SHA(s) still owe a verdict; flushing.")
    with observe_discharges() as discharged:
        rc = flush_round(state.args)
    state.note_verdicts(discharged)
    remaining = read_ledger(state.args.ledger)
    state.slot = observe_slot()
    report_slot(state.slot)
    state.publish("running", remaining, rc)
    return rc, remaining


def _stop_reason(rc: int) -> str | None:
    """Why a round's flush code STOPS the loop, or ``None`` to keep going."""
    if rc in OPERATOR_RCS:
        return f"the flush exited {rc} — a refusal only an operator can clear."
    if rc not in CONTINUE_RCS:
        # An UNDOCUMENTED flush code is never read as "keep waiting".
        return f"the flush exited an UNDOCUMENTED code {rc} — not retried blind."
    return None


def loop(args: argparse.Namespace) -> int:
    state = ConvergeRun(args)
    while True:
        pending = read_ledger(args.ledger)
        if not pending:
            return _converged(state, args.ledger)
        rc, remaining = _one_round(state, pending)
        why = _stop_reason(rc)
        if why is not None:
            return _stopped_for_operator(state, remaining, why)
        if not remaining:
            continue
        if state.out_of_time():
            report_unconverged(remaining, state.why_stopped())
            return state.finish("unconverged", main_ci_batch.RC_UNCONVERGED, remaining)
        time.sleep(state.sleep_seconds())


def cmd_run(args: argparse.Namespace) -> int:
    """The loop itself. Exits 0 WITHOUT looping when another converger is live."""
    try:
        with converger_lock(args.lock):
            return loop(args)
    except ConvergerBusy as exc:
        log(f"{exc}")
        log("  Not starting a second one: two dispatchers is what the one-slot group punishes.")
        return main_ci_batch.RC_CONVERGED


def _log_nothing_driving(pending: Sequence[str]) -> None:
    log(f"  {len(pending)} SHA(s) are UNVERIFIED and NOTHING is driving them.")
    log("  Flush by hand and own the result: bash scripts/main-ci-batch-flush.sh")


def proved_started(proc: subprocess.Popen[bytes], args: argparse.Namespace, pending: Sequence[str]) -> bool:
    """Did the detached child actually take the converger lock?

    Popen RETURNING is not proof it is driving anything: the child can start
    and die before it takes its lock (an unwritable lock directory does
    exactly that). Reporting success on that evidence would claim the
    obligation discharged while nothing flushes the ledger.
    """
    deadline = time.monotonic() + SPAWN_PROOF_SECONDS
    holder = converger_is_live(args.lock)
    while holder is None and time.monotonic() < deadline and proc.poll() is None:
        time.sleep(SPAWN_PROOF_POLL_SECONDS)
        holder = converger_is_live(args.lock)
    if holder is not None:
        return True
    exited = proc.poll()
    state = f"exited, rc={exited}" if exited is not None else "still running but lockless"
    log(f"ERROR — the batch converger did not take its lock within {SPAWN_PROOF_SECONDS:g}s "
        f"(pid {proc.pid}, {state}). Its log may say why: {args.log}")
    _log_nothing_driving(pending)
    return False


def _child_argv(args: argparse.Namespace) -> list[str]:
    """The detached ``run``, with every RESOLVED path spelled out. ``--config``
    only for a file that EXISTS: an auto-discovered, absent ``.hstack.yaml``
    passed as ``--config`` would become explicit in the child, which refuses
    an explicit missing file before taking its lock (review HIGH on #2305)."""
    config = ["--config", str(args.config)] if Path(args.config).is_file() else []
    return [
        sys.executable, str(ENTRY_POINT), "run", *config,
        "--ledger", str(args.ledger), "--repo-root", str(args.repo_root),
        "--lock", str(args.lock), "--state", str(args.state), "--log", str(args.log),
        "--outcomes", str(args.outcomes),
        "--interval", str(args.interval), "--max-sec", str(args.max_sec),
        "--max-rounds", str(args.max_rounds),
    ]


def spawn(args: argparse.Namespace, pending: Sequence[str]) -> int:
    args.log.parent.mkdir(parents=True, exist_ok=True)
    handle = open(args.log, "a", encoding="utf-8")  # noqa: SIM115 — owned by the child
    try:
        proc = subprocess.Popen(
            _child_argv(args), stdout=handle, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
            start_new_session=True, cwd=args.repo_root,
        )
    except OSError as exc:
        log(f"ERROR — could not start the batch converger: {exc}")
        _log_nothing_driving(pending)
        return main_ci_batch.RC_UNACCOUNTED
    finally:
        handle.close()
    if not proved_started(proc, args, pending):
        return main_ci_batch.RC_UNACCOUNTED
    log(f"started a detached batch converger (pid {proc.pid}); its log is {args.log}.")
    log(f"  It flushes every {args.interval:g}s until each of the {len(pending)} pending SHA(s)")
    log(f"  has a COMPLETED verdict, or until the {args.max_sec:g}s deadline expires LOUDLY.")
    return main_ci_batch.RC_CONVERGED


def cmd_ensure(args: argparse.Namespace) -> int:
    """Make sure SOMETHING is driving the ledger to a verdict. Idempotent.

    Reports any OUTSTANDING terminal outcome first: a detached converger's
    verdict has no other way to reach a person.
    """
    report_outstanding(args.outcomes, args.repo_root)
    pending = read_ledger(args.ledger)
    if not pending:
        log(f"ledger {args.ledger} is empty — nothing to converge; no converger started.")
        return main_ci_batch.RC_CONVERGED
    holder = converger_is_live(args.lock)
    if holder is not None:
        log(f"a converger is already driving the batch ledger — {holder}.")
        log(f"  {len(pending)} SHA(s) pending; it will flush them until each has a VERDICT.")
        return main_ci_batch.RC_CONVERGED
    return spawn(args, pending)
