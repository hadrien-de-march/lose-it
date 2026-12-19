"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _child_instance_index,
    _child_label,
    _coerce_pid,
    _expected_child_state_dir,
    _shutdown_grace_seconds_for_children,
)
from codex_own_pr._sup_overflow_route import (
    _clear_pruned_overflow_child_watch_state,
    _overflow_child_should_restore_pr_to_baseline,
    _restore_overflow_dispatch_rollbacks,
    _restore_overflow_pr_to_baseline_child,
    _stop_overflow_child_after_failure,
)
from codex_own_pr._sup_overflow_spawn import (
    _OverflowSpawn,
    _sigkill_children,
    _sigterm_children,
    _stop_pending_startup_children,
)
from codex_own_pr._sup_owners import (
    _capture_overflow_state_entry,
    _child_log_path,
    _reserve_overflow_state_entry,
)
from codex_own_pr._sup_start import (
    _restore_baseline_child_assignment,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _signal_children_for_shutdown(
    children_meta: list[dict[str, Any]],
    *,
    repo_root: str | None = None,
    grace_seconds: float | None = None,
) -> list[str]:
    """SIGTERM every child, wait ``grace_seconds``, SIGKILL stragglers.

    Extracted from the signal handler so it can be unit-tested
    without going through signal delivery (``signal.signal`` only
    works on the main thread, which makes thread-driven tests
    impractical). Cmdline-guarded — refuses to signal PIDs whose
    ``ps`` cmdline doesn't carry the daemon-loop tokens (defends
    against recycled PIDs).
    """
    if grace_seconds is None:
        grace_seconds = _shutdown_grace_seconds_for_children(children_meta)
    print(
        f"supervisor: signalling {len(children_meta)} child daemon(s) "
        f"with SIGTERM (grace={grace_seconds}s).",
        file=sys.stderr,
    )
    failures: list[str] = []
    tracked_children = _sigterm_children(children_meta, repo_root, failures)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        alive = [pid for pid, _expected_state_dir in tracked_children if _seam()._is_pid_running(pid)]
        if not alive:
            break
        time.sleep(0.2)
    _sigkill_children(tracked_children, failures)
    if repo_root is not None:
        _stop_pending_startup_children(children_meta, repo_root, failures)
    return failures


def _prune_inactive_overflow_children(
    *,
    repo_root: str,
    children_meta: list[dict[str, Any]],
) -> bool:
    """Drop dead overflow-child entries and restore their PR to baseline."""
    live_children: list[dict[str, Any]] = []
    pruned = False
    for child in children_meta:
        if _child_instance_index(child) is None or _overflow_child_is_live(repo_root, child):
            live_children.append(child)
            continue
        if not _reconcile_dead_overflow_child(repo_root, children_meta, child):
            live_children.append(child)
            continue
        pruned = True
    if pruned:
        children_meta[:] = live_children
    return pruned


def _overflow_child_is_live(repo_root: str, child: dict[str, Any]) -> bool:
    """A running pid that is not PROVEN to be some other process keeps the entry."""
    child_pid = _coerce_pid(child.get("pid"))
    if child_pid > 0 and _seam()._is_pid_running(child_pid):
        child_matches, _detail = _seam()._pid_is_codex_loop_probe(
            child_pid,
            expected_state_dir=_expected_child_state_dir(repo_root, child),
        )
        if child_matches is not False:
            return True
    return False


def _reconcile_dead_overflow_child(
    repo_root: str, children_meta: list[dict[str, Any]], child: dict[str, Any]
) -> bool:
    """Hand a dead overflow child's PR back to baseline; False keeps the stale entry for a retry."""
    agent = str(child.get("agent") or "")
    overflow_pr = _coerce_pid(child.get("overflow_pr"))
    if not agent or overflow_pr <= 0:
        return True
    try:
        if _overflow_child_should_restore_pr_to_baseline(repo_root=repo_root, child=child, pr=overflow_pr):
            _restore_overflow_pr_to_baseline_child(
                repo_root=repo_root, children_meta=children_meta, agent=agent, pr=overflow_pr
            )
        _clear_pruned_overflow_child_watch_state(
            repo_root=repo_root, children_meta=children_meta, child=child, pr=overflow_pr
        )
    except RuntimeError as exc:
        print(
            "supervisor: failed to reconcile dead overflow child state; "
            f"child={_child_label(agent, _child_instance_index(child))} "
            f"pr={overflow_pr}; error={exc}. Preserving stale entry for retry.",
            file=sys.stderr,
        )
        return False
    return True


def _overflow_dispatch_include_refs(
    supervisor_state: dict[str, Any],
) -> set[int] | None:
    if bool(supervisor_state.get("all_open")):
        return None
    include_refs: set[int] = set()
    for value in list(supervisor_state.get("explicit_refs") or []):
        try:
            ref = int(value)
        except (TypeError, ValueError):
            continue
        if ref > 0:
            include_refs.add(ref)
    return include_refs


def _persist_pruned_overflow_state(
    *,
    supervisor_path: str,
    supervisor_state: dict[str, Any],
    context: str,
) -> None:
    try:
        _seam().write_supervisor_state(supervisor_path, supervisor_state)
    except (OSError, TypeError, ValueError) as exc:
        print(
            "supervisor: failed to persist overflow-dispatch state after "
            f"{context}; state={supervisor_path!r}; "
            f"error={type(exc).__name__}: {exc}",
            file=sys.stderr,
        )


def _gc_worktree_slots_on_exit() -> None:
    """Reclaim DEAD_CLAIM worktree slots leaked by abnormal child exits.

    Each abnormal child exit (CI failure → daemon retry, codex crash,
    SIGKILL, parent reboot) leaks the worktree slot the child was
    using; over weeks the pool fills up (hstack#978). Conservative:
    pass ``--commit`` WITHOUT ``--include-stale`` so only slots with a
    claim token + provably dead PID (DEAD_CLAIM) are reclaimed. Slots
    with dirty trees, unpushed commits, or simply no claim token stay
    put — operator GC territory.

    Best-effort: any failure logs to stderr and returns; never blocks
    daemon shutdown on the gc subprocess.
    """
    stale_hours = os.environ.get("CODEX_DAEMON_GC_WORKTREE_STALE_HOURS", "48")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "hstack", "worktree", "gc", "--commit", "--stale-after-hours", stale_hours],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        print(
            f"supervisor: worktree gc on exit raised "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return
    _report_worktree_gc(proc)


def _report_worktree_gc(proc: subprocess.CompletedProcess[str]) -> None:
    """One stderr line: the failure with its output head, or the gc summary's last line."""
    if proc.returncode != 0:
        print(
            f"supervisor: worktree gc on exit rc={proc.returncode}: "
            f"{(proc.stdout + proc.stderr).strip()[:400]}",
            file=sys.stderr,
        )
        return
    # Compact one-liner — full output lives in the supervisor's tail
    # if the operator needs the per-slot detail.
    summary_lines = proc.stdout.strip().splitlines()
    summary = summary_lines[-1] if summary_lines else "ok"
    print(f"supervisor: worktree gc on exit: {summary}", file=sys.stderr)


def _reserve_into_instance_state(
    overflow_state_dir: str, rollbacks: tuple[dict[str, Any], dict[str, Any]], *, label: str, pr: int
) -> bool:
    try:
        _reserve_overflow_state_entry(state_dir=overflow_state_dir, pr=pr, rollback=rollbacks[1])
    except (OSError, TypeError, ValueError) as exc:
        baseline_detail, overflow_state_detail = _restore_overflow_dispatch_rollbacks(
            baseline_rollback=rollbacks[0], overflow_state_rollback=rollbacks[1],
        )
        print(
            "supervisor: failed to reserve overflow child state before "
            f"spawn; child={label} pr={pr} state_dir={overflow_state_dir!r}; "
            f"error={type(exc).__name__}: {exc}; rollback={baseline_detail}; "
            f"overflow_state={overflow_state_detail}",
            file=sys.stderr,
        )
        return False
    return True


def _snapshot_overflow_state(
    overflow_state_dir: str, rollback: dict[str, Any], *, label: str, pr: int
) -> dict[str, Any] | None:
    """Capture the instance state dir before reserving into it; on failure restore the baseline and report."""
    try:
        return _capture_overflow_state_entry(overflow_state_dir)
    except (OSError, TypeError, ValueError) as exc:
        try:
            _restore_baseline_child_assignment(rollback)
        except (OSError, TypeError, ValueError) as restore_exc:
            baseline_detail = (
                "baseline restore failed: "
                f"{type(restore_exc).__name__}: {restore_exc}"
            )
        else:
            baseline_detail = "baseline restored"
        print(
            "supervisor: failed to snapshot overflow child state before "
            f"spawn; child={label} pr={pr} state_dir={overflow_state_dir!r}; "
            f"error={type(exc).__name__}: {exc}; rollback={baseline_detail}",
            file=sys.stderr,
        )
        return None


def _persist_pending_overflow_child(
    spawn: _OverflowSpawn, supervisor_state: dict[str, Any], children_meta: list[dict[str, Any]],
    request: tuple[str, int, int], rollbacks: tuple[dict[str, Any], dict[str, Any]],
) -> dict[str, Any] | None:
    """Record a startup-pending child and persist it BEFORE spawning; ``None`` (rolled back) when that fails."""
    agent, pr, instance_index = request
    pending_child = {
        "agent": agent, "pid": 0, "refs": [pr],
        "log_path": _child_log_path(spawn.supervisor_path, f"{agent}-instance-{instance_index}"),
        "command": "", "spawned_at": time.time(), "instance_index": instance_index, "overflow_pr": pr,
        "startup_pending": True,
    }
    children_meta.append(pending_child)
    try:
        _seam().write_supervisor_state(spawn.supervisor_path, supervisor_state)
    except (OSError, TypeError, ValueError) as exc:
        children_meta.pop()
        baseline_detail, overflow_state_detail = _restore_overflow_dispatch_rollbacks(
            baseline_rollback=rollbacks[0], overflow_state_rollback=rollbacks[1],
        )
        print(
            "supervisor: failed to persist pending overflow child before "
            f"spawn; child={_child_label(agent, instance_index)} pr={pr} state={spawn.supervisor_path!r}; "
            f"error={type(exc).__name__}: {exc}; rollback={baseline_detail}; "
            f"overflow_state={overflow_state_detail}",
            file=sys.stderr,
        )
        return None
    return pending_child


def _abandon_unstarted_overflow_child(
    spawn: _OverflowSpawn,
    supervisor_state: dict[str, Any],
    children_meta: list[dict[str, Any]],
    pending_child: dict[str, Any],
    request: tuple[str, int, int],
    rollbacks: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    """The child never started: drop the pending entry, roll back both reservations, clear the state."""
    agent, pr, instance_index = request
    if pending_child in children_meta:
        children_meta.remove(pending_child)
    baseline_detail, overflow_state_detail = _restore_overflow_dispatch_rollbacks(
        baseline_rollback=rollbacks[0], overflow_state_rollback=rollbacks[1],
    )
    state_detail = _clear_pending_state_detail(spawn.supervisor_path, supervisor_state)
    print(
        "supervisor: overflow child failed to start after baseline handoff; "
        f"child={_child_label(agent, instance_index)} pr={pr}; rollback={baseline_detail}; "
        f"overflow_state={overflow_state_detail}; "
        f"state={state_detail}",
        file=sys.stderr,
    )


def _persist_started_overflow_child(
    spawn: _OverflowSpawn, supervisor_state: dict[str, Any], children_meta: list[dict[str, Any]],
    child_meta: dict[str, Any], request: tuple[str, int, int], rollbacks: tuple[dict[str, Any], dict[str, Any]],
) -> None:
    """Persist the started child; if that fails, stop it, roll back, clear the state and report."""
    agent, pr, instance_index = request
    try:
        _seam().write_supervisor_state(spawn.supervisor_path, supervisor_state)
    except (OSError, TypeError, ValueError) as exc:
        if child_meta in children_meta:
            children_meta.remove(child_meta)
        stop_detail = _stop_overflow_child_after_failure(
            repo_root=spawn.repo_root, agent=agent, instance_index=instance_index,
        )
        baseline_detail, overflow_state_detail = _restore_overflow_dispatch_rollbacks(
            baseline_rollback=rollbacks[0], overflow_state_rollback=rollbacks[1],
        )
        state_detail = _clear_pending_state_detail(spawn.supervisor_path, supervisor_state)
        print(
            "supervisor: failed to persist overflow child metadata; "
            f"child={_child_label(agent, instance_index)} pr={pr} state={spawn.supervisor_path!r}; "
            f"error={type(exc).__name__}: {exc}; "
            f"rollback={baseline_detail}; child={stop_detail}; "
            f"overflow_state={overflow_state_detail}; "
            f"state={state_detail}",
            file=sys.stderr,
        )


def _clear_pending_state_detail(supervisor_path: str, supervisor_state: dict[str, Any]) -> str:
    """Re-persist the state after removing an entry; the outcome as the report's ``state=`` text."""
    try:
        _seam().write_supervisor_state(supervisor_path, supervisor_state)
    except (OSError, TypeError, ValueError) as clear_exc:
        return (
            "pending state clear failed: "
            f"{type(clear_exc).__name__}: {clear_exc}"
        )
    return "pending state cleared"
