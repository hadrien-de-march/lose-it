"""SIGTERM -> SIGKILL escalation for orphan ``_daemon-loop`` children.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap).
``_orphan_gc.terminate_orphans`` is the public entry point; it injects its own
``_pid_alive_as_codex_loop`` and ``_SIGKILL_CONFIRM_SECONDS`` at call time so a
test patch on either still reaches this code.
"""
from __future__ import annotations

import os
import signal
import time

from codex_own_pr._orphan_gc_records import CodexLoopProbe, OrphanChild, TerminationResult


def _result(
    orphan: OrphanChild, *, ok: bool, message: str, terminated: bool = False, loop_confirmed_dead: bool = False
) -> TerminationResult:
    """Build one orphan's ``TerminationResult``."""
    return TerminationResult(
        pid=orphan.pid,
        state_dir=orphan.state_dir,
        ok=ok,
        message=message,
        terminated=terminated,
        loop_confirmed_dead=loop_confirmed_dead,
    )


def _guard_failure(
    orphan: OrphanChild, *, alive_probe: CodexLoopProbe, failure_prefix: str, gone_message: str
) -> TerminationResult | None:
    """Re-verify the PID is still OUR daemon loop; return the refusal result, or ``None`` to proceed."""
    alive_codex, cmdline, probe_error = alive_probe(
        orphan.pid, expected_state_dir=orphan.state_dir
    )
    if cmdline is None:
        return _result(
            orphan,
            ok=False,
            message=(
                f"{failure_prefix} "
                f"pid={orphan.pid} ({orphan.state_dir.name}): "
                f"{probe_error or 'unknown ps failure'}"
            ),
        )
    if not alive_codex:
        return _result(orphan, ok=True, message=gone_message, loop_confirmed_dead=True)
    return None


def _wait_for_exit(pid: int, *, seconds: float, poll_seconds: float) -> bool:
    """Poll ``kill(pid, 0)`` until the PID is gone (True) or ``seconds`` elapse (False)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        time.sleep(poll_seconds)
    return False


def _send_sigterm(orphan: OrphanChild) -> TerminationResult | None:
    """SIGTERM the orphan; return a final result when delivery itself settled it."""
    try:
        os.kill(orphan.pid, signal.SIGTERM)
    except ProcessLookupError:
        return _result(
            orphan, ok=True, message=f"pid={orphan.pid} exited before SIGTERM arrived", terminated=True
        )
    except PermissionError as exc:
        return _result(orphan, ok=False, message=f"permission denied SIGTERM pid={orphan.pid}: {exc}")
    return None


def _sigkill_and_confirm(
    orphan: OrphanChild, *, grace_seconds: float, sigkill_confirm_seconds: float
) -> TerminationResult:
    """SIGKILL the orphan and report whether its exit was confirmed."""
    try:
        os.kill(orphan.pid, signal.SIGKILL)
    except ProcessLookupError:
        return _result(
            orphan, ok=True, message=f"SIGTERM pid={orphan.pid}; exited during grace", terminated=True
        )
    # ``os.kill(SIGKILL)`` returning only confirms signal DELIVERY, not
    # process EXIT — a process wedged in an uninterruptible (D-state)
    # syscall survives SIGKILL until that syscall returns. Confirm the PID
    # is actually gone before declaring it ``terminated`` (lease-sweep
    # eligible): a not-yet-dead PID could still be a live writer, and
    # sweeping its leases would re-introduce the double-writer race
    # (hstack#1122 fu2 review HIGH). If it does not exit within the brief
    # confirmation window, ok stays True (we did SIGKILL it) but
    # terminated=False so the sweep leaves its leases to the TTL.
    kill_confirmed = _wait_for_exit(orphan.pid, seconds=sigkill_confirm_seconds, poll_seconds=0.05)
    if kill_confirmed:
        message = f"SIGTERM then SIGKILL pid={orphan.pid} after {grace_seconds}s; confirmed exit"
    else:
        message = (
            f"SIGTERM then SIGKILL pid={orphan.pid} after {grace_seconds}s; "
            "still present after SIGKILL (possible D-state) — leases NOT swept"
        )
    return _result(orphan, ok=True, message=message, terminated=kill_confirmed)


def _terminate_one(
    orphan: OrphanChild, *, grace_seconds: float, alive_probe: CodexLoopProbe, sigkill_confirm_seconds: float
) -> TerminationResult:
    """Run the guarded SIGTERM -> grace -> guarded SIGKILL sequence for one orphan."""
    # Re-verify cmdline NOW to defend against same-second PID
    # recycling between discovery and termination.
    refused = _guard_failure(
        orphan,
        alive_probe=alive_probe,
        failure_prefix="ps inspection failed before terminating",
        gone_message=f"pid={orphan.pid} already gone or recycled before termination",
    ) or _send_sigterm(orphan)
    if refused is not None:
        return refused
    if _wait_for_exit(orphan.pid, seconds=grace_seconds, poll_seconds=0.1):
        return _result(
            orphan, ok=True, message=f"SIGTERM pid={orphan.pid}; exited within grace", terminated=True
        )
    # Re-check the daemon-loop/state-dir guard before SIGKILL too. The
    # process can exit during grace and the PID can be recycled to an
    # unrelated process before escalation.
    refused = _guard_failure(
        orphan,
        alive_probe=alive_probe,
        failure_prefix="ps inspection failed before SIGKILL",
        gone_message=f"SIGTERM pid={orphan.pid}; already gone or recycled before SIGKILL",
    )
    if refused is not None:
        return refused
    return _sigkill_and_confirm(
        orphan, grace_seconds=grace_seconds, sigkill_confirm_seconds=sigkill_confirm_seconds
    )


def terminate_orphans_with(
    orphans: list[OrphanChild],
    *,
    dry_run: bool,
    grace_seconds: float,
    alive_probe: CodexLoopProbe,
    sigkill_confirm_seconds: float,
) -> list[TerminationResult]:
    """Implementation of ``_orphan_gc.terminate_orphans`` with its probe seams injected."""
    results: list[TerminationResult] = []
    for orphan in orphans:
        if dry_run:
            results.append(
                _result(
                    orphan,
                    ok=True,
                    message=f"dry-run: would SIGTERM pid={orphan.pid} ({orphan.state_dir.name})",
                )
            )
            continue
        results.append(
            _terminate_one(
                orphan,
                grace_seconds=grace_seconds,
                alive_probe=alive_probe,
                sigkill_confirm_seconds=sigkill_confirm_seconds,
            )
        )
    return results
