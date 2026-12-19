"""Runtime-state file helpers and child-runtime integrity probes.

Extracted from ``child.py`` as part of the bulk-shorten sweep. Behavior
is byte-identical to the prior in-line implementation; only the file
location changed. Public re-exports live on ``codex_own_pr.child``.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from codex_own_pr._child_runtime_state import (  # noqa: F401 — re-exported
    _claim_release_env,
    _clear_runtime_files,
    _existing_dir_or_fallback,
    _parse_runtime_pid_tokens,
    _read_pid_pgid_files,
    _read_runtime_state_value,
    _reassign_pr_writer_lease_to_pid,
    _release_claimed_worktree,
    _release_pr_writer_lease,
    _report_release_failure,
    _runtime_dir,
    _runtime_exit_path,
    _runtime_pid_path,
    _runtime_state_path,
    _writer_lease_record,
)
from codex_own_pr.state import (
    daemon_env_namespace,
    runtime_token_prefix,
)


class ChildRuntimeIntegrityError(RuntimeError):
    """Raised when persisted child runtime ownership cannot be verified."""


@dataclass
class ChildRuntimeStatus:
    """Scheduler-visible snapshot of a persisted active child runtime."""

    pr_number: int
    pid: int
    pgid: int | None
    phase: str
    reason: str
    worktree_path: str = ""
    claimed_slot: str = ""
    launch_head_oid: str = ""
    current_head_oid: str = ""
    stage_file: str = ""
    last_stage: str = ""
    last_stage_at: str = ""
    last_output_at: str = ""
    runtime_seconds: int = 0
    idle_seconds: int = 0
    worktree_dirty: str = "unknown"


def _runtime_token(env_var_prefix: str = "") -> str:
    return f"{runtime_token_prefix(env_var_prefix)}-{uuid.uuid4().hex}"


def _runtime_token_env_var(env_var_prefix: str) -> str:
    """Return the env var name used to tag a running own-pr child."""
    return f"{daemon_env_namespace(env_var_prefix)}_OWN_PR_RUNTIME_TOKEN"


def _read_runtime_pid_pgid(runtime_dir: str) -> tuple[int | None, int | None]:
    """Read persisted child runtime metadata from new or legacy files."""
    return _read_pid_pgid_files(
        _runtime_pid_path(runtime_dir),
        os.path.join(runtime_dir, "active-child.meta"),
        _runtime_state_path(runtime_dir),
        pid_keys=frozenset({"pid", "active_child_pid"}),
        pgid_keys=frozenset({"pgid", "active_child_pgid"}),
    )


def _read_runtime_token(runtime_dir: str) -> str:
    return _read_runtime_state_value(runtime_dir, "runtime_token")


def _read_runtime_env_var_prefix(runtime_dir: str) -> str:
    return _read_runtime_state_value(runtime_dir, "env_var_prefix")


def _read_runtime_started_at(runtime_dir: str) -> float:
    raw_value = _read_runtime_state_value(runtime_dir, "started_at")
    if not raw_value:
        return 0.0
    state_path = os.path.join(runtime_dir, "started_at")
    try:
        return float(raw_value)
    except ValueError as exc:
        raise ChildRuntimeIntegrityError(
            "Invalid persisted runtime started_at value in "
            f"{state_path}: {raw_value!r}"
        ) from exc


def _format_timestamp(epoch_seconds: float) -> str:
    if epoch_seconds <= 0:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch_seconds))


def _last_stage_entry(runtime_dir: str, log_path: str) -> tuple[str, str]:
    stage_path = _read_runtime_state_value(runtime_dir, "stage_file")
    candidates = [stage_path] if stage_path else []
    if log_path:
        candidates.append(log_path)

    pattern = re.compile(
        r"^\[(?P<timestamp>[^\]]+)\]\s+stage=(?P<stage>[A-Za-z0-9_.-]+)\b"
    )

    for path in candidates:
        if not path:
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except FileNotFoundError:
            continue
        for raw_line in reversed(lines):
            match = pattern.match(raw_line.strip())
            if match is None:
                continue
            return match.group("stage"), match.group("timestamp")
    return "", ""


def _worktree_dirty_state(worktree_path: str) -> str:
    if not worktree_path or not os.path.isdir(worktree_path):
        return "unknown"
    try:
        result = subprocess.run(
            ["git", "-C", worktree_path, "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (FileNotFoundError, OSError) as exc:
        return f"unknown ({exc})"
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        if detail:
            return f"unknown ({detail})"
        return f"unknown (git status exited {result.returncode})"
    meaningful = [
        line
        for line in result.stdout.splitlines()
        if line.strip() and line.strip() != "?? .hstack-session-token"
    ]
    return "yes" if meaningful else "no"


def _pid_matches_runtime_token(
    runtime_dir: str, pid: int, *, pr_number: int | None = None
) -> bool:
    if not _pid_exists(pid):
        return False
    runtime_token = _read_runtime_token(runtime_dir)
    if not runtime_token:
        return False
    if os.environ.get("OWN_PR_DAEMON_SKIP_PID_COMMAND_CHECK") == "1":
        return True
    process_command = _process_command_with_env(pid)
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


def _pid_matches_legacy_runtime_command(
    pid: int, *, pr_number: int | None = None
) -> bool:
    if not _pid_exists(pid):
        return False
    if os.environ.get("OWN_PR_DAEMON_SKIP_PID_COMMAND_CHECK") == "1":
        return True
    process_command = _process_command(pid)
    if not process_command:
        raise ChildRuntimeIntegrityError(
            "Unable to inspect legacy own-pr child runtime command for "
            f"pr={pr_number if pr_number is not None else 'unknown'} pid={pid}; "
            "cannot verify whether the tokenless persisted runtime still "
            "belongs to this own-pr child."
        )

    pr_text = str(pr_number) if pr_number is not None else ""
    has_pr_claim_marker = bool(
        pr_text
        and re.search(rf"[A-Z0-9_]+_CLAIM_TOKEN=[a-z0-9-]+-{re.escape(pr_text)}-", process_command)
    )
    has_own_pr_marker = "codex-own-pr.sh" in process_command or "codex_own_pr run" in process_command
    has_pr_token = bool(pr_text and re.search(rf"(^|[^0-9]){re.escape(pr_text)}([^0-9]|$)", process_command))
    return has_pr_claim_marker or (has_own_pr_marker and has_pr_token)


def _process_command(pid: int) -> str:
    try:
        return subprocess.check_output(
            ["ps", "-ww", "-p", str(pid), "-o", "command="],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return ""


def _process_command_with_env(pid: int) -> str:
    commands = (
        ["ps", "eww", "-p", str(pid), "-o", "command="],
        ["ps", "eww", "-p", str(pid)],
    )
    for command in commands:
        try:
            output = subprocess.check_output(
                command,
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (FileNotFoundError, subprocess.CalledProcessError):
            continue
        if not output:
            continue
        if command[-2:] == ["-o", "command="]:
            return output
        lines = [line.strip() for line in output.splitlines() if line.strip()]
        if not lines:
            continue
        candidate = lines[-1]
        normalized = re.sub(r"^\d+\s+\S+\s+\S+\s+\S+\s+", "", candidate)
        if normalized != candidate:
            return normalized
        return candidate
    return ""


def _pid_exists(pid: int) -> bool:
    """Check if a PID exists (even if not our child)."""
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def list_child_runtime_prs(state_dir: str) -> list[int]:
    """Return PRs with persisted child runtime records that still look live.

    Retained ``children/pr-*`` log directories are historical evidence, not
    active children. A PR counts here only when it has active runtime files and
    the recorded PID still appears to belong to that tokened runtime. If the
    process exists but ownership cannot be inspected, keep the PR in the active
    set as the fail-safe choice for shutdown/lease-protection callers.
    """
    child_root = Path(state_dir) / "children"
    if not child_root.is_dir():
        return []
    pr_numbers: list[int] = []
    for child_dir in child_root.iterdir():
        if not child_dir.is_dir() or not child_dir.name.startswith("pr-"):
            continue
        try:
            pr_number = int(child_dir.name[3:])
        except ValueError:
            continue
        if _runtime_record_looks_live(str(child_dir), pr_number):
            pr_numbers.append(pr_number)
    return sorted(pr_numbers)


def _runtime_record_looks_live(runtime_dir: str, pr_number: int) -> bool:
    """True when the runtime files exist and the recorded PID still appears to be this child.

    An ownership check that cannot inspect the process counts as live: the
    fail-safe answer for the shutdown/lease-protection callers.
    """
    if not os.path.isfile(_runtime_pid_path(runtime_dir)):
        return False
    if not os.path.isfile(_runtime_state_path(runtime_dir)):
        return False
    pid, _pgid = _read_runtime_pid_pgid(runtime_dir)
    if pid is None:
        return False
    if not _read_runtime_token(runtime_dir):
        return _pid_exists(pid)
    try:
        return _pid_matches_runtime_token(runtime_dir, pid, pr_number=pr_number)
    except ChildRuntimeIntegrityError:
        return True


def stop_legacy_child_runtime(state_dir: str, grace_seconds: int = 10) -> None:
    """Terminate the old top-level ``active-child.*`` runtime files, if present."""
    pid_path = os.path.join(state_dir, "active-child.pid")
    meta_path = os.path.join(state_dir, "active-child.meta")
    state_path = os.path.join(state_dir, "active-child.state")

    pid, pgid = _read_pid_pgid_files(
        pid_path,
        meta_path,
        state_path,
        pid_keys=frozenset({"active_child_pid"}),
        pgid_keys=frozenset({"active_child_pgid"}),
    )

    if pid is not None or pgid is not None:
        target_pgid = pgid if pgid is not None else pid
        if target_pgid is not None:
            _terminate_legacy_group(target_pgid, pid, grace_seconds)

    for path in (pid_path, meta_path, state_path, os.path.join(state_dir, "exit.code")):
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _terminate_legacy_group(target_pgid: int, pid: int | None, grace_seconds: int) -> None:
    """SIGTERM the group, wait up to ``grace_seconds`` for ``pid``, then SIGKILL the group if it is still there."""
    try:
        os.killpg(target_pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass

    deadline = time.time() + grace_seconds
    while pid is not None and time.time() < deadline:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            break
        time.sleep(0.1)

    if pid is not None:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            pass
        else:
            try:
                os.killpg(target_pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
