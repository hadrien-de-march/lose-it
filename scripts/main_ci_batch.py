#!/usr/bin/env python3
"""Main CI batch mitigation — dispatch a full run WITHOUT evicting one.

``main-ci.yml`` puts every non-push run into ONE ``main-ci-<ref>-full``
concurrency slot, and GitHub keeps at most one PENDING run per group, so a new
entrant CANCELS whatever is there — EXECUTING runs included. This module makes
CLAUDE.md's batch doctrine mechanical. The slot is READ (``main_ci_slot.py``),
never assumed, and the answer is one of four:

  * an EXECUTING run whose head COVERS the SHA — nothing to dispatch; the SHA
    is ledgered and waits for that run's VERDICT;
  * an EXECUTING run that does not cover it — DEFER; ledger the SHA and let
    ``main-ci-batch-flush.sh`` cover the whole batch once the slot frees;
  * a live ``jobs == 0`` run whose head COVERS the SHA — that is OUR queued
    mitigation, correctly waiting. Never evict it;
  * otherwise dispatch ONE run on main, superseding any live ``jobs == 0`` run
    that does NOT cover us (it has done no work, and main has advanced).

After a dispatch, ``jobs == 0`` is CLASSIFIED, never treated as failure. The
ledger is written BEFORE the dispatch, so a crash or an eviction leaves the SHA
pending instead of silently unverified.

DISCHARGE ON VERDICT, NEVER ON START. None of the four answers above
discharges anything: a run whose jobs have materialised has merely STARTED.
``flush`` (``main_ci_batch_flush.py``) is the ONE discharge path
(``main_ci_ledger.discharge_verdicts``).

The pieces: this module DECIDES and owns ``dispatch-or-defer``;
``main_ci_batch_flush.py`` owns ``flush``; ``main_ci_batch_cli.py`` is the
``__main__`` entry point (argparse, the host-wide lock, the ``--repo-root``/
``--config`` resolution) — split out on the 400-line cap;
``main_ci_slot.py`` READS the slot; ``main_ci_ledger.py`` owns the ledger and
the ONE discharge; ``main_ci_lock.py`` serialises everything;
``main_ci_report.py`` turns each decision into operator-facing lines.

SYNCHRONISATION. Surveying the slot and then dispatching is a read-modify-write
on ONE shared resource, and so is every ledger write, so the WHOLE command runs
under one host-wide ``fcntl.flock`` — survey, decision, dispatch, post-dispatch
confirmation. The per-HOST residual it cannot close is mitigated by
``_confirm_no_eviction``, which re-reads the slot after dispatching and exits
non-zero naming any executing run our dispatch killed.

Ported from the porting program's donor ``main_ci_batch.py`` by Prompt 14 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.
``dispatch-or-defer`` first sweeps recent merges made outside it (a GitHub-UI
merge) into the ledger — ``main_ci_batch_reconcile.py``, which also owns the
standalone ``reconcile-merges`` subcommand.

Guard test: tests/test_main_ci_batch.py
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from main_ci_ledger import append_ledger, classify_resolvability, fetch_for_ancestry  # noqa: E402
from main_ci_report import (  # noqa: E402
    FOUR_CAUSES,
    report_completed_no_jobs,
    report_coverage,
    report_eviction,
    report_queued,
    report_started,
)
from main_ci_slot import (  # noqa: E402
    WORKFLOW,
    ProbeError,
    Run,
    Slot,
    covers,
    default_target,
    evicted_unseen_runs,
    gh,
    live_runs,
    log,
    recent_rows,
    resolve_main_tip,
    survey,
    wait_for_new_run,
)

DEFAULT_START_TIMEOUT_SEC = 90
DEFAULT_POLL_SEC = 5

RC_OK = 0
#: The mitigation is NOT accounted for (probe, dispatch or ledger I/O failed).
RC_UNACCOUNTED = 20
#: No run appeared, or the dispatched run COMPLETED with no jobs at all.
RC_NO_RUN = 21
#: A ledger SHA is not an ancestor of origin/main — refuse to flush blind.
#: OUTRANKED by ``RC_VERIFIED_RED`` within one flush (``main_ci_batch_flush``).
RC_LEDGER_NOT_ON_MAIN = 22
#: Our dispatch EVICTED an EXECUTING run absent from the pre-dispatch survey.
RC_EVICTED_UNSEEN_RUN = 23
#: A completed run reached a verdict of ``failure`` on at least one ledger SHA.
#: OUTRANKS ``RC_LEDGER_NOT_ON_MAIN`` within one flush: a failed Main CI run is
#: the more urgent fact.
RC_VERIFIED_RED = 24
#: A git object/ancestry probe failed for a reason OTHER than its documented
#: "missing"/"not an ancestor" answer.
RC_GIT_PROBE_FAILED = 25
#: A SHA offered for the ledger can NEVER be proven covered: not a 40-hex SHA,
#: or absent even after a successful fetch. An operator condition.
RC_SHA_UNRESOLVABLE = 28
#: A well-shaped SHA is absent locally AND the fetch that would have settled it
#: FAILED — TRANSIENT, retried once the fetch works.
RC_SHA_UNDETERMINED = 29
#: The CONVERGER's two codes (``main_ci_converge``) live beside the flush
#: codes they are compared against, so its split modules never re-state them.
RC_CONVERGED = RC_OK
#: The converger's deadline (or ``--max-rounds``) expired with SHAs still owed.
RC_UNCONVERGED = 26


def _pin_identity(repo_root: Path) -> None:
    """Freeze ``GH_TOKEN`` so a peer's ``gh auth switch`` cannot re-point this
    process mid-decision. See ``codex_own_pr._gh_account`` for why."""
    from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token  # noqa: PLC0415

    try:
        pin_gh_token("dispatch or defer a Main CI batch run", repo_root=str(repo_root))
    except GhAccountPinError as exc:
        raise SystemExit(f"main-ci-batch: {exc}") from exc


def _covering(sha: str, runs: Sequence[Run], repo_root: Path) -> Run | None:
    for run in runs:
        if covers(sha, run.head_sha, repo_root) is True:
            return run
    return None


def _record(sha: str, ledger: Path) -> bool:
    """Ledger the SHA as owing a VERDICT. ``False`` (loudly) when the write
    itself failed — the merge is then UNTRACKED, a different failure from "not
    dispatched" and must never be reported as success."""
    try:
        append_ledger(ledger, sha)
    except OSError as exc:
        log(f"ERROR — could not record {sha} in the ledger {ledger}: {exc}")
        log("  This merge is now UNTRACKED for verification. Once the slot frees, run:")
        log("    bash scripts/main-ci-batch-flush.sh")
        return False
    return True


