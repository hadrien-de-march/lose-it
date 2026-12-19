"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from types import ModuleType
from typing import Any

from codex_own_pr._daemon_watchset import OWNER_SCOPED_ALL_OPEN_ENV_VAR
from codex_own_pr._sup_core import (
    _CHILD_STOP_WAIT_SECONDS,
    _append_child_start_log,
    _child_start_timeout_seconds,
    _coerce_instance_index,
)
from codex_own_pr._sup_owners import (
    _capture_overflow_state_entry,
    _reserve_planned_overflow_states,
    _roll_back_failed_prime,
)
from codex_own_pr.state import (
    _AGENT_SCOPE_ENV_VAR,
    STATE_DIR_OVERRIDE_ENV_VAR,
    write_excluded_watch_refs,
    write_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _prime_initial_overflow_baseline_state(
    *,
    repo_root: str,
    agent: str,
    baseline_refs: list[int],
    overflow_refs: list[int],
    overflow_assignments: list[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Pre-seed baseline and planned overflow state before startup.

    For an initial ``--all-open`` supervisor start, the baseline child
    must launch with the same exclusions that the later overflow loop
    will enforce, or its first poll can grab overflow-designated PRs
    before those exclusions exist on disk. Priming the planned
    overflow state-dirs with their reserved PRs makes those exclusions
    recoverable across a restart before the first overflow pass runs.
    """
    state_dir = _seam()._agent_scoped_state_dir(repo_root, agent)
    overflow_state_rollbacks: list[dict[str, Any]] = []
    rollback = _capture_overflow_state_entry(state_dir)
    rollback.update(
        {
            "agent": agent,
            "overflow_state_rollbacks": overflow_state_rollbacks,
        }
    )
    try:
        write_watch_refs(state_dir, list(baseline_refs))
        write_excluded_watch_refs(
            state_dir,
            sorted(set(rollback["excluded_refs"]) | set(overflow_refs)),
        )
        _reserve_planned_overflow_states(repo_root, agent, overflow_assignments or [], overflow_state_rollbacks)
    except (OSError, TypeError, ValueError) as exc:
        _roll_back_failed_prime(rollback, agent=agent, cause=exc)
        raise
    return rollback


def spawn_child_daemon(
    *,
    repo_root: str,
    agent: str,
    refs: list[int],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    log_path: str,
    all_open: bool,
    engine: str = "codex",
) -> tuple[int, str, str, str]:
    """Fork a single-agent child daemon for ``agent``.

    Returns ``(daemon_pid, actual_state_dir, command_text, env_summary)``
    for tracking. The child re-execs ``python3 -m codex_own_pr daemon
    start …`` with
    ``OWN_PR_DAEMON_AGENT_SCOPED=1`` + ``OWN_PR_DAEMON_AGENT=<agent>``
    so its state-dir and lock path are agent-scoped (see
    ``state.compute_state_dir`` for the contract).
    """
    cmd = _child_start_command(
        refs=refs, interval=interval, max_runs=max_runs, max_concurrent=max_concurrent, model=model,
        extra_instructions=extra_instructions, all_open=all_open, engine=engine,
    )
    env = _child_start_env(repo_root, agent)
    command_text = " ".join(cmd)
    output, returncode = _run_child_start(cmd, env, repo_root=repo_root, agent=agent, log_path=log_path)
    if returncode != 0:
        raise RuntimeError(
            "child daemon start failed for "
            f"agent={agent}; rc={returncode}; command={command_text!r}; "
            f"output={output.strip()!r}"
        )
    pid, state_dir = _parse_child_start_output(output, agent=agent, command_text=command_text)
    return pid, state_dir, command_text, agent


def _child_start_command(
    *,
    refs: list[int],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    all_open: bool,
    engine: str,
) -> list[str]:
    """``python3 -m codex_own_pr daemon start …`` for one owner-scoped child."""
    cmd = [sys.executable, "-m", "codex_own_pr", "daemon", "start", "--interval", str(interval),
           "--max-runs", str(max_runs), "--max-concurrent", str(max_concurrent)]
    if model:
        cmd.extend(["--model", model])
    # Forward the engine choice to each spawned child daemon so
    # ``daemon start --multi-agent --engine claude`` actually starts
    # claude-driven children — without this the supervisor passes no
    # ``--engine`` flag and every child silently defaults to codex
    # (#450 review MEDIUM).
    if engine and engine != "codex":
        cmd.extend(["--engine", engine])
    if all_open:
        cmd.append("--all-open")
    # hstack#1051: the supervisor partitions the open-PR set by branch-owner
    # agent, so every child is owner-scoped. ``cmd_daemon_start`` now strips
    # an INHERITED ``OWN_PR_DAEMON_OWNER_SCOPED_ALL_OPEN`` (so a manual
    # ``start --all-open`` is universal); the env is therefore no longer a
    # trusted owner-scope signal. Pass the flag EXPLICITLY so the child stays
    # owner-scoped to its assigned agent regardless of env hygiene.
    cmd.append("--owner-scoped")
    for ref in refs:
        cmd.append(str(ref))
    if extra_instructions:
        cmd.append("--")
        cmd.append(extra_instructions)
    return cmd


def _child_start_env(repo_root: str, agent: str) -> dict[str, str]:
    """The child's environment: agent-scoped identity, state dir and owner scope, marked supervised."""
    env = os.environ.copy()
    env["OWN_PR_DAEMON_AGENT"] = agent
    env[_AGENT_SCOPE_ENV_VAR] = "1"
    env[STATE_DIR_OVERRIDE_ENV_VAR] = _seam()._agent_scoped_state_dir(
        repo_root,
        agent,
        instance_index=_coerce_instance_index(
            env.get("OWN_PR_DAEMON_AGENT_INSTANCE")
        ),
    )
    env[OWNER_SCOPED_ALL_OPEN_ENV_VAR] = "1"
    # The single-agent start path's identity-mismatch probe is now
    # redundant under the supervisor (we already grouped by owner)
    # and would otherwise fire a misleading stderr warning if the
    # supervisor started a child for an agent whose only PRs are
    # follow-up branches whose live state shifts mid-spawn. Suppress
    # it via a dedicated env var read by ``cmd_daemon_start``.
    env["OWN_PR_DAEMON_SUPERVISED"] = "1"
    # Children also need to skip the dedicated-worktree re-exec
    # bootstrap when they're launched from the supervisor's already-
    # claimed worktree — but that bootstrap is already idempotent and
    # the per-agent claim isolation it provides is exactly what we
    # want. We let it run; ``OWN_PR_DAEMON_AGENT`` resolves to the
    # supervisor-supplied slug and ``worktree-claim`` allocates a
    # slot in the right pool.
    return env


def _run_child_start(
    cmd: list[str], env: dict[str, str], *, repo_root: str, agent: str, log_path: str
) -> tuple[str, int]:
    """Run ``daemon start`` within its timeout and log its output; a timeout is a ``RuntimeError``."""
    command_text = " ".join(cmd)
    start_timeout_seconds = _child_start_timeout_seconds(env)
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=repo_root,
            env=env,
            text=True,
            check=False,
            timeout=start_timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        output = exc.stdout if isinstance(exc.stdout, str) else ""
        _log_child_start(log_path, command_text, output, agent=agent, after=" after timeout")
        raise RuntimeError(
            "child daemon start timed out after "
            f"{start_timeout_seconds:g}s for agent={agent}; command={command_text!r}; "
            "ready_wait_env="
            f"{env.get('OWN_PR_DAEMON_READY_WAIT_SECONDS', '30')!r}; "
            f"partial_output={output.strip()!r}"
        ) from exc
    output = result.stdout or ""
    _log_child_start(log_path, command_text, output, agent=agent, after="")
    return output, result.returncode


def _log_child_start(log_path: str, command_text: str, output: str, *, agent: str, after: str) -> None:
    """Append to the child start log; a failed append is reported on stderr, never raised."""
    log_error = _append_child_start_log(log_path, command_text, output)
    if log_error:
        print(
            f"supervisor: could not append child start log{after} "
            f"for agent={agent}; log_path={log_path!r}; error={log_error}",
            file=sys.stderr,
        )


def _parse_child_start_output(output: str, *, agent: str, command_text: str) -> tuple[int, str]:
    """The started daemon's pid and actual state dir; either missing is a ``RuntimeError``."""
    pid = _seam()._parse_daemon_start_pid(output)
    if pid is None:
        raise RuntimeError(
            "child daemon start succeeded but did not report a daemon PID for "
            f"agent={agent}; command={command_text!r}; output={output.strip()!r}"
        )
    state_dir = _seam()._parse_daemon_start_state_dir(output)
    if state_dir is None:
        raise RuntimeError(
            "child daemon start succeeded but did not report its actual state dir for "
            f"agent={agent}; command={command_text!r}; output={output.strip()!r}"
        )
    return pid, state_dir


def _child_subprocess_env_for_agent(
    repo_root: str,
    agent: str,
    *,
    instance_index: int | None = None,
) -> dict[str, str]:
    """Return an env-dict snapshot used to query a child's status."""
    env = os.environ.copy()
    env["OWN_PR_DAEMON_AGENT"] = agent
    env[_AGENT_SCOPE_ENV_VAR] = "1"
    env["OWN_PR_DAEMON_SUPERVISED"] = "1"
    env[STATE_DIR_OVERRIDE_ENV_VAR] = _seam()._agent_scoped_state_dir(
        repo_root,
        agent,
        instance_index=instance_index,
    )
    if instance_index is None:
        env.pop("OWN_PR_DAEMON_AGENT_INSTANCE", None)
    else:
        env["OWN_PR_DAEMON_AGENT_INSTANCE"] = str(instance_index)
    return env


def query_child_status(
    *,
    repo_root: str,
    agent: str,
    instance_index: int | None = None,
) -> tuple[int, str, str]:
    """Run ``daemon status`` against a specific child.

    Returns ``(returncode, stdout, stderr)``. The supervisor uses
    this to aggregate per-child status into a unified report. Each
    invocation is a fresh subprocess with the child's agent-scoped
    env set so ``compute_state_dir`` lands on the right directory.
    """
    cmd = [sys.executable, "-m", "codex_own_pr", "daemon", "status"]
    env = _child_subprocess_env_for_agent(
        repo_root,
        agent,
        instance_index=instance_index,
    )
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    return result.returncode, result.stdout, result.stderr


def stop_child_daemon(
    *,
    repo_root: str,
    agent: str,
    instance_index: int | None = None,
) -> tuple[int, str, str]:
    """Run ``daemon stop`` against a specific child agent.

    Returns ``(returncode, stdout, stderr)``. We invoke the existing
    single-agent stop path (which itself takes care of stopping any
    in-flight child runtime), so the supervisor never reaches into
    the child's state files directly.
    """
    cmd = [sys.executable, "-m", "codex_own_pr", "daemon", "stop"]
    env = _child_subprocess_env_for_agent(
        repo_root,
        agent,
        instance_index=instance_index,
    )
    result = subprocess.run(
        cmd,
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=_CHILD_STOP_WAIT_SECONDS,
    )
    return result.returncode, result.stdout, result.stderr


def _child_stop_result_is_stale(rc: int, stdout: str, stderr: str) -> bool:
    if rc == 0:
        return False
    detail = f"{stdout}\n{stderr}"
    stale_markers = (
        "No daemon PID file found",
        "No running daemon found",
    )
    return any(marker in detail for marker in stale_markers)
