"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import argparse
import importlib
import os
import signal
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _child_identity,
    _child_instance_index,
    _child_label,
    _coerce_pid,
    _shutdown_grace_seconds_for_children,
)
from codex_own_pr._sup_overflow_spawn import (
    _pending_startup_wait_seconds,
    _stop_pending_startup_child,
)
from codex_own_pr._sup_spawn import (
    _child_stop_result_is_stale,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def cmd_supervisor_stop(args: argparse.Namespace) -> None:
    """Stop every child daemon tracked by the supervisor (hstack#421).

    PR B: if ``supervisor_start_pid`` is alive, signal it FIRST so its
    SIGTERM handler propagates to all children as a single coordinated
    shutdown. This avoids the racy "stop each child individually,
    supervisor then re-spawns them" loop the legacy
    child-by-child stop path could hit if the supervisor's
    re-enumeration cycle (added in a follow-up PR) overlapped with
    ``stop``. Falls back to per-child stop when supervisor_pid is
    absent (pre-PR-B state files) or already dead.
    """
    cli = sys.modules["codex_own_pr.cli"]
    repo_root = cli._detect_repo_root()
    supervisor_path = _seam().compute_supervisor_state_path(repo_root)
    data = _seam().read_supervisor_state(supervisor_path)
    if data is None:
        print(
            f"No supervisor state file found at {supervisor_path}. "
            "Use 'daemon stop' for a single-agent daemon.",
            file=sys.stderr,
        )
        sys.exit(1)

    children: list[dict[str, Any]] = list(data.get("children", []))
    supervisor_pid = _coerce_pid(data.get("supervisor_start_pid", 0))
    supervisor_matches = _stop_supervisor_process(supervisor_pid, supervisor_path, children)
    if not children:
        _seam().delete_supervisor_state(supervisor_path)
        print(f"Supervisor state at {supervisor_path} had no children; cleared.")
        return
    failures: list[tuple[str, int | None, int, str]] = []
    for child in children:
        _stop_tracked_child(repo_root, child, failures)
    if failures:
        _preserve_failed_children(data, children, failures, supervisor_path)
    _seam().delete_supervisor_state(supervisor_path)
    if supervisor_pid > 0 and supervisor_matches is True:
        print(f"Stopped supervisor pid={supervisor_pid} (children verified via stop path).")
        return
    print(f"Supervisor stopped  state={supervisor_path}")


def _stop_supervisor_process(supervisor_pid: int, supervisor_path: str, children: list[dict[str, Any]]) -> bool:
    """SIGTERM a verified supervisor and wait for it (SIGKILL when wedged); True when it was ours to signal.

    Any state that makes the stop unsafe to continue (an uninspectable pid, a failed signal, a supervisor
    that survives SIGKILL) exits 1 with the state preserved for retry.
    """
    if supervisor_pid <= 0:
        return False
    supervisor_matches, supervisor_detail = _seam()._pid_is_codex_supervisor_probe(
        supervisor_pid, supervisor_path=supervisor_path
    )
    if supervisor_matches is None:
        print(
            "supervisor: could not inspect supervisor pid="
            f"{supervisor_pid}; preserving state for retry. "
            f"detail={supervisor_detail}",
            file=sys.stderr,
        )
        sys.exit(1)
    if supervisor_matches is not True:
        return supervisor_matches
    if not _sigterm_supervisor(supervisor_pid):
        return False
    # Wait for the supervisor to reap its children and exit.
    # The supervisor's shutdown handler does its own grace+kill
    # loop bounded by ``_SUPERVISOR_SHUTDOWN_GRACE_S``;
    # if an overflow child is still inside the bounded startup
    # window, give the handler time to stop it via the child
    # state dir before escalating to SIGKILL.
    supervisor_wait_seconds = max(
        _shutdown_grace_seconds_for_children(children) + 2.0,
        _pending_startup_wait_seconds(children) + 2.0,
    )
    _wait_for_pid_exit(supervisor_pid, supervisor_wait_seconds, 0.2)
    if _seam()._is_pid_running(supervisor_pid):
        _kill_wedged_supervisor(supervisor_pid, supervisor_path, supervisor_wait_seconds)
    return True


def _sigterm_supervisor(supervisor_pid: int) -> bool:
    """SIGTERM the supervisor; False when it is already gone, exit 1 (state kept) when signalling fails."""
    try:
        os.kill(supervisor_pid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError) as exc:
        print(
            "supervisor: failed to SIGTERM supervisor pid="
            f"{supervisor_pid}; preserving state for retry. "
            f"detail={type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    return True


def _wait_for_pid_exit(pid: int, seconds: float, step: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _seam()._is_pid_running(pid):
            break
        time.sleep(step)


def _kill_wedged_supervisor(supervisor_pid: int, supervisor_path: str, supervisor_wait_seconds: float) -> None:
    """SIGKILL a supervisor that outlived SIGTERM, after re-verifying it is still ours."""
    supervisor_matches_after_wait, supervisor_detail_after_wait = _seam()._pid_is_codex_supervisor_probe(
        supervisor_pid, supervisor_path=supervisor_path
    )
    if supervisor_matches_after_wait is None:
        print(
            "supervisor: could not re-inspect supervisor pid="
            f"{supervisor_pid} before SIGKILL; preserving state "
            f"for retry. detail={supervisor_detail_after_wait}",
            file=sys.stderr,
        )
        sys.exit(1)
    if supervisor_matches_after_wait is False:
        print(
            "supervisor: supervisor pid="
            f"{supervisor_pid} changed ownership during shutdown "
            "grace; skipping SIGKILL and falling back to per-child "
            f"stop. detail={supervisor_detail_after_wait}",
            file=sys.stderr,
        )
        return
    print(
        f"supervisor: pid={supervisor_pid} did not exit within "
        f"{supervisor_wait_seconds}s of SIGTERM; "
        "escalating to SIGKILL.",
        file=sys.stderr,
    )
    _sigkill_supervisor(supervisor_pid)


def _sigkill_supervisor(supervisor_pid: int) -> None:
    try:
        os.kill(supervisor_pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except (PermissionError, OSError) as exc:
        print(
            "supervisor: failed to SIGKILL wedged supervisor "
            f"pid={supervisor_pid}; preserving state for retry. "
            f"detail={type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        sys.exit(1)
    _wait_for_pid_exit(supervisor_pid, 2.0, 0.1)
    if _seam()._is_pid_running(supervisor_pid):
        print(
            "supervisor: supervisor pid="
            f"{supervisor_pid} remained alive after SIGKILL; "
            "preserving state for retry.",
            file=sys.stderr,
        )
        sys.exit(1)


def _stop_tracked_child(
    repo_root: str, child: dict[str, Any], failures: list[tuple[str, int | None, int, str]]
) -> None:
    """Stop one tracked child; a failure (or a stop that raised) is appended for the retry state."""
    agent = str(child.get("agent") or "")
    if not agent:
        return
    instance_index = _child_instance_index(child)
    label = _child_label(agent, instance_index)
    result = _child_stop_result(repo_root, child, agent, instance_index, label, failures)
    if result is None:
        return
    rc, stdout, stderr = result
    if rc == 0:
        print(f"supervisor: stopped child {label}")
        return
    if _child_stop_result_is_stale(rc, stdout, stderr):
        print(
            f"supervisor: child {label} was already stopped; "
            "clearing stale supervisor entry"
        )
        return
    failures.append(
        (agent, instance_index, rc, stderr.strip() or stdout.strip())
    )
    print(
        f"supervisor: child {label} stop returned rc={rc}",
        file=sys.stderr,
    )


def _child_stop_result(
    repo_root: str,
    child: dict[str, Any],
    agent: str,
    instance_index: int | None,
    label: str,
    failures: list[tuple[str, int | None, int, str]],
) -> tuple[int, str, str] | None:
    """``(rc, stdout, stderr)`` of the child's stop; ``None`` (failure recorded) when the stop itself raised."""
    if bool(child.get("startup_pending")):
        return _stop_pending_startup_child(repo_root=repo_root, child=child)
    try:
        return _seam().stop_child_daemon(repo_root=repo_root, agent=agent, instance_index=instance_index)
    except subprocess.TimeoutExpired as exc:
        failures.append((agent, instance_index, -1, str(exc)))
        print(
            f"supervisor: child {label} stop timed out; "
            "preserving supervisor entry for retry",
            file=sys.stderr,
        )
    except OSError as exc:
        failures.append((agent, instance_index, -1, f"{type(exc).__name__}: {exc}"))
        print(
            f"supervisor: child {label} stop failed before "
            "returning a result; preserving supervisor entry for retry",
            file=sys.stderr,
        )
    return None


def _preserve_failed_children(
    data: dict[str, Any],
    children: list[dict[str, Any]],
    failures: list[tuple[str, int | None, int, str]],
    supervisor_path: str,
) -> None:
    """Rewrite the state with only the children that failed to stop, report them, and exit 1."""
    failed_children = {(agent, instance_index) for agent, instance_index, _rc, _detail in failures}
    preserved = dict(data)
    preserved["children"] = [child for child in children if _child_identity(child) in failed_children]
    _seam().write_supervisor_state(supervisor_path, preserved)
    for agent, instance_index, rc, detail in failures:
        print(
            "supervisor: child "
            f"{_child_label(agent, instance_index)} stop failed rc={rc}; "
            f"detail={detail!r}",
            file=sys.stderr,
        )
    print(
        f"supervisor: {len(failures)} child(ren) reported a non-zero "
        "stop result: "
        f"{[_child_label(agent, instance_index) for agent, instance_index, _rc, _detail in failures]}. "
        f"State file "
        f"preserved at {supervisor_path} for retry.",
        file=sys.stderr,
    )
    sys.exit(1)


def _write_supervisor_bootstrap(
    bootstrap_path: str,
    *,
    supervisor_state: dict[str, Any],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> None:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _write_supervisor_bootstrap as implementation

    return implementation(
        bootstrap_path,
        supervisor_state=supervisor_state,
        interval=interval,
        max_runs=max_runs,
        max_concurrent=max_concurrent,
        model=model,
        extra_instructions=extra_instructions,
        engine=engine,
    )


def _supervisor_path_from_bootstrap_path(bootstrap_path: str) -> str:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _supervisor_path_from_bootstrap_path as implementation

    return implementation(bootstrap_path)


def _launch_persistent_supervisor(*, repo_root: str, supervisor_path: str) -> subprocess.Popen[bytes]:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _launch_persistent_supervisor as implementation

    return implementation(repo_root=repo_root, supervisor_path=supervisor_path)


def _wait_for_persistent_supervisor_ready(proc: subprocess.Popen[bytes], *, supervisor_path: str) -> None:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _wait_for_persistent_supervisor_ready as implementation

    return implementation(proc, supervisor_path=supervisor_path)


def _load_supervisor_bootstrap(bootstrap_path: str) -> dict[str, Any]:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import _load_supervisor_bootstrap as implementation

    return implementation(bootstrap_path)


def cmd_supervisor_loop(args: argparse.Namespace) -> None:
    """Delegate the persistent lifecycle while retaining original patch bindings."""
    from codex_own_pr._supervisor_bootstrap import cmd_supervisor_loop as implementation

    return implementation(args)


def cmd_supervisor_status(args: argparse.Namespace) -> None:
    """Aggregate per-child daemon status into a unified report."""
    from codex_own_pr._supervisor_status import cmd_supervisor_status as impl

    impl(args)
