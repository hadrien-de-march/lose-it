"""Worktree-claim, repo-root, and process-validation helpers for the CLI.

These helpers exit-or-shell-out so the daemon-start path enforces the
Dropbox-safe invariants (linked worktree outside Dropbox, dedicated
state dir, valid daemon pid). Test patches reach these via the
``cli`` module re-exports — keep the public-name contract intact.
"""

from __future__ import annotations

import glob as glob
import logging
import os as os
import shlex as shlex
import subprocess as subprocess
import sys as sys

from codex_own_pr._gh_cli import gh_executable as gh_executable
from codex_own_pr.state import (
    _agent_scope_suffix as _agent_scope_suffix,
)
from codex_own_pr.state import (
    compute_repo_lock_path as compute_repo_lock_path,
)
from codex_own_pr.state import (
    compute_state_dir as compute_state_dir,
)
from codex_own_pr.state import (
    read_repo_lock_metadata as read_repo_lock_metadata,
)
from codex_own_pr.state import (
    release_repo_lock as release_repo_lock,
)
from codex_own_pr.state import (
    repo_env_prefix_for_repo as repo_env_prefix_for_repo,
)
from codex_own_pr.state import (
    repo_env_var_name as repo_env_var_name,
)
from codex_own_pr.state import (
    repo_env_var_value as repo_env_var_value,
)
from codex_own_pr.state import (
    repo_lock_sibling_glob as repo_lock_sibling_glob,
)
from codex_own_pr.state import (
    resolve_daemon_agent as resolve_daemon_agent,
)

_REEXEC_GUARD_ENV = "OWN_PR_DAEMON_REEXECED"
_AUTOCLAIM_ENV = "OWN_PR_DAEMON_AUTOCLAIMED"
# Persisted claim metadata. Set in the parent at auto-claim time; the
# re-execed daemon and every release/heartbeat path prefers these over
# env-derived recomputation so a divergent environment (operator changed
# $<PREFIX>_WORKTREE_ROOT mid-run, claim happened in shared checkout but
# release runs from the worktree where prefix-derivation lands on a
# different default pool, …) doesn't make release scan the wrong pool
# and fail with "No matching slot found". hstack#912.
_AUTOCLAIM_SCRIPT_ENV = "OWN_PR_DAEMON_AUTOCLAIM_SCRIPT"
_AUTOCLAIM_REPO_ENV = "OWN_PR_DAEMON_AUTOCLAIM_REPO"
_AUTOCLAIM_WORKTREE_ROOT_ENV = "OWN_PR_DAEMON_AUTOCLAIM_WORKTREE_ROOT"
logger = logging.getLogger("codex_own_pr.cli")


def _detect_repo_root() -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _detect_repo_root as implementation

    return implementation()


def _legacy_script_path(repo_root: str, script_name: str) -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _legacy_script_path as implementation

    return implementation(repo_root, script_name)


def _legacy_script_candidates(repo_root: str, script_name: str) -> list[str]:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _legacy_script_candidates as implementation

    return implementation(repo_root, script_name)


def _is_python_delegate_wrapper(script_path: str, module_args: str) -> bool:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _is_python_delegate_wrapper as implementation

    return implementation(script_path, module_args)


def _compat_script_path(repo_root: str, script_name: str, module_args: str) -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _compat_script_path as implementation

    return implementation(repo_root, script_name, module_args)


def _own_pr_active_env_var(repo_root: str) -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _own_pr_active_env_var as implementation

    return implementation(repo_root)


def _exit_if_already_inside_own_pr(repo_root: str) -> None:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _exit_if_already_inside_own_pr as implementation

    return implementation(repo_root)


def _ensure_github_identity() -> None:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _ensure_github_identity as implementation

    return implementation()


def _gh_config_dir_marker_expected_user(gh_config_dir: str) -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _gh_config_dir_marker_expected_user as implementation

    return implementation(gh_config_dir)


def _warn_unverified_identity(failure: object, env_login: str) -> None:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _warn_unverified_identity as implementation

    return implementation(failure, env_login)


def _gh_api_user_stdout(env_login: str) -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _gh_api_user_stdout as implementation

    return implementation(env_login)


def _owner_login() -> str:
    """Delegate to the bounded worktree scripts implementation."""
    from codex_own_pr._cli_worktree_scripts import _owner_login as implementation

    return implementation()


def _process_command(pid: int) -> str:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _process_command as implementation

    return implementation(pid)


def _pid_is_running(pid: int, expected_state_dir: str | None = None) -> bool:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _pid_is_running as implementation

    return implementation(pid, expected_state_dir)


def _running_daemon_pid_for_state_dir(state_dir: str) -> int | None:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _running_daemon_pid_for_state_dir as implementation

    return implementation(state_dir)


def _pid_exists(pid: int) -> bool:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _pid_exists as implementation

    return implementation(pid)


def _startup_pending_path(state_dir: str) -> str:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _startup_pending_path as implementation

    return implementation(state_dir)


def _resolve_active_state_dir(repo_root: str) -> str:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _resolve_active_state_dir as implementation

    return implementation(repo_root)


def _discover_live_scoped_state_dir(repo_root: str, *, exclude_lock_path: str = "") -> str | None:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _discover_live_scoped_state_dir as implementation

    return implementation(repo_root, exclude_lock_path=exclude_lock_path)


def _require_running_daemon_state_dir(repo_root: str) -> str:
    """Delegate to the bounded worktree state implementation."""
    from codex_own_pr._cli_worktree_state import _require_running_daemon_state_dir as implementation

    return implementation(repo_root)


def _is_linked_worktree(repo_root: str) -> bool:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _is_linked_worktree as implementation

    return implementation(repo_root)


def _under_dropbox(repo_root_real: str) -> bool:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _under_dropbox as implementation

    return implementation(repo_root_real)


def _is_dedicated_worktree_silent(repo_root: str) -> bool:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _is_dedicated_worktree_silent as implementation

    return implementation(repo_root)


def _resolve_claim_script_for_release(repo_root: str) -> str:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _resolve_claim_script_for_release as implementation

    return implementation(repo_root)


def _release_subprocess_env(repo_root: str) -> dict[str, str]:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _release_subprocess_env as implementation

    return implementation(repo_root)


def _missing_claim_script_error(repo_root: str, slot: str) -> RuntimeError:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _missing_claim_script_error as implementation

    return implementation(repo_root, slot)


def _release_autoclaimed_worktree(repo_root: str) -> None:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _release_autoclaimed_worktree as implementation

    return implementation(repo_root)


def _validate_dedicated_worktree(repo_root: str) -> None:
    """Delegate to the bounded worktree paths implementation."""
    from codex_own_pr._cli_worktree_paths import _validate_dedicated_worktree as implementation

    return implementation(repo_root)


def _maybe_reexec_in_dedicated_worktree(repo_root: str, argv: list[str]) -> None:
    """Delegate to the bounded worktree reexec implementation."""
    from codex_own_pr._cli_worktree_reexec import _maybe_reexec_in_dedicated_worktree as implementation

    return implementation(repo_root, argv)
