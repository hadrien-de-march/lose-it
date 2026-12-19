"""Per-PR launch attempt + child-spawn helpers.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._try_launch_pr`` and ``_launch_for_pr`` are thin wrappers
that delegate here. The patched-by-tests ``daemon_module``-level
bindings (``has_active_child_runtime_for_pr``, ``fetch_snapshot``,
``compute_fingerprint``, ``latest_escalation_comment``,
``launch_child``) are passed in as callables so the wrapper's
lookup through daemon's globals carries any test monkeypatches.
"""

from __future__ import annotations

import logging
import subprocess  # noqa: F401 -- tests patch subprocess.run through this module's attribute
import time
from collections.abc import Callable

# Seams: tests monkeypatch these names on this module, and the moved callers look them up here (#1489).
from codex_own_pr._daemon_orchestrate_defer import detect_orchestration_mode as detect_orchestration_mode
from codex_own_pr._daemon_orchestrate_defer import orchestrate_defer as orchestrate_defer
from codex_own_pr._gh_cli import gh_executable as gh_executable
from codex_own_pr._launch_child import launch_for_pr as launch_for_pr
from codex_own_pr._launch_merge_labels import _DO_NOT_MERGE_HELD_RC as _DO_NOT_MERGE_HELD_RC
from codex_own_pr._launch_merge_labels import _DO_NOT_MERGE_HELD_SIGNAL as _DO_NOT_MERGE_HELD_SIGNAL
from codex_own_pr._launch_merge_labels import _apply_ultramerge_label as _apply_ultramerge_label
from codex_own_pr._launch_merge_labels import _finish_deferred_merge_held as _finish_deferred_merge_held
from codex_own_pr._launch_merge_labels import _pr_has_ultramerge_label as _pr_has_ultramerge_label
from codex_own_pr._launch_merge_labels import _run_finish_deferred_merge as _run_finish_deferred_merge
from codex_own_pr._launch_orchestrate import _dispatch_orchestrated_defer as _dispatch_orchestrated_defer
from codex_own_pr._launch_orchestrate import _launch_or_record_failure as _launch_or_record_failure
from codex_own_pr._launch_orchestrate import _orchestration_mode as _orchestration_mode
from codex_own_pr._launch_orchestrate import _recover_existing_defer as _recover_existing_defer
from codex_own_pr._launch_verdicts import _DEFER_COMMENT_PREFIX_BY_MODE as _DEFER_COMMENT_PREFIX_BY_MODE
from codex_own_pr._launch_verdicts import _advance_floor_to_pre_run_escalation as _advance_floor_to_pre_run_escalation
from codex_own_pr._launch_verdicts import _classify_current_sha_verdict_mode as _classify_current_sha_verdict_mode
from codex_own_pr._launch_verdicts import _infra_gate_state_signature as _infra_gate_state_signature
from codex_own_pr._launch_verdicts import (
    _preserve_synthetic_anchor_for_launch_head as _preserve_synthetic_anchor_for_launch_head,
)
from codex_own_pr._launch_verdicts import (
    _recovery_defer_comment_matches_current_verdict as _recovery_defer_comment_matches_current_verdict,
)
from codex_own_pr._launch_verdicts import _verdict_section_count as _verdict_section_count
from codex_own_pr.child import ChildMap, ChildRuntimeIntegrityError
from codex_own_pr.pr_writer_lease import acquire_lease as acquire_lease
from codex_own_pr.pr_writer_lease import release_lease as release_lease
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import (
    DaemonConfig,
    PRState,
    read_pr_state,
    write_pr_state,
)

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.

logger = logging.getLogger("codex_own_pr.daemon")


def _run_infra_gate_and_persist_mutations(
    *,
    config: DaemonConfig,
    pr_number: int,
    snapshot: PRSnapshot,
    state: PRState,
    try_infra_rerun: Callable[[PRSnapshot, PRState], bool],
) -> bool:
    before = _infra_gate_state_signature(state)
    handled = try_infra_rerun(snapshot, state)
    if handled or _infra_gate_state_signature(state) != before:
        write_pr_state(config.state_dir, pr_number, state)
    return handled


