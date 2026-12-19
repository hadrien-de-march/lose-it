"""Child process records, exit-status decoding and outcome construction.

Split out of ``_child_timeouts.py`` (#1489) to keep that module under the
400-line file cap. ``_child_timeouts`` re-exports every name, and
``codex_own_pr.child`` keeps re-exporting them from there.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import time
from dataclasses import dataclass

from codex_own_pr._child_runtime import _read_runtime_state_value

logger = logging.getLogger("codex_own_pr.child")


@dataclass
class ChildProcess:
    """Represents a running child process."""

    pr_number: int
    pid: int
    pgid: int
    log_path: str
    runtime_dir: str
    started_at: float
    last_log_size: int = 0
    last_activity_at: float = 0.0
    waited_status: int | None = None
    # Head SHA observed on GitHub at the moment this child was launched.
    # The daemon uses it to detect when the PR branch advanced while the
    # child is still running. Head changes mark the child superseded but
    # do not kill it; the child gets to reach its own publish/salvage
    # checkpoint and the next daemon cycle relaunches on the newer head.
    # hstack#182, hstack#580.
    launch_head_oid: str = ""
    superseded_by_head_oid: str = ""
    writer_lease_token: str = ""
    writer_lease_repo_root: str = ""


@dataclass
class ChildOutcome:
    """Result of a completed or terminated child process."""

    pr_number: int
    exit_code: int
    runtime_seconds: float
    terminated_reason: str = ""  # "", "idle_timeout", "max_runtime"
    # Path to the child's captured stdout+stderr log. The daemon surfaces the
    # tail of this file on every non-zero / signal-killed exit so the
    # operator can see WHY the child died. Empty only when the child never
    # got far enough to have a log path (terminated during construction).
    log_path: str = ""
    launch_head_oid: str = ""
    superseded_by_head_oid: str = ""
    final_local_head_oid: str = ""


def _natural_completion_reason(child: ChildProcess) -> str:
    """Return the non-timeout reason for a child that exited on its own."""
    if child.superseded_by_head_oid:
        return "superseded_by_head_change"
    return ""


def _final_local_head_oid(child: ChildProcess) -> str:
    runtime_head_oid = _read_runtime_state_value(
        child.runtime_dir, "final_local_head_oid"
    )
    if runtime_head_oid:
        return runtime_head_oid
    worktree_path = _read_runtime_state_value(child.runtime_dir, "worktree_path")
    if not worktree_path:
        return ""
    if not os.path.isdir(worktree_path):
        return ""
    return _git_head_of(child, worktree_path)


def _git_head_of(child: ChildProcess, worktree_path: str) -> str:
    """``git rev-parse HEAD`` in the child's worktree; ``""`` (logged) on failure."""
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "rev-parse", "HEAD"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "PR #%d: failed to recover final_local_head_oid from child worktree "
            "%s after runtime state omitted it: %s",
            child.pr_number, worktree_path, exc,
        )
        return ""
    final_head_oid = result.stdout.strip()
    if result.returncode != 0 or not final_head_oid:
        logger.warning(
            "PR #%d: git rev-parse HEAD failed while recovering "
            "final_local_head_oid from child worktree %s (rc=%d stderr=%s)",
            child.pr_number, worktree_path, result.returncode, result.stderr.strip(),
        )
        return ""
    return final_head_oid


def _extract_exit_code(status: int) -> int:
    """Extract exit code from a waitpid status value."""
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    if os.WIFSIGNALED(status):
        return 128 + os.WTERMSIG(status)
    return -1


def _signal_reason(signum: int) -> str:
    try:
        name = signal.Signals(signum).name
    except ValueError:
        name = f"SIG{signum}"
    return f"signal:{name}"


def _signal_reason_from_status(status: int) -> str:
    if os.WIFSIGNALED(status):
        return _signal_reason(os.WTERMSIG(status))
    return ""


def _reason_from_exit_code(exit_code: int) -> str:
    if exit_code < 0:
        return "exit_status_unavailable"
    if exit_code > 128:
        return _signal_reason(exit_code - 128)
    return ""


def _make_outcome(child: ChildProcess, reason: str) -> ChildOutcome:
    """Build a ChildOutcome, waiting briefly to reap the exit code."""
    status_reason = ""
    if child.waited_status is not None:
        status = child.waited_status
        child.waited_status = None
        exit_code = _extract_exit_code(status)
        status_reason = _signal_reason_from_status(status)
    else:
        exit_code = _wait_exit_code(child.pid)
    runtime = time.time() - child.started_at
    terminated_reason = (
        reason
        or _natural_completion_reason(child)
        or status_reason
        or _reason_from_exit_code(exit_code)
    )
    return ChildOutcome(
        pr_number=child.pr_number,
        exit_code=exit_code,
        runtime_seconds=runtime,
        terminated_reason=terminated_reason,
        log_path=child.log_path,
        launch_head_oid=child.launch_head_oid,
        superseded_by_head_oid=child.superseded_by_head_oid,
        final_local_head_oid=_final_local_head_oid(child),
    )


def _wait_exit_code(pid: int, timeout: float = 1.0) -> int:
    """Try to collect the exit code of a process via waitpid.

    Returns -1 if we cannot collect it (e.g. not our child).
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            wpid, status = os.waitpid(pid, os.WNOHANG)
            if wpid == 0:
                time.sleep(0.05)
                continue
            return _extract_exit_code(status)
        except ChildProcessError:
            return -1
    return -1
