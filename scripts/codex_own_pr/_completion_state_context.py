"""Inputs and injected bindings for one completion-state transition."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from codex_own_pr._completion_head_evidence import HeadDisposition
from codex_own_pr.child import ChildOutcome
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import PRState


@dataclass
class _CompletionContext:
    state: PRState
    pr_number: int
    interval: int
    outcome: ChildOutcome
    post_snapshot: PRSnapshot | None
    post_fingerprint: str
    latest_escalation_published_at: str
    latest_escalation_body: str
    child_log_decision_summary: str
    previous_blocked_comment_floor: str
    utc_now_iso: Callable[[], str]
    post_claim_exhaustion: Callable[[int, int], bool]
    disposition: HeadDisposition
    compute_backoff: Callable[[PRState, int], float]
    compute_claim_backoff: Callable[[PRState, int], float]
    time_now: Callable[[], float]
    logger: logging.Logger
    claim_exit: int
    claim_escalate_after: int
    claim_backoff_cap: float
    set_user_decision_block_this_completion: bool = False