def try_launch_pr(
    *, config: DaemonConfig, pr_number: int, children: ChildMap,
    check_cross_agent_pr_boundary: Callable[[int], bool], direct_finish_owner_check: Callable[[PRSnapshot], bool],
    has_active_child_runtime: Callable[[str, int], bool], fetch_snapshot: Callable[[int], PRSnapshot],
    retire_terminal_pr: Callable[[int, str], None],
    should_launch: Callable[[int, PRSnapshot, PRState], tuple[bool, str]],
    latest_escalation_comment: Callable[[PRSnapshot], tuple[str, str] | None],
    compute_fingerprint: Callable[[PRSnapshot], str], launch_for_pr: Callable[[int, str, str, str], None],
    record_launch_failure: Callable[[int, str, str, str], None], compute_backoff: Callable[[PRState, int], float],
    try_infra_rerun: Callable[[PRSnapshot, PRState], bool] | None = None,
    maybe_intercept_step_back: Callable[[int, PRSnapshot, PRState], str | None] | None = None,
) -> None:
    """Attempt to launch a child for a PR if conditions are met.

    ``try_infra_rerun`` (Phase 3d) is the pre-launch CI-failure-
    classification gate. When provided AND CI is failing with infra
    cause, the callable invokes ``gh run rerun --failed`` (or escalates
    at cap) and returns True so this function short-circuits the launch
    for this poll. None disables the gate — useful for tests that
    don't care about CI classification."""
    if pr_number in children:  # Already running
        return
    if _in_daemon_backoff(config, pr_number):
        return
    snapshot = _fetch_snapshot_or_back_off(config, pr_number, fetch_snapshot, compute_backoff)
    if snapshot is None:
        return
    if snapshot.is_terminal:
        retire_terminal_pr(pr_number, snapshot.state)
        return

    # Cross-agent boundary check (hstack#320) MUST run BEFORE the
    # persisted-runtime probe (hstack#339). If a foreign agent's PR
    # has a still-active persisted child (e.g. from a previous daemon
    # instance that crashed mid-run), the persisted-runtime probe used
    # to short-circuit and ``return`` here, leaving the foreign child
    # running under THIS daemon's watch — exactly the AGENTS.md
    # cross-agent boundary the original check was meant to enforce.
    # Fetching the snapshot first (above) is safe and lets terminal
    # PRs retire without depending on the later gh-based ownership
    # probe, but the boundary check still runs before any persisted
    # runtime reuse. hstack#372 (QTP#1738) flipped snapshot-fetch
    # vs cross-agent ordering; the boundary check is now fail-CLOSED
    # via ``record_daemon_probe_failure``.
    if _launch_blocked(config, pr_number, snapshot, check_cross_agent_pr_boundary, has_active_child_runtime,
                       should_launch, try_infra_rerun, maybe_intercept_step_back, fetch_snapshot,
                       direct_finish_owner_check):
        return
    _launch_or_record_failure(pr_number, snapshot, latest_escalation_comment, compute_fingerprint, launch_for_pr,
                              record_launch_failure)


def _launch_blocked(
    config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, check_cross_agent_pr_boundary: Callable[[int], bool],
    has_active_child_runtime: Callable[[str, int], bool],
    should_launch: Callable[[int, PRSnapshot, PRState], tuple[bool, str]],
    try_infra_rerun: Callable[[PRSnapshot, PRState], bool] | None,
    maybe_intercept_step_back: Callable[[int, PRSnapshot, PRState], str | None] | None,
    fetch_snapshot: Callable[[int], PRSnapshot], direct_finish_owner_check: Callable[[PRSnapshot], bool],
) -> bool:
    """Boundary, persisted runtime, pre-launch gates, then no-LLM orchestration, in order; True = do not launch."""
    if not check_cross_agent_pr_boundary(pr_number) or _persisted_child_still_active(
        config, pr_number, has_active_child_runtime
    ):
        return True
    state = read_pr_state(config.state_dir, pr_number)
    return _gated_before_launch(
        config, pr_number, snapshot, state, should_launch, try_infra_rerun, maybe_intercept_step_back
    ) or _handled_without_parent_llm(config, pr_number, snapshot, fetch_snapshot, direct_finish_owner_check)


def _in_daemon_backoff(config: DaemonConfig, pr_number: int) -> bool:
    # Skip BOTH the gh probes and the snapshot fetch while a
    # daemon-local probe is in backoff — re-running ``gh pr view``
    # against the same broken auth/rate-limit window every poll
    # wastes budget without changing the answer. ``should_launch``
    # would also surface this reason later, but short-circuiting
    # here also avoids the cross-agent ``gh`` call that would just
    # re-trip the same failure. hstack#372 (QTP#1738).
    state = read_pr_state(config.state_dir, pr_number)
    if state.daemon_block_reason and time.time() < state.next_retry_epoch:
        logger.info("Skipping PR #%d: %s", pr_number, state.daemon_block_reason)
        return True
    return False


