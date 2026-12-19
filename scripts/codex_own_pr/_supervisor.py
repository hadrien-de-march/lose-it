"""Multi-agent supervisor mode for the codex own-pr daemon (hstack#421).

The single-agent daemon only operates on PRs whose branch-owner prefix
matches its own resolved agent identity. With ``--all-open``, mixed
owner sets (e.g. some ``data-agent/...`` PRs + some
``cto-agent/...`` PRs) are partly silently skipped via the cross-agent
boundary check.

Supervisor mode covers the full open-PR set by spawning ONE child
daemon per branch-owner agent. Each child runs the existing
single-agent code path UNCHANGED, including the cross-agent guard
(``check_cross_agent_pr_boundary`` stays fail-CLOSED inside every
child). The supervisor itself does not mutate PRs — it only
enumerates, groups, spawns, tracks, stops, and aggregates.

Per-child isolation: each child is spawned with
``OWN_PR_DAEMON_AGENT=<slug>`` plus
``OWN_PR_DAEMON_AGENT_SCOPED=1``, which makes
``compute_state_dir`` and ``compute_repo_lock_path`` append the agent
slug to their digests. Two children therefore use DIFFERENT lock
paths and DIFFERENT state dirs in the same repo, satisfying the
existing repo-wide singleton-lock contract on a per-agent basis.

Key public surface:
    enumerate_open_pr_owners() — group open PRs by resolved
        branch-owner identity (delegates to
        ``resolve_head_ref_owner_identity`` so follow-up branches
        chain to the parent's owner).
    spawn_child_daemon() — fork a single-agent child for a given
        agent slug.
    cmd_supervisor_start() — top-level start orchestrator.
    cmd_supervisor_stop() — stop every tracked child cleanly.
    cmd_supervisor_status() — aggregate per-child status.

The supervisor never invokes the single-agent code path in-process;
it always re-execs ``python3 -m codex_own_pr daemon start ...`` so
each child gets its own process group, its own working directory,
and its own auto-claimed worktree. That keeps the supervisor process
itself trivially small (no heavy state, no PR-mutation pathways) and
preserves the existing daemon's lifecycle semantics 1:1.
"""

from __future__ import annotations

import argparse as argparse
import json as json
import os as os
import signal as signal
import subprocess as subprocess
import sys as sys
import time as time
from datetime import datetime as datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:

    pass

# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
import logging  # noqa: F401 -- kept on the module surface (#1489 split)
import re  # noqa: F401 -- kept on the module surface (#1489 split)
import shlex  # noqa: F401 -- kept on the module surface (#1489 split)
from dataclasses import dataclass  # noqa: F401 -- kept on the module surface (#1489 split)
from typing import cast  # noqa: F401 -- kept on the module surface (#1489 split)

