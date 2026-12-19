"""Preserve completion-state branch mutations independently of orchestration."""

from __future__ import annotations

from codex_own_pr._completion_state_context import _CompletionContext


def _apply_visible_comment(ctx: _CompletionContext) -> None:
    ctx.state.blocked_on_user_decision = True
    ctx.set_user_decision_block_this_completion = True
    ctx.state.blocked_comment_published_at = ctx.latest_escalation_published_at
    ctx.state.blocked_comment_anchor_is_synthetic = False
    ctx.state.blocked_comment_summary = ctx.latest_escalation_body or ctx.child_log_decision_summary
    ctx.state.blocked_head_oid = (
        ctx.post_snapshot.head_oid if ctx.post_snapshot is not None else ctx.state.blocked_head_oid
    )
    ctx.state.failure_count = 0
    ctx.state.next_retry_epoch = 0.0


def _apply_log_decision(ctx: _CompletionContext) -> None:
    ctx.state.blocked_on_user_decision = True
    ctx.set_user_decision_block_this_completion = True
    ctx.state.blocked_comment_published_at = ctx.utc_now_iso()
    ctx.state.blocked_comment_anchor_is_synthetic = True
    ctx.state.blocked_comment_summary = ctx.child_log_decision_summary
    ctx.state.blocked_head_oid = (
        ctx.post_snapshot.head_oid
        if ctx.post_snapshot is not None
        else ctx.outcome.final_local_head_oid or ctx.outcome.launch_head_oid or ctx.state.blocked_head_oid
    )
    ctx.state.failure_count = 0
    ctx.state.next_retry_epoch = 0.0
    ctx.state.last_exit = 23
    ctx.logger.warning(
        "PR #%d: child log contains a USER DECISION REQUIRED escalation "
        "but the post-run GitHub snapshot did not expose a newer "
        "decision comment. Surfacing a synthetic user-decision block "
        "from child log evidence: %s",
        ctx.pr_number,
        ctx.child_log_decision_summary,
    )


def _apply_ambiguous_decision(ctx: _CompletionContext) -> None:
    ctx.state.blocked_on_user_decision = False
    ctx.state.blocked_comment_published_at = ""
    ctx.state.blocked_comment_floor_published_at = ""
    ctx.state.blocked_comment_anchor_is_synthetic = False
    ctx.state.blocked_comment_summary = ""
    ctx.state.blocked_head_oid = ""
    ctx.state.failure_count += 1
    backoff = ctx.compute_backoff(ctx.state, ctx.interval)
    ctx.state.next_retry_epoch = ctx.time_now() + backoff
    _log_ambiguous_decision(ctx)


def _apply_exit_decision(ctx: _CompletionContext) -> None:
    ctx.state.blocked_on_user_decision = True
    ctx.set_user_decision_block_this_completion = True
    latest_escalation_newer_than_floor = bool(ctx.latest_escalation_published_at) and (
        not ctx.previous_blocked_comment_floor
        or ctx.latest_escalation_published_at > ctx.previous_blocked_comment_floor
    )
    if ctx.post_snapshot is not None:
        ctx.state.blocked_head_oid = ctx.post_snapshot.head_oid
    if latest_escalation_newer_than_floor:
        ctx.state.blocked_comment_published_at = ctx.latest_escalation_published_at
        ctx.state.blocked_comment_anchor_is_synthetic = False
        ctx.state.blocked_comment_summary = ctx.latest_escalation_body or ctx.child_log_decision_summary
    elif (
        ctx.post_snapshot is None
        or not ctx.state.blocked_comment_published_at
        or (
            ctx.state.blocked_comment_floor_published_at
            and ctx.state.blocked_comment_published_at <= ctx.state.blocked_comment_floor_published_at
        )
        or ctx.state.blocked_comment_anchor_is_synthetic
    ):
        # Anchor to "now" so a stale historical reply cannot unblock
        # before the fresh escalation comment indexes.
        _anchor_exit_decision(ctx)


def _log_ambiguous_decision(ctx: _CompletionContext) -> None:
    if ctx.disposition.missing_final_head_for_user_decision:
        ctx.logger.warning(
            "PR #%d child exited 23 after the PR head changed from %s to %s, "
            "but final_local_head_oid telemetry was unavailable. Refusing to "
            "classify the run as superseded or as a current-head user-decision "
            "block; treating it as a retryable daemon telemetry failure.",
            ctx.pr_number,
            ctx.outcome.launch_head_oid or "<unknown>",
            ctx.disposition.post_head_oid or "<unknown>",
        )
    else:
        ctx.logger.warning(
            "PR #%d child exited 23 after the PR head changed from %s "
            "toward %s, but the post-run snapshot was unavailable. "
            "Refusing to classify the run as superseded or as a "
            "current-head user-decision block; treating it as a "
            "retryable daemon telemetry failure.",
            ctx.pr_number,
            ctx.outcome.launch_head_oid or "<unknown>",
            ctx.outcome.superseded_by_head_oid or ctx.outcome.final_local_head_oid or "<unknown>",
        )


def _anchor_exit_decision(ctx: _CompletionContext) -> None:
    ctx.state.blocked_comment_published_at = ctx.utc_now_iso()
    ctx.state.blocked_comment_anchor_is_synthetic = True
    ctx.state.blocked_comment_summary = (
        ctx.child_log_decision_summary or ctx.latest_escalation_body or ctx.state.blocked_comment_summary
    )
    ctx.logger.warning(
        "PR #%d: child exited 23 (blocked-on-user-decision) "
        "but the post-run snapshot was unavailable or had no "
        "newer USER DECISION REQUIRED comment beyond the "
        "pre-run escalation floor %s. Anchoring the block at "
        "recovery time %s so only a fresh external response can "
        "unblock before the new comment indexes (hstack#346).",
        ctx.pr_number,
        ctx.state.blocked_comment_floor_published_at or "<empty>",
        ctx.state.blocked_comment_published_at,
    )
