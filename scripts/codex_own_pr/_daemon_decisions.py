"""Per-PR scheduling-decision helpers for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._classify_pr_status`` and ``PRDaemon._should_launch`` are
thin wrappers that delegate here.

The daemon-module-level snapshot helpers (``compute_fingerprint``,
``has_external_response_after``, ``has_active_child_runtime_for_pr``)
are injected by the wrapper at call time. The test suite monkeypatches
those names on ``daemon_module``; the wrapper's lookup resolves
through daemon's globals to the patched values, then passes them in,
so the patches flow through to the decision logic here.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Protocol

from codex_own_pr._daemon_classify import _MERGE_STATE_BLOCKED
from codex_own_pr.child import ChildRuntimeIntegrityError
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import DaemonConfig, PRState


class _ExternalResponseCheck(Protocol):
    """Shape of the injected ``has_external_response_after`` reply detector."""

    def __call__(self, snapshot: PRSnapshot, since: str, /, *, owner_login: str) -> bool: ...


def _synthetic_anchor_already_valid_for_reply_detection(
    *,
    config: DaemonConfig,
    snapshot: PRSnapshot,
    state: PRState,
    has_external_response: Callable[..., bool],
) -> bool:
    """Return True when a synthetic anchor is safe to trust as-is.

    Skips ``recover_block_anchor`` so a freshly-set synthetic anchor
    isn't moved past a real operator reply that already arrived after
    it but before the next escalation comment indexes (hstack#346
    follow-up). The pre-run floor may later advance past that preserved
    synthetic anchor; the external response is still valid because the
    synthetic anchor was the reply window for this same blocked head.
    Only applies on the same head-OID — a new commit always re-runs the
    recovery path.
    """
    if snapshot.head_oid != state.blocked_head_oid:
        return False
    if not state.blocked_comment_anchor_is_synthetic:
        return False
    if not state.blocked_comment_published_at or not config.owner_login:
        return False
    return has_external_response(
        snapshot,
        state.blocked_comment_published_at,
        owner_login=config.owner_login,
    )


def _retry_backoff_active(fingerprint: str, state: PRState) -> bool:
    """Return true when this exact failed attempt is still cooling down."""
    return (
        bool(fingerprint)
        and fingerprint == state.last_attempt_fingerprint
        and state.last_exit != 0
        and state.next_retry_epoch > 0
        and time.time() < state.next_retry_epoch
    )


def _external_reply_after_block(
    *,
    config: DaemonConfig,
    snapshot: PRSnapshot,
    state: PRState,
    has_external_response: _ExternalResponseCheck,
) -> bool:
    """Return True when a non-owner replied after the recorded escalation anchor."""
    return bool(
        state.blocked_comment_published_at
        and config.owner_login
        and has_external_response(
            snapshot,
            state.blocked_comment_published_at,
            owner_login=config.owner_login,
        )
    )


def _runtime_phase(
    *,
    config: DaemonConfig,
    pr_number: int,
    children_keys: set[int],
    has_active_child_runtime: Callable[[str, int], bool],
) -> tuple[str, str] | None:
    """Return the phase when a live or persisted child owns the PR, else None."""
    if pr_number in children_keys:
        return "running", "child_active"
    try:
        if has_active_child_runtime(config.state_dir, pr_number):
            return "running", "persisted_child_runtime_active"
    except ChildRuntimeIntegrityError as exc:
        return "blocked", f"runtime_integrity_error:{exc}"
    return None


def _snapshot_phase(snapshot: PRSnapshot) -> tuple[str, str] | None:
    """Return the blocked phase for a terminal or draft snapshot, else None."""
    if snapshot.is_terminal:
        return "blocked", f"terminal:{snapshot.state.lower()}"
    if snapshot.is_draft:
        return "blocked", "draft"
    return None


def _user_decision_phase(
    *,
    config: DaemonConfig,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    has_external_response: _ExternalResponseCheck,
    recover_block_anchor: Callable[[int, PRSnapshot, PRState], None],
) -> tuple[str, str] | None:
    """Return ``blocked/user_decision`` while the escalation is unanswered, else None."""
    if state.blocked_on_user_decision:
        # Mirror ``should_launch``: a valid synthetic anchor is
        # already safe for reply detection even before the real
        # escalation comment finishes indexing. Rewriting it first can
        # move the anchor past a real operator reply and re-wedge the
        # PR via the read-only status path.
        if not _synthetic_anchor_already_valid_for_reply_detection(
            config=config, snapshot=snapshot, state=state, has_external_response=has_external_response
        ):
            # Heal a state file with a missing anchor before
            # classifying status. Otherwise a wedged-anchor PR
            # shows as ``blocked`` forever even after the operator
            # answered the escalation in-thread (hstack#346).
            recover_block_anchor(pr_number, snapshot, state)
    if state.blocked_on_user_decision:
        if snapshot.head_oid == state.blocked_head_oid and not _external_reply_after_block(
            config=config, snapshot=snapshot, state=state, has_external_response=has_external_response
        ):
            return "blocked", "user_decision"
    return None


def _merge_state_suffix(snapshot: PRSnapshot) -> str:
    """Return the status-output suffix naming a DIRTY/CONFLICTING merge state."""
    if snapshot.merge_state_status.upper() in _MERGE_STATE_BLOCKED:
        # Surface DIRTY/CONFLICTING as context in the status output,
        # but NOT as a "blocked" phase — the daemon's core job is
        # exactly to own such PRs through the rebase/merge-conflict
        # workflow. Blocking launches here would starve every PR
        # with merge conflicts (hstack#187 review round 4 HIGH).
        return f" merge_state={snapshot.merge_state_status.lower()}"
    return ""


# ``should_launch`` skip reasons that map onto a fixed blocked status label.
_SKIP_REASON_PHASES: dict[str, tuple[str, str]] = {
    "blocked": ("blocked", "user_decision"),
    "unchanged": ("blocked", "unchanged_since_last_success"),
    "max_runs": ("blocked", "max_runs_exhausted"),
    "max_launch_failures": ("blocked", "max_launch_failures"),
}


def _launch_phase(
    *,
    config: DaemonConfig,
    state: PRState,
    children_count: int,
    will_launch: bool,
    reason: str,
    merge_state_suffix: str,
) -> tuple[str, str]:
    """Map the ``should_launch`` decision onto a status phase/reason pair."""
    first_attempt = state.run_count == 0 and state.last_exit == -1
    if will_launch:
        if first_attempt:
            if children_count >= config.max_concurrent_children:
                return "queued", "awaiting_first_attempt_capacity" + merge_state_suffix
            return "queued", "awaiting_first_attempt" + merge_state_suffix
        return "queued", "ready" + merge_state_suffix

    if reason == "backoff":
        retry_in = max(0.0, state.next_retry_epoch - time.time())
        return "backoff", f"retry_in={int(retry_in)}s" + merge_state_suffix
    if reason == "at_capacity":
        if first_attempt:
            return "queued", "awaiting_first_attempt_capacity" + merge_state_suffix
        return "queued", "at_capacity" + merge_state_suffix
    if reason in _SKIP_REASON_PHASES:
        phase, label = _SKIP_REASON_PHASES[reason]
        return phase, label + merge_state_suffix
    return "blocked", (reason or "not_launchable") + merge_state_suffix


def classify_pr_status(
    *, config: DaemonConfig, pr_number: int, snapshot: PRSnapshot | None, state: PRState,
    children_keys: set[int], children_count: int,
    has_active_child_runtime: Callable[[str, int], bool],
    has_external_response: Callable[..., bool],
    recover_block_anchor: Callable[[int, PRSnapshot, PRState], None],
    should_launch: Callable[[int, PRSnapshot, PRState], tuple[bool, str]],
) -> tuple[str, str]:
    """Return a user-facing scheduler phase/reason pair for one PR."""
    running = _runtime_phase(
        config=config, pr_number=pr_number, children_keys=children_keys,
        has_active_child_runtime=has_active_child_runtime,
    )
    if running is not None:
        return running

    if snapshot is None:
        return "blocked", "snapshot_unavailable"
    early = _snapshot_phase(snapshot) or _user_decision_phase(
        config=config, pr_number=pr_number, snapshot=snapshot, state=state,
        has_external_response=has_external_response, recover_block_anchor=recover_block_anchor,
    )
    if early is not None:
        return early

    will_launch, reason = should_launch(pr_number, snapshot, state)
    return _launch_phase(
        config=config, state=state, children_count=children_count, will_launch=will_launch,
        reason=reason, merge_state_suffix=_merge_state_suffix(snapshot),
    )


def _budget_exhausted_reason(
    *,
    config: DaemonConfig,
    launch_failure_cap: int,
    preflight_refusal_cap: int,
    snapshot: PRSnapshot,
    state: PRState,
) -> str | None:
    """Return the skip reason for a terminal/draft PR or an exhausted budget, else None."""
    if snapshot.is_terminal:
        return "terminal"
    if snapshot.is_draft:
        return "draft"
    if state.run_count >= config.max_runs_per_pr:
        return "max_runs"
    # Launch failures exhausted (child never ran N times in a row).
    # Separate budget from ``run_count`` so a broken environment doesn't
    # burn through the runtime retry cap without ever starting the
    # workflow.
    #
    # POLICY (hstack PR #781 lessons): once the cap is hit, gate retry
    # attempts on ``next_retry_epoch`` exactly like ``daemon_block_reason``
    # below. ``record_launch_failure`` already sets a fresh backoff on
    # every bump; reading that backoff here gives the daemon a path to
    # recover from transient catastrophic failures (e.g. a stale lease
    # lock dir from a crashed prior process) instead of permanently
    # parking the PR. The hard cap is still preserved via
    # ``max_runs_per_pr`` (default 40) because ``record_launch_failure``
    # also bumps ``run_count``; truly broken environments retire there.
    if state.launch_failure_count >= launch_failure_cap:
        if time.time() < state.next_retry_epoch:
            return "max_launch_failures"
    # Preflight refusals exhausted (Docker VM never recovered).
    # Separate budget from ``launch_failure_count`` so transient
    # pressure (~2 polls) doesn't retire a healthy PR while a
    # permanently broken host still eventually does. hstack#338 —
    # surfaced by QTP #1693 round-3 + round-7 flip-flop on the
    # launch_failure_count lever.
    if state.preflight_refusal_count >= preflight_refusal_cap:
        return "max_preflight_refusals"
    return None


def _blocked_pr_decision(
    *,
    config: DaemonConfig,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    fingerprint: str,
    has_external_response: _ExternalResponseCheck,
    recover_block_anchor: Callable[[int, PRSnapshot, PRState], None],
) -> tuple[bool, str]:
    """Decide a PR parked on a user decision: a new head or an external reply unblocks it."""
    # hstack#346: heal a state file with a missing anchor BEFORE
    # running the unblock checks. But if the current synthetic
    # anchor already has a valid external reply after it, keep it
    # stable long enough for the unblock check below to see that
    # reply instead of moving the anchor forward and re-wedging
    # the PR.
    if not _synthetic_anchor_already_valid_for_reply_detection(
        config=config, snapshot=snapshot, state=state, has_external_response=has_external_response
    ):
        recover_block_anchor(pr_number, snapshot, state)
    if snapshot.head_oid != state.blocked_head_oid or _external_reply_after_block(
        config=config, snapshot=snapshot, state=state, has_external_response=has_external_response
    ):
        if _retry_backoff_active(fingerprint, state):
            return False, "backoff"
        return True, ""
    return False, "blocked"


def _unblocked_pr_decision(
    *,
    config: DaemonConfig,
    state: PRState,
    fingerprint: str,
    children_count: int,
) -> tuple[bool, str]:
    """Decide an unblocked PR: probe backoff, unchanged, retry backoff, then capacity."""
    # Persisted daemon-local probe failure: fail-CLOSED on the
    # cross-agent ``gh pr view`` probe (or any future safety probe
    # that calls ``record_daemon_probe_failure``) sets
    # ``daemon_block_reason`` plus a retry backoff. Skip the launch
    # AND skip re-running the probe until the backoff elapses so
    # transient ``gh`` failures don't burn budget on every poll.
    # hstack#372 (QTP#1738) POLICY REVERSAL: canonical used to
    # fail-OPEN here.
    if state.daemon_block_reason and time.time() < state.next_retry_epoch:
        return False, state.daemon_block_reason

    # Unchanged since last success
    if fingerprint and fingerprint == state.last_success_fingerprint:
        return False, "unchanged"

    # Backoff: same fingerprint as last failed attempt, within retry window
    if _retry_backoff_active(fingerprint, state):
        return False, "backoff"

    # Capacity check
    if children_count >= config.max_concurrent_children:
        return False, "at_capacity"

    return True, ""


def should_launch_decision(
    *, config: DaemonConfig, launch_failure_cap: int, preflight_refusal_cap: int,
    pr_number: int, snapshot: PRSnapshot, state: PRState, children_count: int,
    compute_fingerprint: Callable[[PRSnapshot], str],
    has_external_response: Callable[..., bool],
    recover_block_anchor: Callable[[int, PRSnapshot, PRState], None],
) -> tuple[bool, str]:
    """Decision logic. Returns (should_launch, skip_reason)."""
    exhausted = _budget_exhausted_reason(
        config=config, launch_failure_cap=launch_failure_cap,
        preflight_refusal_cap=preflight_refusal_cap, snapshot=snapshot, state=state,
    )
    if exhausted is not None:
        return False, exhausted

    fingerprint = compute_fingerprint(snapshot)

    if state.blocked_on_user_decision:
        return _blocked_pr_decision(
            config=config, pr_number=pr_number, snapshot=snapshot, state=state, fingerprint=fingerprint,
            has_external_response=has_external_response, recover_block_anchor=recover_block_anchor,
        )
    return _unblocked_pr_decision(
        config=config, state=state, fingerprint=fingerprint, children_count=children_count
    )
