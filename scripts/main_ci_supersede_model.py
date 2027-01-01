"""The two records of the Main CI supersede decision: a run as GitHub lists it, and a cancel to carry out.

``main_ci_supersede_decide`` and ``main_ci_supersede`` re-export both names.
"""

from __future__ import annotations

import dataclasses
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_dispatch_supersede import Ancestry


@dataclasses.dataclass(frozen=True)
class MainCiRun:
    """One Main CI workflow run, reduced to the fields the decision needs."""

    run_id: int
    run_attempt: int
    head_sha: str
    head_branch: str
    event: str  # "push" | "schedule" | "workflow_dispatch" | ...
    # GitHub run statuses: the pre-start live states "queued" | "pending" |
    # "waiting" | "requested" (held by a concurrency group / deployment gate,
    # occupying no runner), the started live state "in_progress", and the
    # terminal "completed". Any non-"completed" status is live.
    status: str
    conclusion: str | None  # None until terminal; "success"/"failure"/"cancelled"/...
    created_epoch: int
    updated_epoch: int  # rerun-aware last activity; attempts reuse the original row
    run_started_epoch: int  # falls back to created_epoch when GitHub omits it
    did_start: bool  # Jobs-API ground truth when explicitly enriched. Without
    # enrichment, strictly-later start timestamps prove True; ambiguous
    # equal/null timestamps on cancelled runs also default True so the
    # starvation bound fails closed. Only an explicit jobs probe may mark such
    # a cancellation False (queued, never occupied a runner).
    # The SHA the run verifies (from its run name; ``head_sha`` for a non-dispatch
    # run without one) and the caller's compare-API proof about it. Both default
    # to "unknown", which keeps a dispatch run (main_ci_dispatch_supersede).
    verified_sha: str | None = None
    ancestry: Ancestry | None = None
    fans_out: bool = False  # its run name marks a called-suite fan-out (``main_ci_dispatch_supersede.fans_out``)


@dataclasses.dataclass(frozen=True)
class CancelAction:
    """A run the caller should cancel, with a log-ready reason."""

    run_id: int
    expected_status: str
    expected_attempt: int
    # Decision-time did_start: False iff this was a FREE reap (a pre-start-status
    # run that had not occupied a runner). The janitor revalidates it at its
    # mutation boundary — a free-reap candidate that started a runner between
    # decision and cancellation is no longer free and must not be cancelled past
    # the K/K+2 bound. A K-bounded candidate (in_progress, or a started-then-
    # gate-held waiting/requested run) carries True and already counts against K.
    expected_did_start: bool
    reason: str
    # A dispatch candidate's SUPERSEDER (the newer run whose verdict discharges
    # it); None for a push run. The mutation boundary re-reads it: an ancestor
    # must not be cancelled once its superseder was itself cancelled.
    superseded_by: int | None = None
    # The run was cancelled before, and only jobs that wait for a machine are left: ending it preempts nothing.
    already_cancelled: bool = False

    @property
    def start_state(self) -> str:
        """What the mutation boundary proves again before it ends the run: ``cancelled``, ``true`` or ``false``."""
        return "cancelled" if self.already_cancelled else str(self.expected_did_start).lower()
