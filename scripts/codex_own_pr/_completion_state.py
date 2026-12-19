"""Select the original completion branch, then apply its final escalation fence."""

from __future__ import annotations

from codex_own_pr._completion_decision_state import (
    _apply_ambiguous_decision,
    _apply_exit_decision,
    _apply_log_decision,
    _apply_visible_comment,
)
from codex_own_pr._completion_state_context import _CompletionContext


def _record_completion(ctx: _CompletionContext) -> None:
    if ctx.outcome.exit_code != ctx.claim_exit and not (
        ctx.disposition.superseded_by_head_change or ctx.disposition.ambiguous_user_decision_after_head_change
    ):
        ctx.state.run_count += 1
    ctx.state.last_exit = (
        0
        if ctx.disposition.superseded_by_head_change
        else 1
        if ctx.disposition.ambiguous_user_decision_after_head_change
        else ctx.outcome.exit_code
    )


def _apply_completion_branch(ctx: _CompletionContext) -> None:
    if ctx.disposition.superseded_by_head_change:
        _apply_superseded(ctx)
    elif not _apply_escalation_or_success(ctx):
        _apply_failed_completion(ctx)


def _apply_escalation_or_success(ctx: _CompletionContext) -> bool:
    if _has_visible_comment(ctx):
        _apply_visible_comment(ctx)
    elif (
        ctx.child_log_decision_summary
        and not ctx.disposition.ambiguous_user_decision_after_head_change
        and ctx.post_snapshot is None
    ):
        _apply_log_decision(ctx)
    elif ctx.outcome.exit_code == 0:
        if ctx.post_snapshot is not None:
            _apply_success(ctx)
        else:
            _apply_missing_snapshot(ctx)
    else:
        return False
    return True


def _has_visible_comment(ctx: _CompletionContext) -> bool:
    return bool(
        ctx.latest_escalation_published_at
        and not ctx.disposition.ambiguous_user_decision_after_head_change
        and (
            not ctx.state.blocked_comment_floor_published_at
            or ctx.latest_escalation_published_at > ctx.state.blocked_comment_floor_published_at
        )
    )


def _apply_failed_completion(ctx: _CompletionContext) -> None:
    if ctx.outcome.exit_code == ctx.claim_exit:
        _apply_claim_exhaustion(ctx)
    elif ctx.disposition.ambiguous_user_decision_after_head_change:
        _apply_ambiguous_decision(ctx)
    elif ctx.outcome.exit_code == 23:
        _apply_exit_decision(ctx)
    else:
        _apply_other_failure(ctx)


def _new_visible_escalation(ctx: _CompletionContext) -> bool:
    return bool(
        ctx.latest_escalation_published_at
        and not ctx.disposition.superseded_by_head_change
        and not ctx.disposition.ambiguous_user_decision_after_head_change
        and ctx.post_snapshot is not None
        and (
            not ctx.previous_blocked_comment_floor
            or ctx.latest_escalation_published_at > ctx.previous_blocked_comment_floor
        )
    )


def _apply_final_escalation(ctx: _CompletionContext) -> None:
    assert ctx.post_snapshot is not None
    ctx.state.blocked_on_user_decision = True
    ctx.set_user_decision_block_this_completion = True
    ctx.state.blocked_comment_published_at = ctx.latest_escalation_published_at
    ctx.state.blocked_comment_anchor_is_synthetic = False
    ctx.state.blocked_comment_summary = ctx.latest_escalation_body or ctx.child_log_decision_summary
    ctx.state.blocked_head_oid = ctx.post_snapshot.head_oid
    ctx.state.failure_count = 0
    ctx.state.next_retry_epoch = 0.0


def _clear_decision_block(ctx: _CompletionContext) -> None:
    ctx.state.blocked_on_user_decision = False
    ctx.state.blocked_comment_published_at = ""
    ctx.state.blocked_comment_floor_published_at = ""
    ctx.state.blocked_comment_anchor_is_synthetic = False
    ctx.state.blocked_comment_summary = ""
    ctx.state.blocked_head_oid = ""


