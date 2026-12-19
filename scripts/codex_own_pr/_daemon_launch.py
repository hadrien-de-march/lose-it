"""Launch-path bookkeeping helpers for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
Pure state-mutation + validation only — the actual ``launch_child``
call stays in ``daemon.py`` so the test-suite monkeypatch on
``daemon_module.launch_child`` flows through.

``PRDaemon._record_launch_failure``, ``_record_preflight_refusal``,
and ``_validate_repo_root_health`` are thin wrappers that delegate
here.
"""

from __future__ import annotations

import os
import time

from codex_own_pr._daemon_completion import compute_backoff
from codex_own_pr.state import PRState, read_pr_state, repo_env_var_name, write_pr_state


def _preserve_synthetic_anchor_for_launch_head(
    state: PRState, launch_head_oid: str
) -> bool:
    """Return true only when the synthetic anchor belongs to this launch head."""
    return (
        bool(launch_head_oid)
        and state.blocked_head_oid == launch_head_oid
        and state.blocked_on_user_decision
        and state.blocked_comment_anchor_is_synthetic
        and bool(state.blocked_comment_published_at)
    )


def _advance_floor_to_pre_run_escalation(
    state: PRState, pre_run_escalation_comment_published_at: str
) -> None:
    """Record visible pre-run escalations as the completion floor."""
    if pre_run_escalation_comment_published_at and (
        not state.blocked_comment_floor_published_at
        or pre_run_escalation_comment_published_at
        > state.blocked_comment_floor_published_at
    ):
        state.blocked_comment_floor_published_at = (
            pre_run_escalation_comment_published_at
        )


def _require_git_checkout(repo_root: str) -> None:
    """Fail loud when ``repo_root`` is empty, missing, or not a git checkout."""
    if not repo_root:
        raise RuntimeError(
            "own-pr daemon config has an empty repo_root; restart the daemon "
            "from a valid linked worktree."
        )
    if not os.path.isdir(repo_root):
        raise RuntimeError(
            "own-pr daemon repo_root no longer exists: "
            f"{repo_root!r}. Refusing to keep polling GitHub from an "
            "invalid local checkout; stop and restart the daemon from a "
            "valid linked worktree."
        )
    git_path = os.path.join(repo_root, ".git")
    if not (os.path.isfile(git_path) or os.path.isdir(git_path)):
        raise RuntimeError(
            "own-pr daemon repo_root is no longer a git checkout: "
            f"{repo_root!r} (missing .git). Restart from a valid linked "
            "worktree."
        )


def _require_own_pr_runner(repo_root: str) -> None:
    """Fail loud when neither the checkout nor the shared repo carries codex-own-pr.sh."""
    runner_path = os.path.join(repo_root, "scripts", "codex-own-pr.sh")
    shared_repo = os.environ.get(repo_env_var_name(repo_root, "REPO"), "")
    shared_runner_path = (
        os.path.join(shared_repo, "scripts", "codex-own-pr.sh")
        if shared_repo else ""
    )
    if not os.path.isfile(runner_path) and not (
        shared_runner_path and os.path.isfile(shared_runner_path)
    ):
        raise RuntimeError(
            "own-pr daemon cannot resolve codex-own-pr.sh for future "
            f"child launches: tried {runner_path!r}"
            + (f" and {shared_runner_path!r}" if shared_runner_path else "")
            + ". Restart from a checkout that carries the own-pr scripts."
        )


def validate_repo_root_health(repo_root: str) -> None:
    """Fail loud if the daemon's configured checkout disappeared."""
    _require_git_checkout(repo_root)
    _require_own_pr_runner(repo_root)


