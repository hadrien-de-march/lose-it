"""Split out of child to keep both under the size cap (#1489); child re-exports these names."""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from types import ModuleType

from codex_own_pr import _child_runtime as _runtime_module  # noqa: F401
from codex_own_pr import _child_salvage as _salvage_module  # noqa: F401
from codex_own_pr import _child_timeouts as _timeouts_module  # noqa: F401
from codex_own_pr._child_claim import (
    _claim_agent,  # noqa: F401 - preserved monkeypatch seam
    _claim_agent_for_pr,
    _configured_agents_for_repo,  # noqa: F401 - preserved monkeypatch seam
    _normalize_agent_slug,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr._child_runtime import (
    ChildRuntimeIntegrityError,
    ChildRuntimeStatus,
    _clear_runtime_files,
    _format_timestamp,
    _last_stage_entry,
    _parse_runtime_pid_tokens,  # noqa: F401 - preserved monkeypatch seam
    _read_runtime_env_var_prefix,
    _read_runtime_pid_pgid,
    _read_runtime_started_at,
    _read_runtime_state_value,
    _release_claimed_worktree,  # noqa: F401 - preserved monkeypatch seam
    _runtime_dir,
    _runtime_exit_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_pid_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_state_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_token,
    _runtime_token_env_var,
    _worktree_dirty_state,
)
from codex_own_pr._child_timeouts import (
    ChildProcess,
    _extract_exit_code,  # noqa: F401 - preserved monkeypatch seam
    _make_outcome,  # noqa: F401 - preserved monkeypatch seam
    _wait_exit_code,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr.state import (
    daemon_env_namespace,
    repo_env_prefix_for_repo,
    repo_env_var_name,
)

logger = logging.getLogger("codex_own_pr.child")


def _seam() -> ModuleType:
    """``codex_own_pr.child``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.child")


def _build_shell_command(
    pr_number: int,
    repo_root: str,
    extra_instructions: str = "",
) -> str:
    """Build the child shell script through the child-module seams.

    Tests patch ``codex_own_pr.child._shared_repo_root`` directly; keep
    that monkeypatch boundary intact after extracting the shell builder.
    """
    return _salvage_module._build_shell_command(
        pr_number,
        repo_root,
        extra_instructions,
        claim_agent_for_pr=_claim_agent_for_pr,
        shared_repo_root_resolver=_seam()._shared_repo_root,
    )


def _pid_matches_runtime_token(
    runtime_dir: str, pid: int, *, pr_number: int | None = None
) -> bool:
    """Verify token ownership through child-module seams."""
    if not _seam()._pid_exists(pid):
        return False
    runtime_token = _seam()._read_runtime_token(runtime_dir)
    if not runtime_token:
        return False
    if os.environ.get("OWN_PR_DAEMON_SKIP_PID_COMMAND_CHECK") == "1":
        return True
    process_command = _seam()._process_command_with_env(pid)
    if not process_command:
        raise ChildRuntimeIntegrityError(
            "Unable to inspect own-pr child runtime environment for "
            f"pr={pr_number if pr_number is not None else 'unknown'} "
            f"pid={pid} runtime_dir={runtime_dir}; cannot verify whether the "
            "persisted runtime still belongs to this own-pr child."
        )
    env_var_prefix = _read_runtime_env_var_prefix(runtime_dir)
    runtime_token_var = _runtime_token_env_var(env_var_prefix)
    return f"{runtime_token_var}={runtime_token}" in process_command


def launch_child(
    pr_number: int, repo_root: str, state_dir: str, extra_instructions: str = "", codex_model: str = "", *,
    launch_head_oid: str = "", engine: str = "codex", writer_lease_token: str = "",
    _override_cmd: Sequence[str] | None = None,
) -> ChildProcess:
    """Launch a child process for a PR.

    When _override_cmd is provided, it replaces the default shell command.
    This is intended for testing only.
    """
    # Probe-and-refuse (#451 round-3 USER DECISION option B,
    # relocated per round-4 review MEDIUM): the engine probe used to
    # run here, but ``repo_root`` at ``launch_child`` time is the
    # daemon's own checkout (typically the up-to-date shared
    # ``<PREFIX>_REPO``), NOT the per-PR worktree the spawned shell
    # will eventually claim via ``worktree-claim.sh``. With a fresh
    # shared checkout and a stale claimed ``.bak``, the probe here
    # would falsely PASS while the actual run silently fell through
    # to codex — exactly the failure this PR is meant to stop. The
    # probe now lives in the spawned shell command, AFTER
    # ``WORKTREE_PATH`` is claimed (see
    # ``_child_salvage._build_shell_command``), and in
    # ``cli._cmd_run`` / ``cli._cmd_batch`` for the manual-run path.
    child_dir = _fresh_runtime_dir(state_dir, pr_number)
    log_path = os.path.join(child_dir, "child.log")
    env_var_prefix = repo_env_prefix_for_repo(repo_root)
    runtime_token = _runtime_token(env_var_prefix)
    state_path = os.path.join(child_dir, "active-child.state")
    stage_path = os.path.join(child_dir, "child.stage.log")
    env = _child_env(repo_root, env_var_prefix, runtime_token, state_path, stage_path, codex_model=codex_model,
                     engine=engine, writer_lease_token=writer_lease_token, pr_number=pr_number)
    now = time.time()
    _write_launch_state(state_path, pr_number=pr_number, runtime_token=runtime_token, env_var_prefix=env_var_prefix,
                        launch_head_oid=launch_head_oid, writer_lease_token=writer_lease_token,
                        repo_root=repo_root, stage_path=stage_path, now=now)

    def build_cmd() -> Sequence[str]:
        if _override_cmd is not None:
            return list(_override_cmd)
        return ["bash", "-c", _seam()._build_shell_command(pr_number, repo_root, extra_instructions)]

    proc = _spawn_logged(build_cmd, log_path, env)
    pgid = _record_child_pids(child_dir, state_path, proc.pid)
    return ChildProcess(
        pr_number=pr_number, pid=proc.pid, pgid=pgid, log_path=log_path, runtime_dir=child_dir, started_at=now,
        last_log_size=0, last_activity_at=now, launch_head_oid=launch_head_oid,
        writer_lease_token=writer_lease_token, writer_lease_repo_root=repo_root,
    )


def _fresh_runtime_dir(state_dir: str, pr_number: int) -> str:
    """The PR's child runtime dir, created, with any previous runtime files (and writer lease) released."""
    child_dir = _runtime_dir(state_dir, pr_number)
    os.makedirs(child_dir, exist_ok=True)
    _clear_runtime_files(child_dir, release_writer_lease=True)
    return child_dir


def _write_launch_state(
    state_path: str, *, pr_number: int, runtime_token: str, env_var_prefix: str, launch_head_oid: str,
    writer_lease_token: str, repo_root: str, stage_path: str, now: float,
) -> None:
    with open(state_path, "w") as f:
        f.write(
            f"pr_number={pr_number}\n"
            f"runtime_token={runtime_token}\n"
            f"env_var_prefix={env_var_prefix}\n"
            f"launch_head_oid={launch_head_oid}\n"
            f"writer_lease_token={writer_lease_token}\n"
            f"writer_lease_pr={pr_number}\n"
            f"writer_lease_repo_root={repo_root}\n"
            f"stage_file={stage_path}\n"
            f"started_at={now:.6f}\n"
        )


def _child_env(
    repo_root: str, env_var_prefix: str, runtime_token: str, state_path: str, stage_path: str, *,
    codex_model: str, engine: str, writer_lease_token: str, pr_number: int,
) -> dict[str, str]:
    runtime_token_var = _runtime_token_env_var(env_var_prefix)
    runtime_state_var = f"{daemon_env_namespace(env_var_prefix)}_RUNTIME_STATE_PATH"
    own_pr_stage_file_var = repo_env_var_name(repo_root, "OWN_PR_STAGE_FILE")
    return {
        **os.environ,
        **(
            {"CODEX_OWN_PR_MODEL": codex_model}
            if codex_model
            else {}
        ),
        # Always set the env var to the resolved engine
        # (including ``codex``) so an ``os.environ`` that
        # already carries ``OWN_PR_DAEMON_ENGINE=claude``
        # cannot silently override a daemon whose persisted
        # ``DaemonConfig.engine`` is ``codex`` — without
        # this the child runtime drifts from
        # ``daemon status`` (#450 round-2 review MEDIUM).
        "OWN_PR_DAEMON_ENGINE": engine or "codex",
        "HSTACK_PR_WRITER_LEASE_TOKEN": writer_lease_token,
        "HSTACK_PR_WRITER_LEASE_PR": str(pr_number),
        "HSTACK_PR_WRITER_LEASE_REPO": repo_root,
        runtime_token_var: runtime_token,
        runtime_state_var: state_path,
        own_pr_stage_file_var: stage_path,
    }


def _spawn_logged(
    build_cmd: Callable[[], Sequence[str]], log_path: str, env: dict[str, str]
) -> subprocess.Popen[bytes]:
    """Open (truncate) ``log_path``, then build and start the command in its own session logging there."""
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        return subprocess.Popen(
            build_cmd(),
            stdout=log_fd,
            stderr=log_fd,
            start_new_session=True,
            env=env,
        )
    finally:
        os.close(log_fd)


def _record_child_pids(child_dir: str, state_path: str, pid: int) -> int:
    """Persist the child's pid and process group (pid file, meta file, state file); the pgid."""
    pgid = os.getpgid(pid)
    pid_path = os.path.join(child_dir, "active-child.pid")
    meta_path = os.path.join(child_dir, "active-child.meta")
    with open(pid_path, "w") as f:
        f.write(f"{pid}\n")
    with open(meta_path, "w") as f:
        f.write(f"{pgid}\n")
    with open(state_path, "a") as f:
        f.write(
            f"pid={pid}\n"
            f"pgid={pgid}\n"
        )
    return pgid


@contextlib.contextmanager
def _runtime_seams() -> Iterator[None]:
    """Point the runtime module's process probes at THIS module's (patchable) ones for the block."""
    original_pid_exists = _runtime_module._pid_exists
    original_process_command = _runtime_module._process_command
    original_process_command_with_env = _runtime_module._process_command_with_env
    _runtime_module._pid_exists = _seam()._pid_exists
    _runtime_module._process_command = _seam()._process_command
    _runtime_module._process_command_with_env = _seam()._process_command_with_env
    try:
        yield
    finally:
        _runtime_module._pid_exists = original_pid_exists
        _runtime_module._process_command = original_process_command
        _runtime_module._process_command_with_env = original_process_command_with_env


def has_active_child_runtime_for_pr(state_dir: str, pr_number: int) -> bool:
    """Return True when persisted child runtime still points at a live process.

    Stale runtime files are cleared so a replacement daemon can relaunch safely.
    """
    runtime_dir = _runtime_dir(state_dir, pr_number)
    pid, _pgid = _read_runtime_pid_pgid(runtime_dir)
    if pid is None:
        return False
    with _runtime_seams():
        if not _seam()._read_runtime_token(runtime_dir):
            if _seam()._pid_exists(pid):
                raise ChildRuntimeIntegrityError(
                    "Persisted own-pr child runtime for "
                    f"pr={pr_number} runtime_dir={runtime_dir} predates "
                    "runtime_token tracking; refusing to trust a tokenless "
                    "runtime record against PID reuse."
                )
            _clear_runtime_files(runtime_dir, release_writer_lease=True)
            return False

        try:
            if _seam()._pid_matches_runtime_token(runtime_dir, pid, pr_number=pr_number):
                return True
        except ChildRuntimeIntegrityError as exc:
            print(
                f"{exc} Treating the runtime as active so the daemon will not "
                f"launch a second child for pr={pr_number}.",
                file=sys.stderr,
            )
            return True

        _clear_runtime_files(runtime_dir, release_writer_lease=True)
        return False


def inspect_child_runtime_for_pr(
    state_dir: str, pr_number: int, *, idle_timeout: int, current_head_oid: str = ""
) -> ChildRuntimeStatus | None:
    """Return a status snapshot for a live persisted child runtime."""
    runtime_dir = _runtime_dir(state_dir, pr_number)
    pid, pgid = _read_runtime_pid_pgid(runtime_dir)
    if pid is None:
        return None
    if not _seam().has_active_child_runtime_for_pr(state_dir, pr_number):
        return None

    worktree_path = _read_runtime_state_value(runtime_dir, "worktree_path")
    claimed_slot = _read_runtime_state_value(runtime_dir, "claimed_slot")
    launch_head_oid = _read_runtime_state_value(runtime_dir, "launch_head_oid")
    stage_file = _read_runtime_state_value(runtime_dir, "stage_file")
    log_path = os.path.join(runtime_dir, "child.log")
    started_at = _read_runtime_started_at(runtime_dir)
    now = time.time()

    last_output_epoch = _last_output_epoch((stage_file, log_path), started_at)
    idle_seconds = max(0, int(now - last_output_epoch)) if last_output_epoch > 0 else 0
    runtime_seconds = max(0, int(now - started_at)) if started_at > 0 else 0
    last_stage, last_stage_at = _last_stage_entry(runtime_dir, log_path)

    reason = _runtime_reason(current_head_oid, launch_head_oid, idle_timeout=idle_timeout, idle_seconds=idle_seconds)
    return ChildRuntimeStatus(
        pr_number=pr_number, pid=pid, pgid=pgid, phase="running", reason=reason, worktree_path=worktree_path,
        claimed_slot=claimed_slot, launch_head_oid=launch_head_oid, current_head_oid=current_head_oid,
        stage_file=stage_file, last_stage=last_stage, last_stage_at=last_stage_at,
        last_output_at=_format_timestamp(last_output_epoch), runtime_seconds=runtime_seconds,
        idle_seconds=idle_seconds, worktree_dirty=_worktree_dirty_state(worktree_path),
    )


def _runtime_reason(current_head_oid: str, launch_head_oid: str, *, idle_timeout: int, idle_seconds: int) -> str:
    if current_head_oid and launch_head_oid and current_head_oid != launch_head_oid:
        return "superseded_by_head_change"
    if idle_timeout > 0 and idle_seconds >= idle_timeout:
        return "idle_too_long"
    return "progressing"


def _last_output_epoch(paths: tuple[str, str], started_at: float) -> float:
    """Newest mtime of the stage file / child log; the start time when neither exists yet."""
    last_output_epoch = 0.0
    for path in paths:
        if not path:
            continue
        try:
            last_output_epoch = max(last_output_epoch, os.path.getmtime(path))
        except OSError:
            continue
    if last_output_epoch <= 0 and started_at > 0:
        last_output_epoch = started_at
    return last_output_epoch


def _escalate_to_sigkill(pid: int, target_pgid: int) -> tuple[bool, bool]:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True, False
    except PermissionError:
        return False, False
    try:
        os.killpg(target_pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True, False
    except PermissionError:
        return False, False
    for _ in range(20):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True, True
        except PermissionError:
            break
        time.sleep(0.05)
    return False, True
