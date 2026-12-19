#!/usr/bin/env python3
"""The converger's READ-ONLY commands: ``status``, ``report`` and ``ack``.

Split out of ``scripts/main_ci_converge.py`` on the 400-line file cap
(agent-review MEDIUM, #7650). The seam is real rather than arithmetic: that
module DECIDES and LOOPS — it spawns a converger and drives the batch toward a
verdict — while these three only READ what has already been concluded and say
it to a human. Nothing here starts, stops, or influences a converger.

``ack`` is the exception that proves the rule: it writes, but what it writes is
an operator's CLAIM about outcomes they have read, not a fact about CI. That is
why it belongs beside ``report``, whose review token it must quote, rather than
beside the loop.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_batch import (  # noqa: E402 — sys.path bootstrap must precede the import
    RC_CONVERGED,
    RC_UNACCOUNTED,
    RC_UNCONVERGED,
    RC_VERIFIED_RED,
)
from main_ci_converge_outcomes import (  # noqa: E402 — same bootstrap
    describe_outcome,
)
from main_ci_converge_review import (  # noqa: E402 — same bootstrap
    Peeked,
    StaleReview,
    acknowledge,
    announce,
    peek_outstanding,
    review_outstanding,
)
from main_ci_converge_state import (  # noqa: E402 — same bootstrap
    UnreadableState,
    converger_is_live,
    read_state,
)
from main_ci_ledger import read_ledger  # noqa: E402 — same bootstrap
from main_ci_slot import log  # noqa: E402 — same bootstrap


def cmd_status(args: argparse.Namespace) -> int:
    """What the ledger owes and whether anything is driving it. Read-only."""
    pending = read_ledger(args.ledger)
    holder = converger_is_live(args.lock)
    log(f"ledger {args.ledger}: {len(pending)} SHA(s) owing a Main CI VERDICT.")
    for sha in pending:
        log(f"  {sha}")
    if holder is None:
        log("no converger is live on this host.")
        if pending:
            log("  NOTHING is driving these to a verdict. Start one:")
            log("    bash scripts/main-ci-batch-converge.sh")
    else:
        log(f"converger live — {holder}.")
    state_ok = _say_last_state(args.state)
    # PEEK, never review. `report_outstanding` -> `review_outstanding` STAMPS a
    # fresh reported-ids snapshot and token, so calling it here made this
    # command — documented "Read-only" on the line above — rotate the token an
    # operator's pending `ack` had to quote. A monitor polling `status` could
    # therefore keep an outstanding verdict permanently un-acknowledgeable
    # (agent-review MEDIUM #7737, deferred from #7650).
    rc = _say_what_is_unacknowledged(args.outcomes, args.repo_root)
    return rc if rc != RC_CONVERGED or state_ok else RC_UNACCOUNTED


def _say_last_state(path: Path) -> bool:
    """Print the last published state; ``False`` when the state file is BROKEN.

    An absent file is "no round yet" and is fine; a file that exists but is
    unreadable, malformed or not an object is a failed read, and ``status``
    must not exit 0 over it (review MEDIUM on #2305, hstack#2315).
    """
    try:
        state = read_state(path)
    except UnreadableState as exc:
        log(f"ERROR main_ci_converge_state_unreadable — {exc}")
        log(f"  Fix or remove {path}; the next converger round republishes it.")
        return False
    log(f"last published state: {state or '<none — no converger has published a round yet>'}")
    return True


def _say_one_unacknowledged(item: Peeked) -> None:
    """One outstanding outcome, and what a ``report`` WOULD do about it.

    ``status`` must not write, so the supersession is reported in the
    conditional: an operator told only "outstanding" would read a stale entry
    as a live red, which is exactly the misreading the supersession pass exists
    to end (operator ruling 2026-09-03).
    """
    log(f"  {describe_outcome(item.entry)}")
    if item.would_be_superseded_by is not None:
        log(f"    WOULD be superseded by {item.would_be_superseded_by.describe()} — it covers "
            "every SHA this outcome names.")
        log("    'report' APPLIES that (this command never writes).")
    for note in item.notes:
        log(f"    {note}")


def _say_what_is_unacknowledged(outcomes: Path, repo_root: Path) -> int:
    """Name the outstanding outcomes WITHOUT reviewing them, and grade the read.

    Extracted from ``cmd_status`` on the 30-executable-line function cap, and
    the seam is a real responsibility rather than a slice at the count: this
    answers "what is unanswered right now", while its caller answers "what does
    the ledger owe and is anything driving it".
    """
    outstanding_now = peek_outstanding(outcomes, repo_root)
    if not outstanding_now:
        log(f"no unacknowledged converger outcome in {outcomes}.")
        return RC_CONVERGED
    log(f"{len(outstanding_now)} unacknowledged converger outcome(s) in {outcomes}:")
    for item in outstanding_now:
        _say_one_unacknowledged(item)
    # Deliberately NOT printing an ack token: this command did not review them,
    # and handing one out here is exactly the write that made `status` unsafe
    # to poll (agent-review MEDIUM #7737).
    log(
        "  To ACT on these, review them with "
        "'bash scripts/main-ci-batch-converge.sh report' — it prints the token "
        "an 'ack' must quote."
    )
    return RC_UNCONVERGED


def cmd_report(args: argparse.Namespace) -> int:
    """ONLY the outstanding terminal outcomes. Non-zero while any is unanswered.

    Exits ``RC_VERIFIED_RED`` (not the generic ``RC_UNCONVERGED``) when an
    outstanding outcome PROVED a previous waiver merge broken on main. That
    distinction is load-bearing for any merge wrapper that gates on it: it must
    BLOCK the next waiver merge on a proven RED rather than merely warn past
    it, while a bare timeout or operator-only refusal with no proven RED stays
    a loud warning, not a hard block.

    ONE read answers both questions. Displaying the set and classifying it as
    verified-RED used to be two SEPARATE reads of the ledger, so a red outcome
    landing between them was displayed but not classified — and this returned
    the WARN code for a main that was proven broken, which is the single case
    the distinction exists for (agent-review HIGH, #7650).

    It is also the APPLYING path for supersession: an outcome every SHA of
    which a LATER completed run has covered stops being outstanding here, so
    this command's code describes MAIN rather than the age of the ledger
    (operator ruling 2026-09-03). ``status`` only says what it would do.
    """
    review = review_outstanding(args.outcomes, args.repo_root)
    announce(review, args.outcomes)
    if not review:
        log(f"no unacknowledged converger outcome in {args.outcomes}.")
        return RC_CONVERGED
    return RC_VERIFIED_RED if review.verified_red_shas else RC_UNCONVERGED


def cmd_ack(args: argparse.Namespace) -> int:
    """Record that the outcomes of ONE named review have been ACTED on.

    A claim about having acted — never a way to make a red merge quiet — and
    it must name WHICH review it answers. ``--token`` comes from the ``report``
    (or ``ensure``) that displayed them; a stale token means somebody reviewed
    a different set in between, and refusing is the only answer that does not
    clear outcomes this operator never saw (agent-review HIGH, #7650).
    """
    try:
        cleared = acknowledge(args.outcomes, args.token)
    except StaleReview as exc:
        log(f"ERROR main_ci_converge_ack_refused — {exc}")
        return RC_UNCONVERGED
    log(f"acknowledged {cleared} converger outcome(s) in {args.outcomes}.")
    return RC_CONVERGED


def add_ack_arguments(parser: argparse.ArgumentParser) -> None:
    """``--token`` is REQUIRED, and deliberately has no default.

    A defaulted or optional token would let an ack that names no review still
    clear one, which is the whole defect: the operator must quote the report
    they actually read.
    """
    parser.add_argument(
        "--token",
        required=True,
        help="the review token printed by 'report' (or 'ensure') for the "
             "outcomes you have acted on",
    )