def _fetch_snapshot_or_back_off(
    config: DaemonConfig, pr_number: int, fetch_snapshot: Callable[[int], PRSnapshot],
    compute_backoff: Callable[[PRState, int], float],
) -> PRSnapshot | None:
    """The PR snapshot; ``None`` after persisting a snapshot-unavailable backoff when the fetch fails."""
    try:
        return fetch_snapshot(pr_number)
    except Exception as exc:
        # hstack#134: record a backoff on snapshot-fetch failure so the
        # daemon doesn't re-try every loop against an inaccessible
        # GitHub. Leaving PRState untouched made the daemon effectively
        # spin — next_retry_epoch didn't advance, every poll re-issued
        # the same failing gh call. Bump failure_count + set
        # next_retry_epoch with a snapshot-specific daemon block reason
        # so the pre-fetch retry gate honors the scheduled backoff
        # without keeping a stale cross-agent probe reason. Leave
        # last_success_fingerprint untouched so a later successful fetch
        # still compares against the real last success.
        logger.warning(
            "Failed to fetch snapshot for PR #%d: %s — applying backoff",
            pr_number, exc,
        )
        state = read_pr_state(config.state_dir, pr_number)
        state.daemon_block_reason = (
            "snapshot_unavailable: fetch_snapshot failed for PR "
            f"#{pr_number} ({type(exc).__name__}: "
            f"{str(exc).strip()[:200] or 'no details'})"
        )
        state.failure_count += 1
        state.next_retry_epoch = time.time() + compute_backoff(state, config.interval)
        write_pr_state(config.state_dir, pr_number, state)
        return None


def _persisted_child_still_active(
    config: DaemonConfig, pr_number: int, has_active_child_runtime: Callable[[str, int], bool]
) -> bool:
    try:
        if has_active_child_runtime(config.state_dir, pr_number):
            logger.info(
                "Skipping PR #%d: persisted child runtime is still active",
                pr_number,
            )
            return True
    except ChildRuntimeIntegrityError as exc:
        logger.error("Skipping PR #%d: %s", pr_number, exc)
        return True
    return False


def _gated_before_launch(
    config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, state: PRState,
    should_launch: Callable[[int, PRSnapshot, PRState], tuple[bool, str]],
    try_infra_rerun: Callable[[PRSnapshot, PRState], bool] | None,
    maybe_intercept_step_back: Callable[[int, PRSnapshot, PRState], str | None] | None,
) -> bool:
    """The infra-cap pre-gate, ``should_launch``, the infra rerun gate and step-back, in order; True = skip."""
    skip_infra_gate_this_poll = False
    if try_infra_rerun is not None and state.ci_infra_cap_comment_posted and state.blocked_on_user_decision:
        if _run_infra_gate_and_persist_mutations(
            config=config, pr_number=pr_number, snapshot=snapshot, state=state, try_infra_rerun=try_infra_rerun,
        ):
            return True
        skip_infra_gate_this_poll = True
    should, reason = should_launch(pr_number, snapshot, state)
    if not should:
        if reason:
            logger.info("Skipping PR #%d: %s", pr_number, reason)
        return True
    # Phase 3d. Pre-launch INFRA-class CI-failure rerun gate. If the
    # PR has a failing pre-review check and the failure is classified
    # as infra-cause (ENOSPC, runner offline, pre-test setup-step
    # failure, queue eviction), the callable invokes ``gh run rerun
    # --failed`` and returns True so we skip this poll's launch (no
    # LLM session burned). CODE-class / UNCERTAIN failures return
    # False — the existing launch path then spawns ``/own-pr`` which
    # diagnoses the real code-level break.
    #
    # Runs BEFORE step-back interception: a pre-review infra failure
    # means the current poll has no trustworthy verdict to flip-flop
    # on (review never ran on a clean CI), so rerunning the broken
    # runner first yields a clean signal before we evaluate verdict
    # history. Mirrors the spec's "INFRA takes precedence" ordering.
    #
    # Pure side-effect: state.ci_infra_retry_count may increment on
    # True or reset on False (passing CI, non-infra blip, operator
    # reply after the cap escalation). Persist either handled=True or
    # state mutation before launch_for_pr re-reads state from disk.
    if try_infra_rerun is not None and not skip_infra_gate_this_poll:
        if _run_infra_gate_and_persist_mutations(
            config=config, pr_number=pr_number, snapshot=snapshot, state=state, try_infra_rerun=try_infra_rerun,
        ):
            return True
    # Step-Back interception (Phase 5) — flip-flop detection. Fires
    # BEFORE the daemon-orchestrated defer dispatch because step-back
    # is the strongest signal: a verdict whose fingerprint has
    # appeared in three of the last five rounds means another patch
    # round won't converge, regardless of whether the PR is ultramerge
    # / medium-only / mixed. On signal we post a USER DECISION
    # REQUIRED comment, mark the PR blocked, persist the state, and
    # skip the launch. Best-effort: any failure path inside the helper
    # returns None and we fall through to the existing dispatch.
    return maybe_intercept_step_back is not None and _step_back_intercepted(
        config, pr_number, snapshot, state, maybe_intercept_step_back
    )