from codex_own_pr._child_timeouts import (
    DEFAULT_TERMINATE_CHILD_GRACE_SECONDS,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr._daemon_watchset import (
    OWNER_SCOPED_ALL_OPEN_ENV_VAR,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr._gh_cli import gh_executable  # noqa: F401 -- kept on the module surface (#1489 split)
from codex_own_pr._sup_core import _CHILD_START_WAIT_SECONDS as _CHILD_START_WAIT_SECONDS
from codex_own_pr._sup_core import _CHILD_STOP_WAIT_SECONDS as _CHILD_STOP_WAIT_SECONDS
from codex_own_pr._sup_core import _SUPERVISOR_SHUTDOWN_GRACE_S as _SUPERVISOR_SHUTDOWN_GRACE_S
from codex_own_pr._sup_core import _SUPERVISOR_START_READY_WAIT_SECONDS as _SUPERVISOR_START_READY_WAIT_SECONDS
from codex_own_pr._sup_core import _agent_scoped_state_dir as _agent_scoped_state_dir
from codex_own_pr._sup_core import _assign_unowned_prs_to_cover_agent as _assign_unowned_prs_to_cover_agent
from codex_own_pr._sup_core import _cached_user_decision_summary as _cached_user_decision_summary
from codex_own_pr._sup_core import _child_identity as _child_identity
from codex_own_pr._sup_core import _child_instance_index as _child_instance_index
from codex_own_pr._sup_core import _child_label as _child_label
from codex_own_pr._sup_core import _coerce_pid as _coerce_pid
from codex_own_pr._sup_core import _collect_supervisor_cached_decisions as _collect_supervisor_cached_decisions
from codex_own_pr._sup_core import _parse_daemon_start_pid as _parse_daemon_start_pid
from codex_own_pr._sup_core import _parse_daemon_start_state_dir as _parse_daemon_start_state_dir
from codex_own_pr._sup_core import _shutdown_grace_seconds_for_children as _shutdown_grace_seconds_for_children
from codex_own_pr._sup_core import _supervisor_cached_decision_refs as _supervisor_cached_decision_refs

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._sup_core import logger as logger
from codex_own_pr._sup_loop import _maybe_dispatch_overflow_instances as _maybe_dispatch_overflow_instances
from codex_own_pr._sup_loop import _pid_is_codex_loop as _pid_is_codex_loop
from codex_own_pr._sup_loop import _pid_is_codex_supervisor as _pid_is_codex_supervisor
from codex_own_pr._sup_loop import _pid_is_codex_supervisor_probe as _pid_is_codex_supervisor_probe
from codex_own_pr._sup_loop import _run_persistent_supervisor_loop as _run_persistent_supervisor_loop
from codex_own_pr._sup_overflow_prune import _gc_worktree_slots_on_exit as _gc_worktree_slots_on_exit
from codex_own_pr._sup_overflow_prune import _signal_children_for_shutdown as _signal_children_for_shutdown
from codex_own_pr._sup_overflow_route import _pid_is_codex_loop_probe as _pid_is_codex_loop_probe
from codex_own_pr._sup_overflow_spawn import _OverflowSpawn as _OverflowSpawn
from codex_own_pr._sup_overflow_spawn import spawn_overflow_instance as spawn_overflow_instance
from codex_own_pr._sup_owners import _remove_runtime_file as _remove_runtime_file
from codex_own_pr._sup_owners import (
    _restore_initial_overflow_baseline_states as _restore_initial_overflow_baseline_states,
)
from codex_own_pr._sup_owners import _supervisor_bootstrap_path as _supervisor_bootstrap_path
from codex_own_pr._sup_owners import _supervisor_log_path as _supervisor_log_path
from codex_own_pr._sup_owners import _supervisor_ready_path as _supervisor_ready_path
from codex_own_pr._sup_owners import enumerate_open_pr_owners as enumerate_open_pr_owners
from codex_own_pr._sup_pids import _is_expected_missing_orphan_gc_import as _is_expected_missing_orphan_gc_import
from codex_own_pr._sup_pids import _is_pid_running as _is_pid_running
from codex_own_pr._sup_pids import _probe_supervisor_pid_started_at as _probe_supervisor_pid_started_at
from codex_own_pr._sup_pids import _raw_pid_probe_is_active as _raw_pid_probe_is_active
from codex_own_pr._sup_pids import _raw_supervised_child_pid_is_active as _raw_supervised_child_pid_is_active
from codex_own_pr._sup_pids import _read_existing_supervisor as _read_existing_supervisor
from codex_own_pr._sup_pids import _read_pid_cmdline as _read_pid_cmdline
from codex_own_pr._sup_pids import (
    _stop_started_children_after_start_failure as _stop_started_children_after_start_failure,
)
from codex_own_pr._sup_pids import _supervised_child_pid_is_active as _supervised_child_pid_is_active
from codex_own_pr._sup_spawn import _prime_initial_overflow_baseline_state as _prime_initial_overflow_baseline_state
from codex_own_pr._sup_spawn import query_child_status as query_child_status
from codex_own_pr._sup_spawn import spawn_child_daemon as spawn_child_daemon
from codex_own_pr._sup_spawn import stop_child_daemon as stop_child_daemon
from codex_own_pr._sup_start import _OVERFLOW_DISPATCH_INTERVAL_S as _OVERFLOW_DISPATCH_INTERVAL_S
from codex_own_pr._sup_start import _start_persistent_supervisor as _start_persistent_supervisor
from codex_own_pr._sup_start import cmd_supervisor_start as cmd_supervisor_start
from codex_own_pr._sup_start_guard import _DEFAULT_MAX_INSTANCES_PER_AGENT as _DEFAULT_MAX_INSTANCES_PER_AGENT
from codex_own_pr._sup_start_guard import _terminate_persistent_supervisor_pid as _terminate_persistent_supervisor_pid
from codex_own_pr._sup_start_guard import find_overflow_dispatch_targets as find_overflow_dispatch_targets
from codex_own_pr._sup_start_spawn import _excluded_watch_refs_by_agent as _excluded_watch_refs_by_agent
from codex_own_pr._sup_start_spawn import (
    _initial_overflow_assignments_by_agent as _initial_overflow_assignments_by_agent,
)
from codex_own_pr._sup_stop import _launch_persistent_supervisor as _launch_persistent_supervisor
from codex_own_pr._sup_stop import _load_supervisor_bootstrap as _load_supervisor_bootstrap
from codex_own_pr._sup_stop import _supervisor_path_from_bootstrap_path as _supervisor_path_from_bootstrap_path
from codex_own_pr._sup_stop import _wait_for_persistent_supervisor_ready as _wait_for_persistent_supervisor_ready
from codex_own_pr._sup_stop import _write_supervisor_bootstrap as _write_supervisor_bootstrap
from codex_own_pr._sup_stop import cmd_supervisor_loop as cmd_supervisor_loop
from codex_own_pr._sup_stop import cmd_supervisor_status as cmd_supervisor_status
from codex_own_pr._sup_stop import cmd_supervisor_stop as cmd_supervisor_stop
from codex_own_pr.state import (
    _AGENT_SCOPE_ENV_VAR as _AGENT_SCOPE_ENV_VAR,
)
from codex_own_pr.state import (
    STATE_DIR_OVERRIDE_ENV_VAR,  # noqa: F401 -- kept on the module surface (#1489 split)
    _configured_agents_for_repo,  # noqa: F401 -- kept on the module surface (#1489 split)
    compute_repo_lock_path,  # noqa: F401 -- kept on the module surface (#1489 split)
    followup_parent_pr_number_from_head_ref,  # noqa: F401 -- kept on the module surface (#1489 split)
    read_excluded_watch_refs,  # noqa: F401 -- kept on the module surface (#1489 split)
    read_pr_state,  # noqa: F401 -- kept on the module surface (#1489 split)
    register_supervisor_watch_override_refs,  # noqa: F401 -- kept on the module surface (#1489 split)
    resolve_coordinator_agent,  # noqa: F401 -- kept on the module surface (#1489 split)
    write_excluded_watch_refs,  # noqa: F401 -- kept on the module surface (#1489 split)
    write_watch_refs,  # noqa: F401 -- kept on the module surface (#1489 split)
)
from codex_own_pr.state import add_supervisor_watch_override_refs as add_supervisor_watch_override_refs
from codex_own_pr.state import (
    compute_state_dir as compute_state_dir,
)
from codex_own_pr.state import (
    compute_supervisor_state_path as compute_supervisor_state_path,
)
from codex_own_pr.state import delete_supervisor_state as delete_supervisor_state
from codex_own_pr.state import read_repo_lock_metadata as read_repo_lock_metadata
from codex_own_pr.state import (
    read_supervisor_state as read_supervisor_state,
)
from codex_own_pr.state import read_watch_override_refs as read_watch_override_refs
from codex_own_pr.state import read_watch_refs as read_watch_refs
from codex_own_pr.state import resolve_head_ref_owner_identity as resolve_head_ref_owner_identity
from codex_own_pr.state import write_supervisor_state as write_supervisor_state


def supervisor_state_exists(repo_root: str) -> bool:
    """Return True when a live supervisor state exists for ``repo_root``."""
    return running_supervisor_state(repo_root) is not None


def running_supervisor_state(repo_root: str) -> tuple[str, dict[str, Any]] | None:
    """Return the live supervisor state for ``repo_root``, if one exists."""
    git_dir_marker = os.path.join(repo_root, ".git")
    if not (os.path.isdir(git_dir_marker) or os.path.isfile(git_dir_marker)):
        return None
    supervisor_path = compute_supervisor_state_path(repo_root)
    try:
        existing = _read_existing_supervisor(supervisor_path)
    except RuntimeError as exc:
        raise RuntimeError(
            f"failed to inspect supervisor state {supervisor_path}: {exc}"
        ) from exc
    if existing is None:
        return None
    return supervisor_path, existing


__all__ = [
    "cmd_supervisor_start",
    "cmd_supervisor_status",
    "cmd_supervisor_stop",
    "enumerate_open_pr_owners",
    "query_child_status",
    "spawn_child_daemon",
    "stop_child_daemon",
    "running_supervisor_state",
    "supervisor_state_exists",
]
