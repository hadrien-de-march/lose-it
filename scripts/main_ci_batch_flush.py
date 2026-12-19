#!/usr/bin/env python3
"""``flush`` — the ONE command that discharges the Main CI batch ledger.

Split out of ``main_ci_batch.py`` on the 400-line cap. Discharge every SHA a
COMPLETED run has now VERIFIED, then cover whatever is still pending with ONE
dispatch. Order matters: discharging first is what makes the flush IDEMPOTENT
— a second run over a fully-verified ledger finds nothing pending and
dispatches nothing, instead of re-dispatching for merges already green.

EXIT CODE PRECEDENCE. The discharge pass runs BEFORE the orphan check, so a RED
verdict (``RC_VERIFIED_RED``) and an orphan refusal (``RC_LEDGER_NOT_ON_MAIN``)
can both be true of the SAME flush — one ledger SHA discharged RED, a
DIFFERENT one off main. The exit code is the RED verdict whenever one was seen
this flush, the orphan refusal only when it was not, and the normal
dispatch/defer path otherwise: a RED verdict says a merge is actually broken,
which is the more urgent fact.

Ported from the porting program's donor ``main_ci_batch.py`` (its ``cmd_flush``
half) by Prompt 14 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.
Left out: the donor's post-flush deploy-evidence warming
(``warm-deploy-evidence.sh``) — a deploy-pipeline optimisation unrelated to the
Main CI batch mitigation and outside every prompt this plan names.

Guard test: tests/test_main_ci_discharge.py
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_batch as batch  # noqa: E402
from main_ci_ledger import (  # noqa: E402
    Discharge,
    classify_resolvability,
    discharge_verdicts,
    read_ledger,
    refuse_orphans,
)
from main_ci_slot import ProbeError, fetched_main_tip, log  # noqa: E402


def _resolved_tip(repo_root: Path) -> str | None:
    """``origin/main`` as this checkout sees it, or ``None`` having said why."""
    try:
        return fetched_main_tip(repo_root)
    except ProbeError as exc:
        log(f"ERROR — could not resolve origin/main locally: {exc}")
        log("  Nothing was discharged and NOTHING was dispatched; the ledger is untouched.")
        return None


def _discharge_pass(ledger: Path, pending: list[str], repo_root: Path) -> Discharge | None:
    """The flush's discharge half, or ``None`` having said why it could not run.

    An unreadable run listing is NEVER a reason to carry on into the dispatch:
    it is the SAME listing that would say whether a run is EXECUTING, so
    proceeding is a blind dispatch, which evicts.
    """
    try:
        return discharge_verdicts(ledger, pending, repo_root)
    except ProbeError as exc:
        log(f"ERROR — could not list the COMPLETED Main CI runs: {exc}")
        log("  Refusing to dispatch blind: the slot read that just failed is the same one that")
        log("  would tell us whether a run is EXECUTING, and a blind dispatch EVICTS it.")
        log("  Nothing was discharged and NOTHING was dispatched; the ledger is untouched.")
        return None


def _orphan_or_dispatch(args: argparse.Namespace, tip: str, verdict_rc: int) -> int:
    remaining = read_ledger(args.ledger)
    if not remaining:
        log("every ledger SHA now has a VERDICT — nothing left to dispatch.")
        return verdict_rc
    if refuse_orphans(remaining, tip, args.repo_root):
        if verdict_rc == batch.RC_VERIFIED_RED:
            log(
                f"  a RED verdict was ALSO reached this flush — exiting {batch.RC_VERIFIED_RED} "
                f"(verified RED), not {batch.RC_LEDGER_NOT_ON_MAIN} (orphan): the failed Main CI "
                "run is the more urgent fact."
            )
            return batch.RC_VERIFIED_RED
        return batch.RC_LEDGER_NOT_ON_MAIN
    decided = batch.decide(tip, args)
    return verdict_rc if decided == batch.RC_OK else decided


def cmd_flush(args: argparse.Namespace) -> int:
    ledger: Path = args.ledger
    pending = read_ledger(ledger)
    if not pending:
        log(f"ledger {ledger} is empty — nothing to flush.")
        return batch.RC_OK
    log(f"ledger {ledger} holds {len(pending)} merge SHA(s) still owing a Main CI VERDICT.")
    resolvability = classify_resolvability(pending, args.repo_root, f"the ledger {ledger}")
    if resolvability.unresolvable:
        return batch.RC_SHA_UNRESOLVABLE
    if resolvability.undetermined:
        log(f"  The ledger {ledger} is UNTOUCHED; NOTHING was discharged or dispatched.")
        log(f"  Cause: {resolvability.fetch_failure or 'no fetch backed the absence'}")
        return batch.RC_SHA_UNDETERMINED
    tip = _resolved_tip(args.repo_root)
    if tip is None:
        return batch.RC_UNACCOUNTED
    verdict = _discharge_pass(ledger, pending, args.repo_root)
    if verdict is None:
        return batch.RC_UNACCOUNTED
    verdict_rc = batch.RC_VERIFIED_RED if verdict.red else batch.RC_OK
    return _orphan_or_dispatch(args, tip, verdict_rc)
