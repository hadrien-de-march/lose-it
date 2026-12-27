"""Shared PR writer leases for Claude/Codex agents and daemons.

The worktree claim layer prevents two processes from sharing a checkout slot.
It does not prevent two independent agents from fixing the same PR in two
different worktrees. This module provides that missing PR-level single-writer
lease. The lease namespace is intentionally outside ``~/.codex`` and
``~/.claude`` so both executor families see the same lock.
"""

from __future__ import annotations

# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
import os  # noqa: F401 -- tests patch os.* through this module's attribute
import shutil  # noqa: F401 -- tests patch shutil.* through this module's attribute

from codex_own_pr._gh_account import pin_gh_token as pin_gh_token

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._pwl_acquire import _require_owned_lease_path as _require_owned_lease_path
from codex_own_pr._pwl_acquire import acquire_lease as acquire_lease
from codex_own_pr._pwl_acquire import heartbeat_lease as heartbeat_lease
from codex_own_pr._pwl_acquire import reassign_lease_owner_pid as reassign_lease_owner_pid
from codex_own_pr._pwl_acquire import run_heartbeat_loop as run_heartbeat_loop
from codex_own_pr._pwl_cli import _dispatch as _dispatch
from codex_own_pr._pwl_cli import guard_push as guard_push
from codex_own_pr._pwl_cli import main as main
from codex_own_pr._pwl_cli import release_leases_held_by_pid as release_leases_held_by_pid
from codex_own_pr._pwl_config import _INIT_PID as _INIT_PID
from codex_own_pr._pwl_config import _SUBPROCESS_RUN as _SUBPROCESS_RUN
from codex_own_pr._pwl_config import ACQUIRE_FAILED_ENV as ACQUIRE_FAILED_ENV
from codex_own_pr._pwl_config import DEFAULT_MUTEX_TIMEOUT_SECONDS as DEFAULT_MUTEX_TIMEOUT_SECONDS
from codex_own_pr._pwl_config import DEFAULT_TTL_SECONDS as DEFAULT_TTL_SECONDS
from codex_own_pr._pwl_config import GIT_PROBE_TIMEOUT_SECONDS as GIT_PROBE_TIMEOUT_SECONDS
from codex_own_pr._pwl_config import HANDOFF_REQUEST_KEY as HANDOFF_REQUEST_KEY
from codex_own_pr._pwl_config import HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS as HEARTBEAT_LOOP_DEFAULT_INTERVAL_SECONDS
from codex_own_pr._pwl_config import HEARTBEAT_LOOP_EXIT_DEADLINE as HEARTBEAT_LOOP_EXIT_DEADLINE
from codex_own_pr._pwl_config import HEARTBEAT_LOOP_EXIT_OWNER_DEAD as HEARTBEAT_LOOP_EXIT_OWNER_DEAD
from codex_own_pr._pwl_config import LEASE_PATH_ENV as LEASE_PATH_ENV
from codex_own_pr._pwl_config import LEASE_PR_ENV as LEASE_PR_ENV
from codex_own_pr._pwl_config import LEASE_REPO_ENV as LEASE_REPO_ENV
from codex_own_pr._pwl_config import LEASE_TOKEN_ENV as LEASE_TOKEN_ENV
from codex_own_pr._pwl_config import PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS as PRUNE_EMPTY_DIGEST_DIR_GRACE_SECONDS
from codex_own_pr._pwl_config import RESERVED_FOR_KEY as RESERVED_FOR_KEY
from codex_own_pr._pwl_config import TTL_SECONDS_ENV as TTL_SECONDS_ENV
from codex_own_pr._pwl_config import LeaseConflict as LeaseConflict
from codex_own_pr._pwl_config import LeaseNotOwned as LeaseNotOwned
from codex_own_pr._pwl_config import LeaseNotShared as LeaseNotShared
from codex_own_pr._pwl_config import PRResolutionError as PRResolutionError
from codex_own_pr._pwl_config import PRWriterLease as PRWriterLease
from codex_own_pr._pwl_config import _detect_repo_root as _detect_repo_root
from codex_own_pr._pwl_config import _git_common_dir as _git_common_dir
from codex_own_pr._pwl_config import _hostname as _hostname
from codex_own_pr._pwl_config import _metadata_path as _metadata_path
from codex_own_pr._pwl_config import _now as _now
from codex_own_pr._pwl_config import _origin_url as _origin_url
from codex_own_pr._pwl_config import _parse_git_probe_timeout as _parse_git_probe_timeout
from codex_own_pr._pwl_config import _read_lease_json as _read_lease_json
from codex_own_pr._pwl_config import _repo_identity as _repo_identity
from codex_own_pr._pwl_config import format_holder as format_holder
from codex_own_pr._pwl_config import logger as logger
from codex_own_pr._pwl_config import repo_digest as repo_digest
from codex_own_pr._pwl_config import repo_digests as repo_digests
from codex_own_pr._pwl_parser import TOKEN_REQUIRED_COMMANDS as TOKEN_REQUIRED_COMMANDS
from codex_own_pr._pwl_parser import _cmd_heartbeat as _cmd_heartbeat
from codex_own_pr._pwl_parser import _cmd_release as _cmd_release
from codex_own_pr._pwl_parser import _is_shell_format_acquire as _is_shell_format_acquire
from codex_own_pr._pwl_parser import build_parser as build_parser
from codex_own_pr._pwl_release import _diagnose as _diagnose
from codex_own_pr._pwl_release import _print_shell_exports as _print_shell_exports
from codex_own_pr._pwl_release import _run_heartbeat_interval as _run_heartbeat_interval
from codex_own_pr._pwl_release import _TerminalHandoff as _TerminalHandoff
from codex_own_pr._pwl_release import held_lease as held_lease
from codex_own_pr._pwl_release import lease_exists as lease_exists
from codex_own_pr._pwl_release import release_lease as release_lease
from codex_own_pr._pwl_release import shell_acquire_failure_line as shell_acquire_failure_line
from codex_own_pr._pwl_release import stale_lease_reason as stale_lease_reason
from codex_own_pr._pwl_release import validate_lease as validate_lease
from codex_own_pr._pwl_run import _RELAYED_SIGNALS as _RELAYED_SIGNALS
from codex_own_pr._pwl_run import GROUP_TERM_GRACE_SECONDS as GROUP_TERM_GRACE_SECONDS
from codex_own_pr._pwl_run import GROUP_WAIT_FIRST_REPORT_SECONDS as GROUP_WAIT_FIRST_REPORT_SECONDS
from codex_own_pr._pwl_run import GROUP_WAIT_REPORT_EVERY_SECONDS as GROUP_WAIT_REPORT_EVERY_SECONDS
from codex_own_pr._pwl_run import _group_has_members as _group_has_members
from codex_own_pr._pwl_run import _group_members_by_ps as _group_members_by_ps
from codex_own_pr._pwl_run import _GroupSupervisor as _GroupSupervisor
from codex_own_pr._pwl_run import _record as _record
from codex_own_pr._pwl_run import _run_relaying_signals as _run_relaying_signals
from codex_own_pr._pwl_run import run_under_lease as run_under_lease
from codex_own_pr._pwl_store import _acquire_mutex as _acquire_mutex
from codex_own_pr._pwl_store import _acquire_mutexes as _acquire_mutexes
from codex_own_pr._pwl_store import _atomic_write_json as _atomic_write_json
from codex_own_pr._pwl_store import _default_owner as _default_owner
from codex_own_pr._pwl_store import _lease_is_live as _lease_is_live
from codex_own_pr._pwl_store import _lease_owner_definitely_dead as _lease_owner_definitely_dead
from codex_own_pr._pwl_store import _lease_ttl as _lease_ttl
from codex_own_pr._pwl_store import _mutex_path as _mutex_path
from codex_own_pr._pwl_store import _pid_alive as _pid_alive
from codex_own_pr._pwl_store import _read_json as _read_json
from codex_own_pr._pwl_store import _release_mutex as _release_mutex
from codex_own_pr._pwl_store import _release_mutexes as _release_mutexes
from codex_own_pr._pwl_store import lease_path as lease_path
from codex_own_pr._pwl_store import lease_paths as lease_paths
from codex_own_pr._pwl_store import public_metadata as public_metadata
from codex_own_pr._pwl_store import read_lease as read_lease
from codex_own_pr._pwl_sweep import _cmd_heartbeat_loop as _cmd_heartbeat_loop
from codex_own_pr._pwl_sweep import _cmd_run as _cmd_run
from codex_own_pr._pwl_sweep import _cmd_status as _cmd_status
from codex_own_pr._pwl_sweep import _move_aside_leases_where as _move_aside_leases_where
from codex_own_pr._pwl_sweep import _process_parent_and_argv as _process_parent_and_argv
from codex_own_pr._pwl_sweep import _resolve_pr_for_branch as _resolve_pr_for_branch
from codex_own_pr._pwl_sweep import cli_default_owner_pid as cli_default_owner_pid
from codex_own_pr._pwl_sweep import prune_empty_digest_dirs as prune_empty_digest_dirs
from codex_own_pr._pwl_sweep import sweep_broken_pid_leases as sweep_broken_pid_leases

if __name__ == "__main__":
    raise SystemExit(main())