def _classify_new_run(run: Run | None, sha: str, ledger: Path, holder: bool) -> int:
    """Read the dispatched run's state. ``jobs == 0`` is CLASSIFIED, not failed."""
    if run is None:
        log(f"ERROR — no new Main CI run appeared after the dispatch. {sha} stays in {ledger}.")
        print(FOUR_CAUSES, file=sys.stderr)
        return RC_NO_RUN
    if run.executing:
        report_started(run, sha)
        return RC_OK
    print(FOUR_CAUSES, file=sys.stderr)
    if run.live:
        report_queued(run, sha, ledger, holder)
        return RC_OK
    report_completed_no_jobs(run, sha, ledger)
    return RC_NO_RUN


def _confirm_no_eviction(slot: Slot, ours: Run | None, rc: int) -> int:
    """Re-read the slot AFTER the dispatch, still under the host-wide lock."""
    our_run_id = ours.run_id if ours is not None else 0
    try:
        victims = evicted_unseen_runs(slot, our_run_id, recent_rows())
        contenders = [run for run in live_runs() if run.run_id != our_run_id]
    except ProbeError as exc:
        log(f"WARNING — could not re-read the slot after the dispatch: {exc}")
        log("  An eviction of a run this survey never saw would go UNREPORTED here.")
        # A successful incoming rc must not stand: it would claim eviction was
        # checked and clean when it was never checked at all (review MEDIUM).
        return rc if rc != RC_OK else RC_UNACCOUNTED
    for run in contenders:
        log(f"WARNING — {run.describe()} is ALSO unfinished in the one-slot -full group.")
        log("    Our dispatch was meant to be the only entrant; the NEXT one may evict ours.")
    if not victims:
        return rc
    report_eviction(victims, our_run_id)
    return RC_EVICTED_UNSEEN_RUN if rc == RC_OK else rc


