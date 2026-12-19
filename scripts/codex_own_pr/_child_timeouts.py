"""Idle / runtime timeout probes and child lifecycle reapers.

Extracted from ``child.py`` as part of the bulk-shorten sweep. Behavior
is byte-identical to the prior in-line implementation; only the file
location changed. Public re-exports live on ``codex_own_pr.child``.
"""

from __future__ import annotations

import logging
import os
import signal
import time

from codex_own_pr._child_outcome import (
    ChildOutcome as ChildOutcome,
)
from codex_own_pr._child_outcome import (
    ChildProcess as ChildProcess,
)
from codex_own_pr._child_outcome import (
    _extract_exit_code as _extract_exit_code,
)
from codex_own_pr._child_outcome import (
    _final_local_head_oid as _final_local_head_oid,
)
from codex_own_pr._child_outcome import (
    _make_outcome as _make_outcome,
)
from codex_own_pr._child_outcome import (
    _natural_completion_reason as _natural_completion_reason,
)
from codex_own_pr._child_outcome import (
    _reason_from_exit_code as _reason_from_exit_code,
)
from codex_own_pr._child_outcome import (
    _signal_reason as _signal_reason,
)
from codex_own_pr._child_outcome import (
    _signal_reason_from_status as _signal_reason_from_status,
)
from codex_own_pr._child_outcome import (
    _wait_exit_code as _wait_exit_code,
)
from codex_own_pr._child_runtime import (
    _clear_runtime_files,
    _pid_exists,
    _reassign_pr_writer_lease_to_pid,
)

logger = logging.getLogger("codex_own_pr.child")

DEFAULT_TERMINATE_CHILD_GRACE_SECONDS = 10


