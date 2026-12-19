"""Backoff + escalation-comment + state-mutation helpers for the
codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._compute_backoff`` / ``_compute_claim_backoff`` /
``_post_claim_exhaustion_comment`` are thin wrappers that delegate
here.

The post-child STATE-MUTATION helper ``apply_child_outcome_to_state``
is also lifted here. It receives the post-run snapshot info as
inputs (rather than calling ``fetch_snapshot`` / ``compute_fingerprint``
/ ``latest_escalation_comment`` itself) so the daemon module's
patched-by-tests bindings drive the I/O while the pure-state
mutation lives in this module.
"""

from __future__ import annotations

import logging
import subprocess
import time
from collections.abc import Callable

from codex_own_pr._attribution import attribute_comment
from codex_own_pr._claim_exhaustion_notice import (
    claim_exhaustion_body,
    clear_claim_exhaustion_streak,
    log_failed_gh,
    log_missing_gh,
)
from codex_own_pr._completion_backoff import capped_backoff
from codex_own_pr._completion_head_evidence import classify_head_change
from codex_own_pr._completion_log_evidence import (
    _truncate_summary_line as _truncate_summary_line,
)
from codex_own_pr._completion_log_evidence import (
    child_log_user_decision_summary as child_log_user_decision_summary,
)
from codex_own_pr._completion_log_evidence import (
    log_child_log_tail as log_child_log_tail,
)
from codex_own_pr._completion_state import _apply_completion_branch, _finalize_completion, _record_completion
from codex_own_pr._completion_state_context import _CompletionContext
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.child import ChildOutcome
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import PRState

logger = logging.getLogger("codex_own_pr.daemon")

_BACKOFF_CAP: float = 300.0
_CLAIM_BACKOFF_CAP: float = 60.0
_CLAIM_EXHAUSTION_EXIT: int = 75
_CLAIM_EXHAUSTION_ESCALATE_AFTER: int = 3
_CLAIM_EXHAUSTION_COMMENT_SIGIL = "own-pr-daemon:pool-exhausted"

# Clamp the backoff exponent before computing ``2 ** exponent``. A daemon
# that keeps re-probing one stuck PR drives ``failure_count`` /
# ``claim_exhaustion_count`` into the thousands; the un-clamped
# ``2 ** (count - 1)`` then becomes an int too large to convert to float
# (``count`` 1024 -> ``float(interval) * 2 ** 1023`` raised
# ``OverflowError: int too large to convert to float``, crashing the launch
# path). The backoff already saturates at its cap by exponent ~9 for any
# real poll interval, so this ceiling changes no in-range value while
# keeping the intermediate power float-representable.
_MAX_BACKOFF_EXPONENT: int = 64


def compute_backoff(state: PRState, interval: int) -> float:
    """Exponential backoff: interval * 2^(failures-1), capped at 300s."""
    return capped_backoff(state.failure_count, interval, _MAX_BACKOFF_EXPONENT, _BACKOFF_CAP)


def compute_claim_backoff(state: PRState, interval: int) -> float:
    """Exponential backoff for pool-exhaustion retries, capped at 60s.

    Keyed on ``claim_exhaustion_count`` (not ``failure_count``) so
    the claim-failure retry cadence is bounded independently of
    generic workflow failures. The tighter cap keeps the daemon
    responsive: the issue (hstack#156) reports the existing 300s
    cap leaving 5-minute gaps between silent retries after pool
    exhaustion, hours of inaction before the operator noticed.
    """
    return capped_backoff(state.claim_exhaustion_count, interval, _MAX_BACKOFF_EXPONENT, _CLAIM_BACKOFF_CAP)


def post_claim_exhaustion_comment(pr_number: int, streak: int) -> bool:
    """Post the one-shot pool-exhaustion escalation comment on the PR.

    Returns True when the ``gh pr comment`` subprocess succeeded.
    On any failure (``gh`` missing, non-zero exit), logs a
    prominent ERROR so the silent-stall mode from hstack#156 is
    replaced by a visible signal in the daemon log even when the
    comment can't be posted.
    """
    body = claim_exhaustion_body(streak, _CLAIM_BACKOFF_CAP, _CLAIM_EXHAUSTION_COMMENT_SIGIL)
    body = attribute_comment(body, extra=f"event=claim-exhaustion streak={streak}")
    try:
        subprocess.run(
            [gh_executable(), "pr", "comment", str(pr_number), "--body", body],
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        log_missing_gh(pr_number, streak)
        return False
    except subprocess.CalledProcessError as exc:
        log_failed_gh(pr_number, streak, exc)
        return False
    logger.warning(
        "PR #%d: posted one-shot pool-exhaustion escalation comment (streak=%d); sigil=%s.",
        pr_number,
        streak,
        _CLAIM_EXHAUSTION_COMMENT_SIGIL,
    )
    return True


def apply_child_outcome_to_state(
    state: PRState,
    pr_number: int,
    interval: int,
    outcome: ChildOutcome,
    post_snapshot: PRSnapshot | None,
    post_fingerprint: str,
    latest_escalation_published_at: str,
    latest_escalation_body: str,
    child_log_decision_summary: str,
    previous_blocked_comment_floor: str,
    utc_now_iso: Callable[[], str],
    post_claim_exhaustion: Callable[[int, int], bool],
) -> None:
    """Mutate ``state`` to reflect ``outcome`` + post-run snapshot info.

    Pure state-mutation: snapshot fetching + compute_fingerprint +
    latest_escalation_comment lookups happen in the caller (which
    must use ``daemon_module``-level bindings so test
    monkeypatches intercept them) and the results are passed in.
    """
    ctx = _CompletionContext(
        state, pr_number, interval, outcome, post_snapshot, post_fingerprint,
        latest_escalation_published_at, latest_escalation_body,
        child_log_decision_summary, previous_blocked_comment_floor,
        utc_now_iso, post_claim_exhaustion, classify_head_change(outcome, post_snapshot),
        compute_backoff, compute_claim_backoff, time.time, logger,
        _CLAIM_EXHAUSTION_EXIT, _CLAIM_EXHAUSTION_ESCALATE_AFTER, _CLAIM_BACKOFF_CAP,
    )
    _record_completion(ctx)
    clear_claim_exhaustion_streak(state, pr_number, outcome.exit_code, _CLAIM_EXHAUSTION_EXIT)
    _apply_completion_branch(ctx)
    _finalize_completion(ctx)