def _dispatch(sha: str, slot: Slot, args: argparse.Namespace) -> int:
    ledger: Path = args.ledger
    if not _record(sha, ledger):
        return RC_UNACCOUNTED
    try:
        gh(["workflow", "run", WORKFLOW, "--ref", default_target().branch, "-f", "full=true"])
    except ProbeError as exc:
        log(f"ERROR — the full Main CI dispatch FAILED: {exc}")
        log(f"  {sha} stays in the ledger {ledger}. Dispatch by hand and own the result:")
        log(f"    gh workflow run {WORKFLOW} --ref {default_target().branch} -f full=true")
        return RC_UNACCOUNTED
    log(f"dispatched a full Main CI on main covering {sha}; reading the slot for {args.timeout}s.")
    try:
        latest, holder = wait_for_new_run(slot.newest_id, args.timeout, args.poll)
    except ProbeError as exc:
        log(f"ERROR — could not read back the dispatched run: {exc}. {sha} stays in {ledger}.")
        return RC_UNACCOUNTED
    rc = _classify_new_run(latest, sha, ledger, holder=holder)
    return _confirm_no_eviction(slot, latest, rc)


def _await_executing(sha: str, run: Run, ledger: Path) -> int:
    """An EXECUTING run already covers ``sha``: no dispatch is OWED — and the
    merge is NOT verified yet, since a started run can still be cancelled."""
    log(f"already covered by EXECUTING {run.describe()} — nothing to dispatch.")
    log(f"  {sha} stays PENDING until that run COMPLETES with a verdict; a run that has merely")
    log("  STARTED can still be cancelled mid-pytest. Discharge on verdict:")
    log("    bash scripts/main-ci-batch-flush.sh")
    return RC_OK if _record(sha, ledger) else RC_UNACCOUNTED


def _defer(sha: str, executing: Sequence[Run], ledger: Path, repo_root: Path) -> int:
    log(f"DEFERRING the batch Main CI run — {len(executing)} full run(s) are EXECUTING:")
    for run in executing:
        log(f"  {run.describe()}")
        report_coverage(sha, run, repo_root)
    log("  Dispatching now would EVICT them mid-flight (the one-slot -full group).")
    if not _record(sha, ledger):
        return RC_UNACCOUNTED
    log(f"  Recorded {sha} in {ledger}. When the executing run finishes, run:")
    log("    bash scripts/main-ci-batch-flush.sh")
    return RC_OK


def decide(sha: str, args: argparse.Namespace) -> int:
    """The four-way decision (module docstring). Public: ``main_ci_batch_flush``
    calls it once its own discharge pass has run."""
    ledger: Path = args.ledger
    repo_root: Path = args.repo_root
    # Recorded BEFORE the survey, not just before dispatch: a survey failure
    # used to return unaccounted with NOTHING written, so a resolved, valid
    # merge SHA was silently dropped from the ledger on a transient API error
    # (review HIGH). Idempotent — _dispatch's own _record call below is then a
    # no-op re-check, not a second write.
    if not _record(sha, ledger):
        return RC_UNACCOUNTED
    try:
        slot = survey()
    except ProbeError as exc:
        log(f"ERROR — could not survey the Main CI full-run slot: {exc}")
        log("  Refusing to dispatch blind: a blind dispatch can EVICT an executing run.")
        log(f"  {sha} stays in {ledger}. Check the slot and flush once it is readable:")
        log(f"    gh run list --workflow {WORKFLOW} --event workflow_dispatch")
        return RC_UNACCOUNTED
    executing = [run for run in slot.live if run.executing]
    queued = [run for run in slot.live if not run.executing]
    already = _covering(sha, executing, repo_root)
    if already is not None:
        return _await_executing(sha, already, ledger)
    if executing:
        return _defer(sha, executing, ledger, repo_root)
    waiting = _covering(sha, queued, repo_root)
    if waiting is not None:
        log(f"a queued mitigation already covers {sha}: {waiting.describe()}.")
        log("  Dispatching again would EVICT it. Waiting IS the correct action.")
        return RC_OK if _record(sha, ledger) else RC_UNACCOUNTED
    for run in queued:
        log(f"superseding PENDING {run.describe()} — no work done, and it does not cover {sha}.")
    return _dispatch(sha, slot, args)