def is_alive(child: ChildProcess) -> bool:
    """Check if the child process is still running.

    Uses waitpid(WNOHANG) to detect exited children and caches the wait
    status so ``reap_child`` can later report the real exit code.
    """
    if child.waited_status is not None:
        return False

    try:
        wpid, status = os.waitpid(child.pid, os.WNOHANG)
        if wpid != 0:
            child.waited_status = status
            return False
        return True
    except ChildProcessError:
        pass

    try:
        os.kill(child.pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we lack permission (shouldn't happen for our
        # own children, but treat as alive to be safe).
        return True


def check_idle(child: ChildProcess, timeout_seconds: int) -> bool:
    """Return True if the child's log file has not grown for timeout_seconds.

    Updates child.last_log_size and child.last_activity_at as a side effect.
    """
    try:
        current_size = os.path.getsize(child.log_path)
    except OSError:
        current_size = 0

    now = time.time()

    if current_size != child.last_log_size:
        child.last_log_size = current_size
        child.last_activity_at = now
        return False

    return (now - child.last_activity_at) >= timeout_seconds


def check_runtime(child: ChildProcess, max_seconds: int) -> bool:
    """Return True if the child has exceeded its maximum runtime."""
    return (time.time() - child.started_at) >= max_seconds


def _protect_lease_of_unconfirmed_child(child: ChildProcess, context: str) -> None:
    """The child could not be confirmed dead — protect its PR-writer lease.

    The lease's owner pid is the long-lived daemon-loop, NOT this writer child
    (separate session). Every exit path that leaves the child possibly alive
    must therefore re-home the lease to the writer's own pid BEFORE the loop's
    shutdown paths run: once the loop exits, a loop-owned lease has a same-host
    dead owner and is immediately stealable (and the loop's own
    ``_release_writer_leases`` blanket release would free it directly) while
    the writer may still be pushing — the double-writer race (hstack#1157,
    sibling of the orphan-GC holes closed by hstack#1150/#1155). Re-homed, the
    standard staleness machinery protects the lease while the writer runs and
    reclaims it the moment the writer exits. ``"gone"`` is benign (the writer
    already self-released); ``"failed"`` is surfaced loudly — runtime files are
    retained so orphan-GC / the daemon's shutdown re-probe can retry.
    """
    rehome_state = _reassign_pr_writer_lease_to_pid(child.runtime_dir, child.pid)
    if rehome_state == "rehomed":
        logger.warning(
            "terminate_child for PR #%d: child pid=%d could not be confirmed "
            "dead (%s); RE-HOMED its PR writer lease to the writer pid so no "
            "shutdown release/sweep can free it under a live writer "
            "(hstack#1157).",
            child.pr_number, child.pid, context,
        )
    elif rehome_state == "failed":
        logger.error(
            "terminate_child for PR #%d: child pid=%d could not be confirmed "
            "dead (%s) AND its PR writer lease could not be re-homed off the "
            "daemon-loop pid (rival holder or transient lease-store error) — "
            "the lease is stealable once this loop exits. Retaining runtime "
            "files so orphan-GC / the shutdown lease re-probe can retry "
            "(hstack#1157).",
            child.pr_number, child.pid, context,
        )


def terminate_child(
    child: ChildProcess,
    grace_seconds: int = DEFAULT_TERMINATE_CHILD_GRACE_SECONDS,
) -> ChildOutcome:
    """Terminate a child process group: SIGTERM, wait, then SIGKILL if needed.

    Returns an outcome with the exit code and termination reason.

    hstack#112: every exit path force-releases the claimed worktree
    via the stored claim_script, not just the SIGKILL-escalation path.
    The SIGTERM paths and the already-dead path were leaking worktrees
    because they skipped ``release_claim`` — on a daemon that killed
    many children the cumulative leak reached 24 GB / 150 stale slots
    before disk pressure forced OOM.
    """
    if not is_alive(child):
        return _released_outcome(child, reason="")
    early = _sigterm_group(child)
    if early is not None:
        return early

    # Wait up to grace_seconds for the process to exit
    deadline = time.time() + grace_seconds
    while time.time() < deadline:
        if not is_alive(child):
            return _released_outcome(child, reason="terminated")
        time.sleep(0.1)

    # Still alive — escalate to SIGKILL
    sigkill_permission_denied = _sigkill_group(child)

    # Brief wait for SIGKILL to take effect (only if we could signal)
    for _ in range(20):
        if not is_alive(child):
            break
        time.sleep(0.05)

    if is_alive(child):
        return _unconfirmed_kill_outcome(child, sigkill_permission_denied)
    return _released_outcome(child, reason="terminated")


def _released_outcome(child: ChildProcess, *, reason: str) -> ChildOutcome:
    """The child is gone: record its outcome, then release its worktree claim."""
    outcome = _make_outcome(child, reason=reason)
    _clear_runtime_files(child.runtime_dir, release_claim=True, force_release=True)
    return outcome


def _sigterm_group(child: ChildProcess) -> ChildOutcome | None:
    """SIGTERM the process group; an outcome when that already settles the child."""
    try:
        os.killpg(child.pgid, signal.SIGTERM)
    except ProcessLookupError:
        # Process group is gone — child already exited. Safe to
        # release the claimed worktree.
        return _released_outcome(child, reason="")
    except PermissionError:
        # We can't signal the process group (different UID namespace,
        # privileged child, etc.). The child is still alive — DO NOT
        # release the worktree: another claim would racily own the
        # same slot while the original process keeps writing. Leak
        # the slot intentionally and surface the condition so the
        # operator can intervene. hstack#112b.
        logger.warning(
            "terminate_child for PR #%d: killpg SIGTERM got PermissionError "
            "on pgid=%d; child is likely still running. NOT releasing the "
            "claimed worktree at this reap to avoid concurrent-use races. "
            "Operator must manually reclaim via 'bash <claim_script> release "
            "<worktree> --force' once the process exits.",
            child.pr_number, child.pgid,
        )
        _protect_lease_of_unconfirmed_child(
            child, "killpg SIGTERM PermissionError; child likely still running"
        )
        return _make_outcome(child, reason="signal_denied")
    return None


def _sigkill_group(child: ChildProcess) -> bool:
    """SIGKILL the process group; True when delivery was denied."""
    try:
        os.killpg(child.pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        # Same race concern as the SIGTERM PermissionError branch —
        # if we can't signal, the child is still alive. Mark so the
        # finalizer below does NOT release the worktree, and surface
        # the condition. hstack#112b.
        logger.warning(
            "terminate_child for PR #%d: killpg SIGKILL got PermissionError "
            "on pgid=%d; child is likely still running. NOT releasing the "
            "claimed worktree at this reap to avoid concurrent-use races.",
            child.pr_number, child.pgid,
        )
        return True
    return False


def _unconfirmed_kill_outcome(child: ChildProcess, sigkill_permission_denied: bool) -> ChildOutcome:
    # The child is STILL alive: either SIGKILL delivery was denied, or
    # SIGKILL was DELIVERED but the pid did not exit within the
    # confirmation window — delivery only confirms the signal, not the
    # exit; a writer wedged in an uninterruptible (D-state) salvage-push
    # syscall survives SIGKILL until that syscall returns. Declaring it
    # "terminated" here and force-releasing its lease + worktree was the
    # double-writer hole hstack#1157 (2): the orphan-GC path gained this
    # exact guard in hstack#1150/#1155, the orderly-shutdown path did not.
    _protect_lease_of_unconfirmed_child(
        child,
        "SIGKILL PermissionError" if sigkill_permission_denied
        else "still present after SIGKILL (possible D-state salvage-push)",
    )
    return _make_outcome(
        child,
        reason="signal_denied" if sigkill_permission_denied else "kill_unconfirmed",
    )


def reap_child(child: ChildProcess) -> ChildOutcome | None:
    """Non-blocking check if child has exited. Returns outcome or None.

    Uses waitpid(WNOHANG) to both detect exit and collect the exit status.

    hstack#112: on every reap (success OR failure) force-release the
    claimed worktree via the stored claim_script. The child's shell
    trap is the primary release path, but it doesn't fire on SIGKILL
    / exit=-1 / segfault — leaving the worktree slot claimed and the
    disk space consumed. Retries then allocate new slots each cycle;
    150 slots × ~160MB = 24 GB observed on QTP before OOM. Calling
    release here with ``force=True`` is idempotent: the trap-driven
    path already cleared the lock for clean exits, ``worktree-claim.sh
    release --force`` handles the already-released case gracefully.
    Failed releases surface via ``_release_claimed_worktree``'s
    captured stderr so operators see the leak rather than discovering
    it via disk-full alerts.
    """
    if child.waited_status is not None:
        status = child.waited_status
        child.waited_status = None
        return _status_outcome(child, status)

    try:
        wpid, status = os.waitpid(child.pid, os.WNOHANG)
    except ChildProcessError:
        # Already reaped or not our child — check if still alive
        if _pid_exists(child.pid):
            return None
        return _reaped_outcome(
            child,
            exit_code=-1,
            terminated_reason=(
                _natural_completion_reason(child) or "exit_status_unavailable"
            ),
        )

    if wpid == 0:
        return None  # still running
    return _status_outcome(child, status)


def _status_outcome(child: ChildProcess, status: int) -> ChildOutcome:
    """Outcome for a child whose waitpid status was collected."""
    exit_code = _extract_exit_code(status)
    terminated_reason = (
        _natural_completion_reason(child) or _signal_reason_from_status(status)
    )
    return _reaped_outcome(child, exit_code=exit_code, terminated_reason=terminated_reason)


def _reaped_outcome(child: ChildProcess, *, exit_code: int, terminated_reason: str) -> ChildOutcome:
    """Read the final head, release the claim, and record the outcome — in that order."""
    final_local_head_oid = _final_local_head_oid(child)
    _clear_runtime_files(child.runtime_dir, release_claim=True, force_release=True)
    return ChildOutcome(
        pr_number=child.pr_number,
        exit_code=exit_code,
        runtime_seconds=time.time() - child.started_at,
        terminated_reason=terminated_reason,
        log_path=child.log_path,
        launch_head_oid=child.launch_head_oid,
        superseded_by_head_oid=child.superseded_by_head_oid,
        final_local_head_oid=final_local_head_oid,
    )


def read_child_log_tail(child: ChildProcess, lines: int = 20) -> str:
    """Return the last N lines of the child's log file."""
    try:
        with open(child.log_path) as f:
            all_lines = f.readlines()
    except FileNotFoundError:
        return ""

    tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
    return "".join(tail)