def record_launch_failure(
    state_dir: str,
    interval: int,
    pr_number: int,
    launch_fingerprint: str,
    launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    """Persist a failed launch attempt without crashing the daemon loop.

    ``launch_failure_count`` bumps only when the child never started —
    unlike ``failure_count`` which also counts non-zero completions.
    The separation lets ``_should_launch`` apply a tighter cap on
    never-started attempts without forcing the runtime-failure budget
    to absorb broken-environment retries.
    """
    state = read_pr_state(state_dir, pr_number)
    state.run_count += 1
    state.last_exit = 1
    preserve_synthetic_anchor = _preserve_synthetic_anchor_for_launch_head(
        state, launch_head_oid
    )
    state.last_attempt_fingerprint = launch_fingerprint
    state.blocked_head_oid = launch_head_oid
    # Preserve only same-head synthetic anchors; a head change needs a
    # fresh reply window so stale replies cannot unblock the new block.
    if not preserve_synthetic_anchor:
        state.blocked_comment_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_floor_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_anchor_is_synthetic = False
    else:
        _advance_floor_to_pre_run_escalation(
            state, pre_run_escalation_comment_published_at
        )
    state.daemon_block_reason = ""
    state.failure_count += 1
    state.launch_failure_count += 1
    state.next_retry_epoch = time.time() + compute_backoff(state, interval)
    write_pr_state(state_dir, pr_number, state)


def record_preflight_refusal(
    state_dir: str,
    interval: int,
    pr_number: int,
    launch_fingerprint: str,
    launch_head_oid: str,
    pre_run_escalation_comment_published_at: str,
) -> None:
    """Persist a Docker VM preflight refusal (hstack#338).

    Distinct from ``record_launch_failure`` because preflight
    refusals are TRANSIENT-by-default (the host is busy / dockerd
    is hiccuping) and the workflow hasn't even attempted to run
    yet. Bumping ``launch_failure_count`` would retire healthy
    PRs after just 2 polls (``_LAUNCH_FAILURE_CAP=2``) — exactly
    the regression QTP #1693 round-7 flagged.

    Increments:
      - ``failure_count`` — feeds ``compute_backoff`` so retries
        space out exponentially while pressure clears.
      - ``preflight_refusal_count`` — the dedicated budget gated
        by ``_PREFLIGHT_REFUSAL_CAP`` in ``_should_launch``. A
        permanently broken host eventually surfaces
        ``max_preflight_refusals`` and the PR is retired with a
        distinct reason from launch failures.

    Does NOT increment ``run_count`` (no run happened) or
    ``launch_failure_count`` (the child never even reached
    ``launch_child``; this is upstream of that).
    """
    state = read_pr_state(state_dir, pr_number)
    state.last_exit = 1
    preserve_synthetic_anchor = _preserve_synthetic_anchor_for_launch_head(
        state, launch_head_oid
    )
    state.last_attempt_fingerprint = launch_fingerprint
    state.blocked_head_oid = launch_head_oid
    # Preserve only same-head synthetic anchors; a head change needs a
    # fresh reply window so stale replies cannot unblock the new block.
    if not preserve_synthetic_anchor:
        state.blocked_comment_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_floor_published_at = pre_run_escalation_comment_published_at
        state.blocked_comment_anchor_is_synthetic = False
    else:
        _advance_floor_to_pre_run_escalation(
            state, pre_run_escalation_comment_published_at
        )
    state.daemon_block_reason = ""
    state.failure_count += 1
    state.preflight_refusal_count += 1
    state.next_retry_epoch = time.time() + compute_backoff(state, interval)
    write_pr_state(state_dir, pr_number, state)


def record_daemon_probe_failure(
    state_dir: str,
    interval: int,
    pr_number: int,
    reason: str,
) -> None:
    """Persist a daemon-local probe failure with retry backoff.

    Used when the daemon refuses to launch because a safety probe
    failed closed before any child process started, for example the
    cross-agent boundary's ``gh pr view`` lookup. Sets
    ``daemon_block_reason`` so ``should_launch_decision`` can
    short-circuit subsequent polls without re-running the probe until
    ``next_retry_epoch`` elapses, and so cli status surfaces the
    transient daemon-local block instead of an unexplained idle PR.

    POLICY REVERSAL (hstack#372 / QTP#1738): canonical previously
    fail-OPEN'd on probe failure (``check_cross_agent_pr_boundary``
    returned ``True`` and the launch proceeded). That leaked foreign-
    PR work to the wrong agent in production. The new fail-CLOSED
    contract refuses the launch + persists this reason so the caller
    backs off rather than launching blind.
    """
    state = read_pr_state(state_dir, pr_number)
    state.last_exit = 1
    state.daemon_block_reason = reason
    state.failure_count += 1
    state.next_retry_epoch = time.time() + compute_backoff(state, interval)
    write_pr_state(state_dir, pr_number, state)