def cmd_dispatch_or_defer(args: argparse.Namespace) -> int:
    """Sweep earlier merges FIRST, inside the same lock hold — a merge made
    from the GitHub UI never reaches this command, so every scripted merge is
    also a chance to ledger what the UI merged since — then account for THIS
    merge. The sweep never raises (``account_for_ui_merges``), so it can never
    stop this merge's own SHA from being ledgered; a sweep that did not fully
    account for its window still makes the command exit non-zero once this
    merge is handled."""
    import main_ci_batch_reconcile  # noqa: PLC0415 — it imports this module

    _recorded, swept = main_ci_batch_reconcile.account_for_ui_merges(args.ledger, args.repo_root, args.since_hours)
    rc = _dispatch_or_defer_own(args)
    if rc == RC_OK and not swept:
        log("  This merge is accounted for, but the sweep of earlier merges was NOT (see above).")
        return RC_UNACCOUNTED
    return rc


def _dispatch_or_defer_own(args: argparse.Namespace) -> int:
    """This merge's own SHA: resolve it, ledger it, and decide."""
    try:
        sha = args.sha or resolve_main_tip()
    except ProbeError as exc:
        log(f"ERROR — could not resolve the current main tip: {exc}")
        log("  The merge landed but is NOT recorded for verification. Dispatch by hand:")
        log(f"    gh workflow run {WORKFLOW} --ref {default_target().branch} -f full=true")
        return RC_UNACCOUNTED
    source = "--sha on the command line" if args.sha else "the live main tip from `gh api`"
    resolvability = classify_resolvability([sha], args.repo_root, source)
    if resolvability.unresolvable:
        return RC_SHA_UNRESOLVABLE
    if resolvability.undetermined:
        if not _record(sha, args.ledger):
            return RC_UNACCOUNTED
        log(f"  {sha} is KEPT in {args.ledger}; NOTHING was dispatched this round.")
        log(f"  Cause: {resolvability.fetch_failure or 'no fetch backed the absence'}")
        log("  Retry once the fetch works: bash scripts/main-ci-batch-flush.sh")
        return RC_SHA_UNDETERMINED
    if args.sha:
        # Existence alone (just proven above) is not ANCESTRY: an explicit
        # --sha naming a real but off-mainline commit would otherwise reach
        # decide() and dispatch on main claiming to cover it — a run on main
        # never verifies a commit main does not contain, and a later flush
        # would refuse it as an orphan anyway (review HIGH). A caller that
        # never gave --sha already resolved main's own live tip, which
        # trivially covers itself, so this check only runs for an explicit one.
        rc = _refuse_off_mainline(sha, args)
        if rc is not None:
            return rc
    log(f"batch mitigation for main tip {sha}.")
    return decide(sha, args)


def _refuse_off_mainline(sha: str, args: argparse.Namespace) -> int | None:
    """``None`` when ``sha`` is provably an ancestor of the live main tip;
    otherwise the SHA is recorded (never silently dropped) and a non-zero
    refusal is returned — a dispatch on main cannot verify a commit main does
    not contain.

    Recorded FIRST, before resolving the tip: a SHA already proven to exist
    must never be lost because the ancestry check's OWN API call failed
    (review HIGH) — the merge is real and still owes a verdict either way.
    """
    if not _record(sha, args.ledger):
        return RC_UNACCOUNTED
    try:
        tip = resolve_main_tip()
    except ProbeError as exc:
        log(f"ERROR — could not resolve the current main tip to check ancestry: {exc}")
        log(f"  {sha} stays in {args.ledger}; NOTHING was dispatched this round.")
        return RC_UNACCOUNTED
    fetch_for_ancestry(args.repo_root, [sha, tip])
    if covers(sha, tip, args.repo_root) is True:
        return None
    log(f"ERROR — {sha} is NOT provably an ancestor of origin/main ({tip}).")
    log("  A dispatch on main would NOT cover it — refusing rather than falsely claiming coverage.")
    if not _record(sha, args.ledger):
        return RC_UNACCOUNTED
    log(f"  {sha} is KEPT in {args.ledger}; NOTHING was dispatched this round.")
    return RC_LEDGER_NOT_ON_MAIN


if __name__ == "__main__":
    import main_ci_batch_cli  # noqa: PLC0415

    raise SystemExit(main_ci_batch_cli.main())
