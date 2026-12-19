"""Child process lifecycle management for the codex own-pr daemon.

Handles launching Codex sessions in process groups, monitoring them for
idle/runtime timeouts, and reaping them cleanly.

Implementation is split across focused submodules under
``codex_own_pr._child_*`` for readability; the public surface
(re-exported below) is unchanged so downstream callers and the existing
test fixtures continue to import from ``codex_own_pr.child`` directly.

Consumer functions that the test suite monkey-patches via the helpers
they call (``_pid_exists``, ``_pid_matches_legacy_runtime_command``,
``has_active_child_runtime_for_pr``) are defined IN this module so
``monkeypatch.setattr(child_module, "_pid_exists", ...)`` actually
intercepts the lookup. Pure data-shape helpers stay in the focused
submodules.
"""

from __future__ import annotations

# Re-export modules so monkeypatched globals (``child_module.subprocess``,
# ``child_module.os``, ``child_module.time``) keep working in tests.
import os  # noqa: F401 -- tests patch os.* through this module's attribute
import subprocess  # noqa: F401 -- tests patch subprocess.* through this module's attribute
import time  # noqa: F401 -- tests patch time.* through this module's attribute

from codex_own_pr import _child_runtime as _runtime_module  # noqa: F401
from codex_own_pr import _child_salvage as _salvage_module  # noqa: F401
from codex_own_pr import _child_timeouts as _timeouts_module  # noqa: F401
from codex_own_pr._child_claim import (
    _claim_agent,  # noqa: F401 - preserved monkeypatch seam
    _configured_agents_for_repo,  # noqa: F401 - preserved monkeypatch seam
    _normalize_agent_slug,  # noqa: F401 - preserved monkeypatch seam
)
from codex_own_pr._child_claim import _shared_repo_root as _shared_repo_root
from codex_own_pr._child_launch import _build_shell_command as _build_shell_command
from codex_own_pr._child_launch import _pid_matches_runtime_token as _pid_matches_runtime_token
from codex_own_pr._child_launch import _runtime_seams as _runtime_seams
from codex_own_pr._child_launch import has_active_child_runtime_for_pr as has_active_child_runtime_for_pr
from codex_own_pr._child_launch import inspect_child_runtime_for_pr as inspect_child_runtime_for_pr
from codex_own_pr._child_launch import launch_child as launch_child

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._child_launch import logger as logger
from codex_own_pr._child_runner import _resolve_executing_runner_path as _resolve_executing_runner_path
from codex_own_pr._child_runner import _runner_supports_engine_env as _runner_supports_engine_env
from codex_own_pr._child_runtime import (
    ChildRuntimeIntegrityError,
    ChildRuntimeStatus,
    _parse_runtime_pid_tokens,  # noqa: F401 - preserved monkeypatch seam
    _release_claimed_worktree,  # noqa: F401 - preserved monkeypatch seam
    _runtime_exit_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_pid_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_state_path,  # noqa: F401 - preserved monkeypatch seam
    list_child_runtime_prs,
    stop_legacy_child_runtime,
)
from codex_own_pr._child_runtime import _clear_runtime_files as _clear_runtime_files

# Kept on this module: tests patch or import these names through it; moved code looks them up here (#1489).
from codex_own_pr._child_runtime import _pid_exists as _pid_exists
from codex_own_pr._child_runtime import _process_command as _process_command
from codex_own_pr._child_runtime import _process_command_with_env as _process_command_with_env

# Kept on this module: tests patch or import these names through it; moved code looks them up here (#1489).
from codex_own_pr._child_runtime import _read_runtime_pid_pgid as _read_runtime_pid_pgid
from codex_own_pr._child_runtime import _read_runtime_token as _read_runtime_token
from codex_own_pr._child_runtime import _reassign_pr_writer_lease_to_pid as _reassign_pr_writer_lease_to_pid
from codex_own_pr._child_runtime import _runtime_dir as _runtime_dir
from codex_own_pr._child_runtime import _runtime_token as _runtime_token
from codex_own_pr._child_runtime import _runtime_token_env_var as _runtime_token_env_var
from codex_own_pr._child_stop import ChildMap as ChildMap
from codex_own_pr._child_stop import _pid_matches_legacy_runtime_command as _pid_matches_legacy_runtime_command
from codex_own_pr._child_stop import _writer_runtime_is_live as _writer_runtime_is_live
from codex_own_pr._child_stop import clear_child_runtime_for_pr as clear_child_runtime_for_pr
from codex_own_pr._child_stop import stop_child_runtime_for_pr as stop_child_runtime_for_pr
from codex_own_pr._child_timeouts import (
    ChildOutcome,
    ChildProcess,
    _extract_exit_code,  # noqa: F401 - preserved monkeypatch seam
    _make_outcome,  # noqa: F401 - preserved monkeypatch seam
    _wait_exit_code,  # noqa: F401 - preserved monkeypatch seam
    check_idle,
    check_runtime,
    is_alive,
    read_child_log_tail,
    reap_child,
    terminate_child,
)

__all__ = [
    "ChildMap",
    "ChildOutcome",
    "ChildProcess",
    "ChildRuntimeIntegrityError",
    "ChildRuntimeStatus",
    "check_idle",
    "check_runtime",
    "clear_child_runtime_for_pr",
    "has_active_child_runtime_for_pr",
    "inspect_child_runtime_for_pr",
    "is_alive",
    "launch_child",
    "list_child_runtime_prs",
    "read_child_log_tail",
    "reap_child",
    "stop_child_runtime_for_pr",
    "stop_legacy_child_runtime",
    "terminate_child",
]


