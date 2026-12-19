"""CLI entry point for the codex own-pr package.

Subcommands: daemon start/stop/status, daemon watch add/remove,
run, batch, and the internal _daemon-loop / _supervisor-loop.

Heavy helpers live in sibling ``_cli_*`` modules; the names are
re-exported below so tests can monkeypatch them at the
``codex_own_pr.cli`` namespace as before.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading  # noqa: F401 -- kept on the module surface (#1489 split)
import time
from collections.abc import Callable  # noqa: F401 -- kept on the module surface (#1489 split)
from typing import (
    TYPE_CHECKING,
    NoReturn,  # noqa: F401 -- kept on the module surface (#1489 split)
)

from codex_own_pr import _cli_worktree as _worktree_module  # noqa: F401 -- kept on the module surface (#1489 split)
from codex_own_pr._cli_args import (
    _MAX_CONCURRENT_ENV_VAR,
    _PR_URL_RE,  # noqa: F401  (legacy re-export surface)
    _collect_valid_pr_refs,
    _default_max_concurrent_children,  # noqa: F401  (legacy re-export surface)
    _finalize_daemon_start_args,  # noqa: F401  (legacy re-export surface)
    _positive_int,
    _read_stdin_refs,
    _rewrite_daemon_start_argv,
    _split_refs_and_extra,
    normalize_pr_ref,
)
from codex_own_pr._cli_cmd_batch import _cmd_batch as _cmd_batch
from codex_own_pr._cli_cmd_batch import _cmd_daemon_loop as _cmd_daemon_loop
from codex_own_pr._cli_cmd_batch import _cmd_probe_engine as _cmd_probe_engine
from codex_own_pr._cli_cmd_batch import _cmd_watch_remove as _cmd_watch_remove
from codex_own_pr._cli_cmd_daemon import _cmd_daemon_stop as _cmd_daemon_stop
from codex_own_pr._cli_cmd_daemon import _cmd_supervisor_loop as _cmd_supervisor_loop
from codex_own_pr._cli_cmd_daemon import _cmd_watch_add as _cmd_watch_add
from codex_own_pr._cli_cmd_daemon import _compat_script_path as _compat_script_path
from codex_own_pr._cli_cmd_daemon import _require_running_daemon_state_dir as _require_running_daemon_state_dir
from codex_own_pr._cli_cmd_daemon import _resolve_active_state_dir as _resolve_active_state_dir
from codex_own_pr._cli_cmd_daemon import _start_supervisor_killswitch_watch as _start_supervisor_killswitch_watch
from codex_own_pr._cli_cmd_daemon import _supervisor_killswitch_self_terminate as _supervisor_killswitch_self_terminate
from codex_own_pr._cli_cmd_daemon import _supervisor_killswitch_watch as _supervisor_killswitch_watch

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._cli_cmd_daemon import logger as logger
from codex_own_pr._cli_cmd_run import _cmd_run as _cmd_run
from codex_own_pr._cli_cmd_run import _exit_holding_writer_lease as _exit_holding_writer_lease
from codex_own_pr._cli_cmd_run import _run_with_writer_lease_heartbeat as _run_with_writer_lease_heartbeat
from codex_own_pr._cli_cmd_run import _writer_lease_heartbeat_interval as _writer_lease_heartbeat_interval
from codex_own_pr._cli_cmd_start import _cmd_daemon_clean_orphans as _cmd_daemon_clean_orphans
from codex_own_pr._cli_cmd_start import _cmd_daemon_start as _cmd_daemon_start
from codex_own_pr._cli_cmd_start import _cmd_daemon_status as _cmd_daemon_status
from codex_own_pr._cli_cmd_start import build_parser as build_parser
from codex_own_pr._cli_daemon_lifecycle import (
    _setup_gh_config_dir_before_first_gh,
)
from codex_own_pr._cli_daemon_lifecycle import cmd_daemon_start as cmd_daemon_start
from codex_own_pr._cli_status import (
    _blocker_label,  # noqa: F401  (legacy re-export surface)
    _fetch_required_check_names,  # noqa: F401  (legacy re-export surface)
)
from codex_own_pr._cli_status import cmd_daemon_status as cmd_daemon_status
from codex_own_pr._cli_worktree import (
    _AUTOCLAIM_ENV,  # noqa: F401  (legacy re-export surface)
    _REEXEC_GUARD_ENV,  # noqa: F401  (legacy re-export surface)
    _detect_repo_root,
    _ensure_github_identity,
    _exit_if_already_inside_own_pr,
    _is_dedicated_worktree_silent,  # noqa: F401  (legacy re-export surface)
    _is_python_delegate_wrapper,
    _legacy_script_path,
    _maybe_reexec_in_dedicated_worktree,  # noqa: F401  (legacy re-export surface)
    _own_pr_active_env_var,  # noqa: F401  (legacy re-export surface)
    _owner_login,  # noqa: F401  (legacy re-export surface)
    _pid_exists,
    _pid_is_running,
    _process_command,  # noqa: F401  (legacy re-export surface)
    _release_autoclaimed_worktree,  # noqa: F401  (legacy re-export surface)
    _resolve_claim_script_for_release,  # noqa: F401  (legacy re-export surface)
    _running_daemon_pid_for_state_dir,
    _startup_pending_path,  # noqa: F401  (legacy re-export surface)
    _validate_dedicated_worktree,  # noqa: F401  (legacy re-export surface)
)
from codex_own_pr._cli_worktree import (
    _compat_script_path as _compat_script_path_impl,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr._cli_worktree import (
    _require_running_daemon_state_dir as _require_running_daemon_state_dir_impl,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr._cli_worktree import (
    _resolve_active_state_dir as _resolve_active_state_dir_impl,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr.child import (
    ChildRuntimeIntegrityError,
    _resolve_executing_runner_path,  # noqa: F401 -- kept on the module surface (#1489 split)
    inspect_child_runtime_for_pr,
    list_child_runtime_prs,
    stop_child_runtime_for_pr,
    stop_legacy_child_runtime,
)

# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
from codex_own_pr.child import _runner_supports_engine_env as _runner_supports_engine_env
from codex_own_pr.daemon import (
    _MERGE_STATE_BLOCKED,  # noqa: F401  (legacy re-export surface)
    BLOCKER_CHECKS,
    BLOCKER_CLASSES_ORDERED,
    BLOCKER_DAEMON,
    BLOCKER_MERGE_STATE,
    BLOCKER_REVIEW,
    BLOCKER_USER_DECISION,
    PROBE_DEGRADED,
    PRDaemon,
    classify_pr_blockers,
    refuse_daemon_start_if_disabled,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr.pr_writer_lease import (
    DEFAULT_TTL_SECONDS,  # noqa: F401 -- kept on the module surface (#1489 split)
    LeaseConflict,  # noqa: F401 -- kept on the module surface (#1489 split)
    LeaseNotOwned,  # noqa: F401 -- kept on the module surface (#1489 split)
    heartbeat_lease,
    held_lease,
)
from codex_own_pr.pr_writer_lease import validate_lease as validate_lease
from codex_own_pr.snapshots import (
    fetch_snapshot,
    latest_escalation_full_comment,
    summarize_user_decision_body,
)
from codex_own_pr.state import (
    DaemonConfig,
    acquire_repo_lock,  # noqa: F401  (re-exported for tests/cli_module.* monkeypatches)
    add_excluded_watch_refs,
    add_manual_watch_override_refs,
    add_watch_override_refs,
    add_watch_refs,
    compute_repo_lock_path,
    compute_state_dir,
    delete_pr_state,
    read_config,
    read_pr_state,
    read_repo_lock_metadata,
    read_watch_override_refs,
    read_watch_refs,
    release_repo_lock,
    remove_excluded_watch_refs,
    remove_watch_override_refs,
    remove_watch_refs,
    repo_env_prefix_for_repo,
    repo_env_var_name,
    repo_env_var_value,
    repo_lock_sibling_glob,
    resolve_daemon_agent,
    write_config,  # noqa: F401  (re-exported for tests)
    write_repo_lock_metadata,  # noqa: F401  (re-exported for tests)
    write_watch_refs,  # noqa: F401  (re-exported for tests)
)

if TYPE_CHECKING:

    pass


__all__ = [
    "_AUTOCLAIM_ENV",
    "_MAX_CONCURRENT_ENV_VAR",
    "_MERGE_STATE_BLOCKED",
    "_PR_URL_RE",
    "_REEXEC_GUARD_ENV",
    "_blocker_label",
    "_cmd_batch",
    "_cmd_daemon_clean_orphans",
    "_cmd_daemon_loop",
    "_cmd_daemon_start",
    "_cmd_daemon_status",
    "_cmd_daemon_stop",
    "_cmd_supervisor_loop",
    "_cmd_run",
    "_cmd_watch_add",
    "_cmd_watch_remove",
    "_collect_valid_pr_refs",
    "_compat_script_path",
    "_default_max_concurrent_children",
    "_detect_repo_root",
    "_ensure_github_identity",
    "_exit_if_already_inside_own_pr",
    "_fetch_required_check_names",
    "_finalize_daemon_start_args",
    "_is_dedicated_worktree_silent",
    "_is_python_delegate_wrapper",
    "_legacy_script_path",
    "_maybe_reexec_in_dedicated_worktree",
    "_own_pr_active_env_var",
    "_owner_login",
    "_pid_exists",
    "_pid_is_running",
    "_positive_int",
    "_process_command",
    "_run_with_writer_lease_heartbeat",
    "held_lease",
    "heartbeat_lease",
    "_read_stdin_refs",
    "_release_autoclaimed_worktree",
    "_require_running_daemon_state_dir",
    "_resolve_active_state_dir",
    "_resolve_claim_script_for_release",
    "_rewrite_daemon_start_argv",
    "_running_daemon_pid_for_state_dir",
    "_setup_gh_config_dir_before_first_gh",
    "_split_refs_and_extra",
    "_start_supervisor_killswitch_watch",
    "_startup_pending_path",
    "_supervisor_killswitch_self_terminate",
    "_supervisor_killswitch_watch",
    "_validate_dedicated_worktree",
    "BLOCKER_CHECKS",
    "BLOCKER_CLASSES_ORDERED",
    "BLOCKER_DAEMON",
    "BLOCKER_MERGE_STATE",
    "BLOCKER_REVIEW",
    "BLOCKER_USER_DECISION",
    "ChildRuntimeIntegrityError",
    "DaemonConfig",
    "PRDaemon",
    "PROBE_DEGRADED",
    "acquire_repo_lock",
    "add_excluded_watch_refs",
    "add_manual_watch_override_refs",
    "add_watch_override_refs",
    "add_watch_refs",
    "argparse",
    "build_parser",
    "classify_pr_blockers",
    "compute_repo_lock_path",
    "compute_state_dir",
    "contextlib",
    "delete_pr_state",
    "fetch_snapshot",
    "inspect_child_runtime_for_pr",
    "json",
    "latest_escalation_full_comment",
    "list_child_runtime_prs",
    "logging",
    "main",
    "normalize_pr_ref",
    "os",
    "re",
    "read_config",
    "read_pr_state",
    "read_repo_lock_metadata",
    "read_watch_override_refs",
    "read_watch_refs",
    "release_repo_lock",
    "remove_excluded_watch_refs",
    "remove_watch_override_refs",
    "remove_watch_refs",
    "repo_env_prefix_for_repo",
    "repo_env_var_name",
    "repo_env_var_value",
    "repo_lock_sibling_glob",
    "resolve_daemon_agent",
    "shlex",
    "signal",
    "stop_child_runtime_for_pr",
    "stop_legacy_child_runtime",
    "subprocess",
    "summarize_user_decision_body",
    "sys",
    "time",
    "write_config",
    "write_repo_lock_metadata",
    "write_watch_refs",
]


# ---------------------------------------------------------------------------
# Subcommand handlers — thin delegates to the focused submodules. Tests call
# ``cli_module._cmd_*`` directly so keep the underscore-prefixed wrappers.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    """CLI entry point."""
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    extra_tokens: list[str] = []
    if "--" in raw_argv:
        idx = raw_argv.index("--")
        extra_tokens = raw_argv[idx + 1 :]
        raw_argv = raw_argv[:idx]
    raw_argv = _rewrite_daemon_start_argv(raw_argv)

    parser = build_parser()
    args = parser.parse_args(raw_argv)
    setattr(args, "extra_tokens", extra_tokens)

    if hasattr(args, "func"):
        args.func(args)
    else:
        parser.print_help()
        sys.exit(1)