def _finalize_completion(ctx: _CompletionContext) -> None:
    if _new_visible_escalation(ctx):
        _apply_final_escalation(ctx)
    elif (
        ctx.outcome.exit_code == 0
        and not ctx.disposition.superseded_by_head_change
        and not ctx.set_user_decision_block_this_completion
    ):
        _clear_decision_block(ctx)
    ctx.state.last_attempt_fingerprint = ctx.post_fingerprint


def _apply_superseded(ctx: _CompletionContext) -> None:
    ctx.state.superseded_by_head_change_count += 1
    ctx.state.last_superseded_old_head_oid = ctx.outcome.launch_head_oid
    ctx.state.last_superseded_new_head_oid = ctx.outcome.superseded_by_head_oid or (
        ctx.post_snapshot.head_oid if ctx.post_snapshot is not None else ""
    )
    ctx.state.last_superseded_at = ctx.utc_now_iso()
    ctx.state.last_superseded_exit = ctx.outcome.exit_code
    ctx.state.failure_count = 0
    ctx.state.next_retry_epoch = 0.0
    ctx.state.daemon_block_reason = ""
    ctx.state.blocked_on_user_decision = False
    ctx.state.blocked_comment_published_at = ""
    ctx.state.blocked_comment_floor_published_at = ""
    ctx.state.blocked_comment_anchor_is_synthetic = False
    ctx.state.blocked_comment_summary = ""
    ctx.state.blocked_head_oid = ""
    ctx.logger.info(
        "PR #%d child completed after being superseded by a head change "
        "(old_head=%s new_head=%s child_exit=%d); treating as a "
        "non-failure and scheduling the next run against the latest head",
        ctx.pr_number,
        ctx.state.last_superseded_old_head_oid or "<unknown>",
        ctx.state.last_superseded_new_head_oid or "<unknown>",
        ctx.outcome.exit_code,
    )


def _apply_success(ctx: _CompletionContext) -> None:
    ctx.state.last_success_fingerprint = ctx.post_fingerprint
    ctx.state.failure_count = 0
    ctx.state.next_retry_epoch = 0.0


def _apply_missing_snapshot(ctx: _CompletionContext) -> None:
    # A successful child cannot prove success without its post-run GitHub snapshot.
    ctx.state.last_exit = 1
    ctx.state.failure_count += 1
    ctx.state.next_retry_epoch = ctx.time_now() + ctx.compute_backoff(ctx.state, ctx.interval)
    ctx.logger.warning(
        "PR #%d child exited 0 but post-run snapshot fetch failed — "
        "NOT marking success; treating as transient failure pending retry",
        ctx.pr_number,
    )


def _apply_claim_exhaustion(ctx: _CompletionContext) -> None:
    ctx.state.claim_exhaustion_count += 1
    backoff = ctx.compute_claim_backoff(ctx.state, ctx.interval)
    ctx.state.next_retry_epoch = ctx.time_now() + backoff
    ctx.logger.warning(
        "PR #%d claim-exhaustion backoff: streak=%d  next_retry in %.0fs  (cap=%ds)",
        ctx.pr_number,
        ctx.state.claim_exhaustion_count,
        backoff,
        int(ctx.claim_backoff_cap),
    )
    if ctx.state.claim_exhaustion_count >= ctx.claim_escalate_after and not ctx.state.claim_exhaustion_comment_posted:
        if ctx.post_claim_exhaustion(ctx.pr_number, ctx.state.claim_exhaustion_count):
            ctx.state.claim_exhaustion_comment_posted = True


def _apply_other_failure(ctx: _CompletionContext) -> None:
    fingerprint_changed = ctx.post_fingerprint != "" and ctx.post_fingerprint != ctx.state.last_attempt_fingerprint
    if fingerprint_changed:
        ctx.state.failure_count = 0
        ctx.state.next_retry_epoch = 0.0
    else:
        ctx.state.failure_count += 1
        backoff = ctx.compute_backoff(ctx.state, ctx.interval)
        ctx.state.next_retry_epoch = ctx.time_now() + backoff
        ctx.logger.info(
            "PR #%d backoff: failure_count=%d  next_retry in %.0fs",
            ctx.pr_number,
            ctx.state.failure_count,
            backoff,
        )