def _step_back_intercepted(
    config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, state: PRState,
    maybe_intercept_step_back: Callable[[int, PRSnapshot, PRState], str | None],
) -> bool:
    try:
        step_back_reason = maybe_intercept_step_back(
            pr_number, snapshot, state
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "PR #%d: step-back interception raised %s: %s — falling "
            "through to dispatch / launch",
            pr_number,
            type(exc).__name__,
            exc,
        )
        step_back_reason = None
    if step_back_reason is None:
        return False
    write_pr_state(config.state_dir, pr_number, state)
    return True


def _handled_without_parent_llm(
    config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, fetch_snapshot: Callable[[int], PRSnapshot],
    direct_finish_owner_check: Callable[[PRSnapshot], bool],
) -> bool:
    """Daemon-orchestrated defer (or its recovery); True when no parent LLM session may be launched."""
    # Daemon-orchestrated defer dispatch — mirror of the bash claude-
    # daemon's dispatch in templates/scripts/claude-own-pr-daemon.sh.
    # When the latest agent-review verdict for the current head SHA
    # qualifies for daemon-orchestrated deferral (HIGH+ultramerge OR
    # MEDIUM-only), the daemon itself opens the follow-up, posts the
    # defer comment, and merges the parent via
    # pr-finish-deferred-merge.sh — no LLM child spawned on the
    # parent. Closes the recurring failure mode where the LLM ignored
    # the ultramerge instruction in own-pr.md and pushed fix commits
    # to the parent branch instead of opening the follow-up.
    # Origin: QTP #2315 (ultramerge label, HIGH=2 verdict, 4 LLM
    # commits iterating on parent before user kill).
    has_ultramerge = _pr_has_ultramerge_label(
        pr_number=pr_number, repo_root=config.repo_root
    )
    mode = _orchestration_mode(config, pr_number, snapshot, has_ultramerge)
    # Round-4 HIGH 1: when detect_orchestration_mode returns None
    # specifically because an existing current-SHA defer comment
    # signaled "already-deferred", the caller MUST drive the
    # recovery script to complete the merge — falling through to
    # the LLM session would spawn parent-LLM iteration on top of
    # a posted defer comment, recreating the very failure mode
    # this PR is built to eliminate.
    #
    # Distinguish "already-deferred → recover" from "no findings to
    # defer → just run LLM": both return None from
    # detect_orchestration_mode. The recovery branch fires ONLY when
    # the current-SHA defer comment's TYPE matches the mode the
    # current-SHA verdict implies — see
    # ``_recovery_defer_comment_matches_current_verdict`` (#790
    # round-14 redesign, user-approved option A). A stale-but-present
    # defer comment of the wrong shape, or a non-deferrable verdict
    # (DESIGN_CONFLICT / HIGH-no-ultramerge), no longer authorizes
    # recovery.
    if mode is None and _recovery_defer_comment_matches_current_verdict(
        snapshot_comments=snapshot.comments,
        head_oid=snapshot.head_oid,
        has_ultramerge_label=has_ultramerge,
    ):
        if not direct_finish_owner_check(snapshot):
            # The general watch boundary already proved that this foreign PR
            # carries an explicit override. The override authorizes an LLM
            # session, but never the daemon's no-LLM recovery merge. Preserve
            # that session authorization by falling through to
            # ``launch_for_pr`` below instead of stranding the PR forever.
            logger.info("PR #%d: current-SHA defer recovery is outside this scoped daemon's owner boundary; "
                        "skipping the no-LLM merge and falling through to the explicitly authorized LLM session.",
                        pr_number)
        else:
            return _recover_existing_defer(config, pr_number)
    if mode is not None and not direct_finish_owner_check(snapshot):
        # The general boundary above already established that this foreign PR
        # carries an explicit watch override. That override authorizes an LLM
        # session, but never the daemon's no-LLM defer/comment/merge path.
        # Skip direct orchestration while preserving the documented session
        # authorization by falling through to ``launch_for_pr`` below.
        logger.info("PR #%d: direct orchestration mode=%s is outside this scoped daemon's owner boundary; "
                    "skipping no-LLM mutation and falling through to the explicitly authorized LLM session.",
                    pr_number, mode)
        mode = None
    if mode is None:
        return False
    return _dispatch_orchestrated_defer(config, pr_number, snapshot, mode, has_ultramerge, fetch_snapshot)


