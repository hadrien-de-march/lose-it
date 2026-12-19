"""Per-cycle child management for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._refresh_children``, ``_check_head_changes``, and
``_stop_all_children`` are thin wrappers that delegate here.

The patched-by-tests bindings (``reap_child``, ``check_idle``,
``check_runtime``, ``terminate_child``, ``fetch_snapshot``) are passed in
where they are still needed so the wrapper's lookup through daemon's
globals carries any test monkeypatches.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from codex_own_pr.child import ChildMap, ChildOutcome, ChildProcess
from codex_own_pr.snapshots import PRSnapshot

logger = logging.getLogger("codex_own_pr.daemon")


def _terminated_outcome(term: ChildOutcome, child: ChildProcess, reason: str) -> ChildOutcome:
    """The outcome of a child the daemon terminated: ``term``'s facts, tagged with ``reason``."""
    return ChildOutcome(
        pr_number=term.pr_number,
        exit_code=term.exit_code,
        runtime_seconds=term.runtime_seconds,
        terminated_reason=reason,
        log_path=child.log_path,
        launch_head_oid=term.launch_head_oid,
        superseded_by_head_oid=term.superseded_by_head_oid,
        final_local_head_oid=term.final_local_head_oid,
    )


def _timeout_reason(
    pr_number: int,
    child: ChildProcess,
    child_idle_timeout: int,
    child_max_runtime: int,
    check_idle: Callable[[ChildProcess, int], bool],
    check_runtime: Callable[[ChildProcess, int], bool],
) -> str | None:
    """``idle_timeout`` / ``max_runtime`` (logged) when the child must be terminated, else None.

    The idle check comes first, exactly as before: a child past both limits is an idle timeout.
    """
    if check_idle(child, child_idle_timeout):
        logger.info(
            "PR #%d child idle timeout after %ds",
            pr_number, child_idle_timeout,
        )
        return "idle_timeout"
    if check_runtime(child, child_max_runtime):
        logger.info(
            "PR #%d child max runtime exceeded after %ds",
            pr_number, child_max_runtime,
        )
        return "max_runtime"
    return None


def refresh_children(
    *,
    children: ChildMap,
    child_idle_timeout: int,
    child_max_runtime: int,
    reap_child: Callable[[ChildProcess], ChildOutcome | None],
    check_idle: Callable[[ChildProcess, int], bool],
    check_runtime: Callable[[ChildProcess, int], bool],
    terminate_child: Callable[[ChildProcess], ChildOutcome],
    on_child_completed: Callable[[int, ChildOutcome], None],
) -> None:
    """Check active children: reap completed, enforce idle/runtime timeouts."""
    completed: list[int] = []
    for pr_number, child in list(children.items()):
        outcome = reap_child(child)
        if outcome is not None:
            completed.append(pr_number)
            on_child_completed(pr_number, outcome)
            continue

        reason = _timeout_reason(
            pr_number, child, child_idle_timeout, child_max_runtime, check_idle, check_runtime
        )
        if reason is not None:
            outcome = _terminated_outcome(terminate_child(child), child, reason)
            completed.append(pr_number)
            on_child_completed(pr_number, outcome)

    for pr_number in completed:
        children.pop(pr_number, None)


def check_head_changes(
    *,
    children: ChildMap,
    fetch_snapshot: Callable[[int], PRSnapshot],
) -> None:
    """Mark children whose PR head SHA advanced on GitHub.

    hstack#182: when the watched PR branch gets a new head while a
    child is still running, the child is reacting to a stale snapshot.
    hstack#580 changes the policy from "terminate immediately" to
    "mark superseded and let the child reach its own safe checkpoint".
    The runner already uses lease-checked pushes and salvage paths, so
    letting it finish preserves local work while the daemon naturally
    relaunches on the newer head after completion. Snapshot-fetch
    failures are intentionally non-fatal here: a transient GitHub
    outage must not kill or mark an otherwise-healthy child.
    """
    for pr_number, child in list(children.items()):
        if not child.launch_head_oid:
            # Child launched before head tracking was added, or launched
            # against an unknown head — skip rather than risk
            # false-positive terminations.
            continue
        try:
            snapshot = fetch_snapshot(pr_number)
        except Exception as exc:
            logger.warning(
                "PR #%d head-change check: snapshot fetch failed (%s); "
                "leaving child running",
                pr_number, exc,
            )
            continue
        if not snapshot.head_oid or snapshot.head_oid == child.launch_head_oid:
            continue
        if child.superseded_by_head_oid == snapshot.head_oid:
            continue
        logger.info(
            "PR #%d head advanced from %s to %s while child was running; "
            "marking child superseded but leaving it running so it can "
            "publish, salvage, or release its worktree safely before a "
            "fresh run picks up the new head",
            pr_number, child.launch_head_oid, snapshot.head_oid,
        )
        child.superseded_by_head_oid = snapshot.head_oid


def stop_all_children(
    *,
    children: ChildMap,
    terminate_child: Callable[[ChildProcess], ChildOutcome],
) -> None:
    """Terminate all active children during shutdown."""
    for pr_number, child in list(children.items()):
        logger.info("Stopping child for PR #%d", pr_number)
        terminate_child(child)
    children.clear()
