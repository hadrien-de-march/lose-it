"""Pure parsing helpers for orphan-GC: env overrides, pid files, ``ps`` cmdlines, start logs.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap). Nothing here probes a
live process, so no orphan-GC monkeypatch seam lives in this module; every name
is re-exported from ``codex_own_pr._orphan_gc``.
"""
from __future__ import annotations

import math
import os
import re
import sys
from pathlib import Path

_CMDLINE_VALUE_BOUNDARY_FLAGS = (
    "--all-open",
    "--bootstrap-file",
    "--engine",
    "--interval",
    "--max-concurrent",
    "--max-runs",
    "--model",
    "--ready-file",
    "--repo-root",
    "--state-dir",
)
_CHILD_START_STATE_DIR_PATTERNS = (
    re.compile(r"Daemon started\s+pid=(\d+)\s+state_dir=([^\r\n]+)"),
    re.compile(r"Added watched PRs to running daemon PID (\d+)\s+state_dir=([^\r\n]+?)\s+refs="),
)


def _positive_finite_seconds_env(name: str, default: float) -> float:
    """Return a safe positive timeout override, falling back when malformed."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (ValueError, OverflowError):
        print(
            f"warning: rejected {name}={raw!r}; using fallback {default}",
            file=sys.stderr,
        )
        return default
    if not math.isfinite(value) or value <= 0:
        print(
            f"warning: rejected {name}={raw!r}; using fallback {default}",
            file=sys.stderr,
        )
        return default
    return value


def _agent_scoped_state_dir(repo_root: str, agent: str) -> Path:
    """Return the daemon state dir for ``agent`` in ``repo_root``.

    Mirrors the supervisor's scoped-state-dir helper so orphan-GC can
    recover the expected state dir from persisted supervisor metadata
    even after the on-disk ``daemon.pid`` has been overwritten by a
    later child in the same slot.
    """
    from codex_own_pr.state import compute_state_dir  # type: ignore[import-untyped]

    prev_agent = os.environ.get("OWN_PR_DAEMON_AGENT")
    prev_scoped = os.environ.get("OWN_PR_DAEMON_AGENT_SCOPED")
    os.environ["OWN_PR_DAEMON_AGENT"] = agent
    os.environ["OWN_PR_DAEMON_AGENT_SCOPED"] = "1"
    try:
        return Path(compute_state_dir(repo_root))
    finally:
        if prev_agent is None:
            os.environ.pop("OWN_PR_DAEMON_AGENT", None)
        else:
            os.environ["OWN_PR_DAEMON_AGENT"] = prev_agent
        if prev_scoped is None:
            os.environ.pop("OWN_PR_DAEMON_AGENT_SCOPED", None)
        else:
            os.environ["OWN_PR_DAEMON_AGENT_SCOPED"] = prev_scoped


def _read_pid_file(pid_file: Path) -> int | None:
    try:
        raw = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    if pid <= 0:
        return None
    return pid


def _state_dir_from_cmdline(cmdline: str) -> Path | None:
    """Parse ``--state-dir`` from a daemon-loop cmdline string."""
    value = _cmdline_flag_value(cmdline, flag="--state-dir")
    return Path(value) if value else None


def _cmdline_matches_flag_value(
    cmdline: str,
    *,
    flag: str,
    expected_value: str,
) -> bool:
    """Return whether raw ``ps`` output carries ``flag`` with ``expected_value``.

    ``ps -o command=`` returns a shell-like string, not argv. If an unquoted
    value is followed by another token, that next token could either be a real
    option or part of a space-containing value. For PID-recycling checks, fail
    closed unless the expected value consumes the end of the observed
    daemon-loop command.
    """
    for pattern in (
        re.compile(rf"(?<!\S){re.escape(flag)}="),
        re.compile(rf"(?<!\S){re.escape(flag)}\s+"),
    ):
        match = pattern.search(cmdline)
        if match is None:
            continue
        value_start = match.end()
        value_end = value_start + len(expected_value)
        if cmdline[value_start:value_end] != expected_value:
            continue
        if value_end == len(cmdline):
            return True
    return False


def _cmdline_flag_value(cmdline: str, *, flag: str) -> str | None:
    """Parse one long-option value from raw ``ps -o command=`` output."""

    def boundary_index(start: int) -> int:
        boundary = len(cmdline)
        for boundary_flag in _CMDLINE_VALUE_BOUNDARY_FLAGS:
            match = re.search(
                rf"(?<!\S){re.escape(boundary_flag)}(?:\s|=|$)",
                cmdline[start:],
            )
            if match is not None:
                boundary = min(boundary, start + match.start())
        return boundary

    inline_pattern = re.compile(rf"(?:^|\s){re.escape(flag)}=")
    inline_match = inline_pattern.search(cmdline)
    if inline_match is not None:
        value = cmdline[inline_match.end() : boundary_index(inline_match.end())]
        return value.strip() or None

    separate_pattern = re.compile(rf"(?:^|\s){re.escape(flag)}\s+")
    separate_match = separate_pattern.search(cmdline)
    if separate_match is None:
        return None
    value = cmdline[separate_match.end() : boundary_index(separate_match.end())]
    return value.strip() or None


def _read_child_start_log(raw_log_path: str, *, child_pid: int) -> str | None:
    """Return the child start log text, ``None`` when absent; other read errors fail loud."""
    log_path = Path(raw_log_path)
    try:
        return log_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(
            "failed to read child start log for state-dir recovery "
            f"pid={child_pid} log_path={raw_log_path!r}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc


def _start_log_state_dirs(raw_log: str, *, child_pid: int) -> set[str]:
    """Return every non-empty ``state_dir`` the start log records for ``child_pid``."""
    matches: set[str] = set()
    for pattern in _CHILD_START_STATE_DIR_PATTERNS:
        for match in pattern.finditer(raw_log):
            if int(match.group(1)) != child_pid:
                continue
            state_dir = match.group(2).strip()
            if state_dir:
                matches.add(state_dir)
    return matches


def _state_dir_from_child_start_log(
    child: dict[str, object],
    *,
    child_pid: int,
) -> Path | None:
    """Recover ``state_dir`` for a legacy child entry from its persisted start log."""
    raw_log_path = child.get("log_path")
    if not isinstance(raw_log_path, str) or not raw_log_path.strip():
        return None
    raw_log = _read_child_start_log(raw_log_path, child_pid=child_pid)
    if raw_log is None:
        return None
    matches = _start_log_state_dirs(raw_log, child_pid=child_pid)
    if not matches:
        return None
    if len(matches) > 1:
        raise RuntimeError(
            "ambiguous child start-log state-dir recovery "
            f"pid={child_pid} log_path={raw_log_path!r} state_dirs={sorted(matches)!r}"
        )
    return Path(next(iter(matches)))


def _child_entry_fields(
    child: dict[str, object] | int,
) -> tuple[int | None, Path | None, str | None]:
    """Return ``(pid, persisted_state_dir, log_path)`` from one supervisor child entry."""
    child_pid: int | None = None
    child_state_dir: Path | None = None
    child_log_path: str | None = None
    if isinstance(child, dict):
        raw_pid = child.get("pid")
        if isinstance(raw_pid, int) and raw_pid > 0:
            child_pid = raw_pid
        raw_state_dir = child.get("state_dir")
        if isinstance(raw_state_dir, str) and raw_state_dir.strip():
            child_state_dir = Path(raw_state_dir)
        raw_log_path = child.get("log_path")
        if isinstance(raw_log_path, str) and raw_log_path.strip():
            child_log_path = raw_log_path
    elif isinstance(child, int) and child > 0:
        child_pid = child
    return child_pid, child_state_dir, child_log_path
