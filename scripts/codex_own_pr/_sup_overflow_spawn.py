"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from codex_own_pr._sup_core import (
    _CHILD_START_READY_WAIT_MARGIN_SECONDS,
    _CHILD_START_WAIT_SECONDS,
    _child_instance_index,
    _child_label,
    _coerce_pid,
    _expected_child_state_dir,
)
from codex_own_pr._sup_owners import (
    _child_log_path,
)
from codex_own_pr._sup_spawn import (
    _child_stop_result_is_stale,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _pending_startup_child_stop_deadline_epoch(child: dict[str, Any]) -> float:
    """Return the latest wall-clock deadline for a pending overflow child.

    Pending overflow entries are written to supervisor state BEFORE the
    child start command begins so ``daemon stop --multi-agent`` can see
    them even if shutdown races with the startup window. Use the same
    bounded startup budget the spawn path uses before we conclude there
    is no daemon PID left to stop.
    """
    try:
        started_at = float(child.get("spawned_at"))
    except (TypeError, ValueError):
        started_at = time.time()
    return started_at + _CHILD_START_WAIT_SECONDS + _CHILD_START_READY_WAIT_MARGIN_SECONDS


def _pending_startup_wait_seconds(children: list[dict[str, Any]]) -> float:
    """Return the longest remaining startup-stop wait across ``children``."""
    now = time.time()
    remaining = 0.0
    for child in children:
        if not bool(child.get("startup_pending")):
            continue
        remaining = max(
            remaining,
            _pending_startup_child_stop_deadline_epoch(child) - now,
        )
    return max(0.0, remaining)


def _stop_pending_startup_child(
    *,
    repo_root: str,
    child: dict[str, Any],
) -> tuple[int, str, str]:
    """Retry ``daemon stop`` until a pending overflow child becomes stoppable.

    The supervisor may be asked to shut down while an overflow child is
    still inside ``spawn_child_daemon``'s bounded startup wait. The
    child has not been assigned a stable daemon PID yet, so the stop
    path must retry against the agent-scoped state dir until the daemon
    either exposes a PID or the bounded startup window expires.
    """
    agent = str(child.get("agent") or "")
    instance_index = _child_instance_index(child)
    if not agent or instance_index is None:
        return 1, "", "pending overflow child metadata was missing agent or instance_index"
    deadline = _pending_startup_child_stop_deadline_epoch(child)
    while True:
        try:
            rc, stdout, stderr = _seam().stop_child_daemon(
                repo_root=repo_root,
                agent=agent,
                instance_index=instance_index,
            )
        except subprocess.TimeoutExpired as exc:
            return -1, "", str(exc)
        except OSError as exc:
            return -1, "", f"{type(exc).__name__}: {exc}"
        if rc == 0 or not _child_stop_result_is_stale(rc, stdout, stderr):
            return rc, stdout, stderr
        if time.time() >= deadline:
            return rc, stdout, stderr
        time.sleep(0.2)


@dataclass(frozen=True)
class _OverflowSpawn:
    """The per-cycle settings every overflow spawn shares (supervisor start arguments)."""

    repo_root: str
    supervisor_path: str
    interval: int
    max_runs: int
    max_concurrent: int
    model: str
    extra_instructions: str
    engine: str


def spawn_overflow_instance(
    *,
    repo_root: str,
    agent: str,
    pr: int,
    instance_index: int,
    supervisor_path: str,
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
    child_meta: dict[str, Any] | None = None,
    cross_agent_pr: bool = False,
) -> dict[str, Any] | None:
    """Spawn one extra child for an over-loaded agent.

    Exports ``OWN_PR_DAEMON_AGENT_INSTANCE=<index>`` so the new
    child's state-dir / lock path don't collide with the existing
    one. Returns a supervisor-state child metadata record on success,
    ``None`` on failure. Failures are logged but never raise —
    overflow dispatch is best-effort.
    """
    log_path = _child_log_path(supervisor_path, f"{agent}-instance-{instance_index}")
    child_meta = _overflow_child_meta(child_meta, repo_root=repo_root, agent=agent, pr=pr,
                                      instance_index=instance_index, log_path=log_path, max_concurrent=max_concurrent)
    if cross_agent_pr and not _seed_cross_agent_override(child_meta, agent=agent, pr=pr, instance_index=instance_index):
        return None
    spawn = _OverflowSpawn(
        repo_root=repo_root, supervisor_path=supervisor_path, interval=interval, max_runs=max_runs,
        max_concurrent=max_concurrent, model=model, extra_instructions=extra_instructions, engine=engine,
    )
    return _start_overflow_child(
        child_meta, spawn, agent=agent, pr=pr, instance_index=instance_index, log_path=log_path
    )


def _start_overflow_child(
    child_meta: dict[str, Any], spawn: _OverflowSpawn, *, agent: str, pr: int, instance_index: int, log_path: str
) -> dict[str, Any] | None:
    """Spawn with ``OWN_PR_DAEMON_AGENT_INSTANCE`` set to this slot (restored after); ``None`` on failure."""
    original_instance = os.environ.get("OWN_PR_DAEMON_AGENT_INSTANCE")
    os.environ["OWN_PR_DAEMON_AGENT_INSTANCE"] = str(instance_index)
    try:
        pid, _state_dir, command_text, _agent = _seam().spawn_child_daemon(
            repo_root=spawn.repo_root, agent=agent, refs=[pr], interval=spawn.interval, max_runs=spawn.max_runs,
            max_concurrent=spawn.max_concurrent, model=spawn.model, extra_instructions=spawn.extra_instructions,
            log_path=log_path, all_open=False, engine=spawn.engine,
        )
        child_meta["pid"] = pid
        child_meta["command"] = command_text
        child_meta["spawned_at"] = time.time()
        child_meta.pop("startup_pending", None)
        return child_meta
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError) as exc:
        print(
            f"supervisor: spawn_overflow_instance failed for "
            f"agent={agent} pr={pr} instance={instance_index}: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None
    finally:
        if original_instance is None:
            os.environ.pop("OWN_PR_DAEMON_AGENT_INSTANCE", None)
        else:
            os.environ["OWN_PR_DAEMON_AGENT_INSTANCE"] = original_instance


def _overflow_child_meta(
    child_meta: dict[str, Any] | None,
    *,
    repo_root: str,
    agent: str,
    pr: int,
    instance_index: int,
    log_path: str,
    max_concurrent: int,
) -> dict[str, Any]:
    """A fresh startup-pending record, or ``child_meta`` re-pointed at this PR/slot (same key order as before)."""
    state_dir = _seam()._agent_scoped_state_dir(repo_root, agent, instance_index=instance_index)
    if child_meta is None:
        return {
            "agent": agent, "pid": 0, "refs": [pr], "log_path": log_path, "command": "",
            "spawned_at": time.time(), "instance_index": instance_index, "overflow_pr": pr,
            "startup_pending": True, "state_dir": state_dir, "max_concurrent": max_concurrent,
        }
    child_meta.update({
        "agent": agent, "refs": [pr], "log_path": log_path, "instance_index": instance_index,
        "overflow_pr": pr, "startup_pending": True, "state_dir": state_dir, "max_concurrent": max_concurrent,
    })
    return child_meta


def _seed_cross_agent_override(child_meta: dict[str, Any], *, agent: str, pr: int, instance_index: int) -> bool:
    """Seed the instance's watch_override for a FOREIGN PR; False (reported) means: do not spawn.

    hstack#1123: seed THIS instance's watch_override ONLY when it is covering
    a FOREIGN (no-agent-prefix / other-agent) PR for the coordinator — the
    cross_agent_pr case. The daemon's owner-scoped boundary fails closed for
    branch_owner != agent, and the cover-agent BASELINE override (hstack#636)
    does NOT cover the per-instance state dir, so without this the re-covered
    unowned PR is spawned into an instance that skips it as foreign (cycle-1
    HIGH). For normal SAME-OWNER overflow (cross_agent_pr False) we DO NOT
    seed: the branch already matches the agent, so an override is unnecessary
    AND a latent cross-agent bypass if that PR is later reassigned to another
    agent (cycle-6 HIGH) — leave the boundary failing closed there.
    """
    instance_state_dir = child_meta["state_dir"]
    try:
        os.makedirs(instance_state_dir, exist_ok=True)
        _seam().add_supervisor_watch_override_refs(instance_state_dir, [pr])
    except Exception as exc:  # noqa: BLE001 — seed must succeed or we must not spawn
        # add_supervisor_watch_override_refs acquires a lock, reads the existing
        # override (JSON -> ValueError on a malformed file) and writes it
        # (OSError); the lock may raise other types. ANY failure means the
        # override is not in place, so the owner-scoped child would skip the
        # foreign PR after the baseline already carved it out — recreating
        # the strand. Catch broadly and refuse to spawn (return None) so the
        # exception cannot escape AFTER the dispatcher carved the PR +
        # persisted a pending child; the dispatcher retries cleanly next
        # cycle (hstack#1123 review cycles 2 + 4).
        print(
            f"supervisor: spawn_overflow_instance aborting for agent={agent} "
            f"pr={pr} instance={instance_index}: could not seed watch_override "
            f"in {instance_state_dir} ({type(exc).__name__}: {exc}); refusing "
            f"to start a child that would skip the PR as foreign (hstack#1123).",
            file=sys.stderr,
        )
        return False
    return True


def _sigterm_children(
    children_meta: list[dict[str, Any]], repo_root: str | None, failures: list[str]
) -> list[tuple[int, str | None]]:
    """SIGTERM each child whose cmdline proves it is our daemon loop; return the ones tracked for SIGKILL."""
    tracked_children: list[tuple[int, str | None]] = []
    for child in children_meta:
        child_pid = _coerce_pid(child.get("pid"))
        if child_pid <= 0:
            continue
        expected_state_dir = _expected_child_state_dir(repo_root, child)
        child_matches, detail = _seam()._pid_is_codex_loop_probe(
            child_pid,
            expected_state_dir=expected_state_dir,
        )
        if child_matches is None:
            failures.append(
                f"child pid={child_pid} cmdline inspection failed: {detail}"
            )
            continue
        if child_matches is False:
            # Cmdline mismatch — recycled PID or unrelated process.
            # Same protection the dashboard recogniser uses.
            continue
        tracked_children.append((child_pid, expected_state_dir))
        _send_child_signal(child_pid, signal.SIGTERM, "SIGTERM", failures)
    return tracked_children


def _sigkill_children(tracked_children: list[tuple[int, str | None]], failures: list[str]) -> None:
    """SIGKILL each tracked child still alive after the grace window, re-checking its cmdline first."""
    for child_pid, expected_state_dir in tracked_children:
        if child_pid <= 0 or not _seam()._is_pid_running(child_pid):
            continue
        child_matches, detail = _seam()._pid_is_codex_loop_probe(
            child_pid,
            expected_state_dir=expected_state_dir,
        )
        if child_matches is None:
            failures.append(
                "child pid="
                f"{child_pid} cmdline re-check failed before SIGKILL: {detail}"
            )
            continue
        if child_matches is False:
            # The original daemon exited and the PID was reused while we
            # were waiting out the grace window. Never SIGKILL an unrelated
            # process just because the numeric PID stayed alive.
            continue
        _send_child_signal(child_pid, signal.SIGKILL, "SIGKILL", failures)


def _send_child_signal(child_pid: int, signum: int, name: str, failures: list[str]) -> None:
    """``os.kill``; a vanished pid is fine, any other failure is recorded."""
    try:
        os.kill(child_pid, signum)
    except ProcessLookupError:
        return
    except (PermissionError, OSError) as exc:
        failures.append(
            f"child pid={child_pid} {name} failed: {type(exc).__name__}: {exc}"
        )


def _stop_pending_startup_children(children_meta: list[dict[str, Any]], repo_root: str, failures: list[str]) -> None:
    """Stop children still in startup; a non-stale non-zero stop result is recorded."""
    for child in children_meta:
        if not bool(child.get("startup_pending")):
            continue
        agent = str(child.get("agent") or "")
        instance_index = _child_instance_index(child)
        rc, stdout, stderr = _stop_pending_startup_child(
            repo_root=repo_root,
            child=child,
        )
        if rc == 0 or _child_stop_result_is_stale(rc, stdout, stderr):
            continue
        detail = stderr.strip() or stdout.strip()
        failures.append(
            "child "
            f"{_child_label(agent, instance_index)} pending startup stop "
            f"failed rc={rc}: {detail}"
        )
