"""State management for the codex own-pr daemon.

Handles state file I/O, config dataclasses, and atomic file operations.
All state is persisted as JSON in a per-repo directory under ~/.codex/.
"""

from __future__ import annotations

import json  # noqa: F401 -- tests reach json through this module's attribute
import subprocess  # noqa: F401 -- tests reach subprocess through this module's attribute
import time  # noqa: F401 -- tests reach time through this module's attribute

from codex_own_pr._st_config import _FOLLOWUP_HEAD_RE as _FOLLOWUP_HEAD_RE
from codex_own_pr._st_config import _LEGACY_FOLLOWUP_HEAD_RE as _LEGACY_FOLLOWUP_HEAD_RE
from codex_own_pr._st_config import DaemonConfig as DaemonConfig
from codex_own_pr._st_config import PRState as PRState
from codex_own_pr._st_config import _normalize_agent_slug as _normalize_agent_slug
from codex_own_pr._st_config import _repo_identity as _repo_identity
from codex_own_pr._st_config import followup_parent_pr_number_from_head_ref as followup_parent_pr_number_from_head_ref
from codex_own_pr._st_config import normalize_agent_identity as normalize_agent_identity
from codex_own_pr._st_env import _OPTIONAL_HSTACK_NOTICE_EMITTED as _OPTIONAL_HSTACK_NOTICE_EMITTED
from codex_own_pr._st_env import _git_common_dir as _git_common_dir
from codex_own_pr._st_env import _read_env_var_prefix_from_yaml as _read_env_var_prefix_from_yaml
from codex_own_pr._st_env import _shared_checkout_config_for as _shared_checkout_config_for
from codex_own_pr._st_env import is_expected_missing_hstack as is_expected_missing_hstack

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._st_env import logger as logger
from codex_own_pr._st_env import note_optional_hstack_unavailable as note_optional_hstack_unavailable
from codex_own_pr._st_env import repo_env_prefix as repo_env_prefix
from codex_own_pr._st_env import repo_env_prefix_for_repo as repo_env_prefix_for_repo
from codex_own_pr._st_identity import _configured_agents_for_repo as _configured_agents_for_repo
from codex_own_pr._st_identity import _documented_agent_aliases as _documented_agent_aliases
from codex_own_pr._st_identity import _is_registered_agent as _is_registered_agent
from codex_own_pr._st_identity import _repo_domain_prefix_owner as _repo_domain_prefix_owner
from codex_own_pr._st_identity import canonical_agent_slug as canonical_agent_slug
from codex_own_pr._st_identity import daemon_env_namespace as daemon_env_namespace
from codex_own_pr._st_identity import repo_env_var_name as repo_env_var_name
from codex_own_pr._st_identity import repo_env_var_value as repo_env_var_value
from codex_own_pr._st_identity import resolve_daemon_agent as resolve_daemon_agent
from codex_own_pr._st_identity import resolve_head_ref_owner_identity as resolve_head_ref_owner_identity
from codex_own_pr._st_identity import runtime_token_prefix as runtime_token_prefix
from codex_own_pr._st_identity import state_dir_segment as state_dir_segment
from codex_own_pr._st_locks import WatchStateLockBrokenHolder as WatchStateLockBrokenHolder
from codex_own_pr._st_locks import WatchStateLockRemovalError as WatchStateLockRemovalError
from codex_own_pr._st_locks import WatchStateLockTimeout as WatchStateLockTimeout
from codex_own_pr._st_locks import WatchStatePidProbeError as WatchStatePidProbeError
from codex_own_pr._st_locks import _legacy_pr_state_path as _legacy_pr_state_path
from codex_own_pr._st_locks import _pid_alive as _pid_alive
from codex_own_pr._st_locks import _watch_state_lock_path as _watch_state_lock_path
from codex_own_pr._st_locks import _watch_state_lock_reclaim_path as _watch_state_lock_reclaim_path
from codex_own_pr._st_locks import delete_pr_state as delete_pr_state
from codex_own_pr._st_locks import read_pr_state as read_pr_state
from codex_own_pr._st_locks import read_repo_lock_metadata as read_repo_lock_metadata
from codex_own_pr._st_locks import release_repo_lock as release_repo_lock
from codex_own_pr._st_locks import release_repo_lock_if_owned as release_repo_lock_if_owned
from codex_own_pr._st_locks import write_pr_state as write_pr_state
from codex_own_pr._st_pulse import _config_path as _config_path
from codex_own_pr._st_pulse import read_config as read_config
from codex_own_pr._st_pulse import reconcile_owned_ultramerge_watch_refs as reconcile_owned_ultramerge_watch_refs
from codex_own_pr._st_pulse import remove_watch_override_refs as remove_watch_override_refs
from codex_own_pr._st_pulse import write_config as write_config
from codex_own_pr._st_pulse import write_pulse as write_pulse
from codex_own_pr._st_scope import _AGENT_SCOPE_ENV_VAR as _AGENT_SCOPE_ENV_VAR
from codex_own_pr._st_scope import STATE_DIR_OVERRIDE_ENV_VAR as STATE_DIR_OVERRIDE_ENV_VAR
from codex_own_pr._st_scope import _agent_scope_identity as _agent_scope_identity
from codex_own_pr._st_scope import _agent_scope_suffix as _agent_scope_suffix
from codex_own_pr._st_scope import _atomic_write_json as _atomic_write_json
from codex_own_pr._st_scope import _read_json as _read_json
from codex_own_pr._st_scope import _repo_identity_digest as _repo_identity_digest
from codex_own_pr._st_scope import _repo_lock_digest as _repo_lock_digest
from codex_own_pr._st_scope import acquire_repo_lock as acquire_repo_lock
from codex_own_pr._st_scope import compute_repo_lock_path as compute_repo_lock_path
from codex_own_pr._st_scope import compute_state_dir as compute_state_dir
from codex_own_pr._st_scope import compute_supervisor_state_path as compute_supervisor_state_path
from codex_own_pr._st_scope import delete_supervisor_state as delete_supervisor_state
from codex_own_pr._st_scope import read_supervisor_state as read_supervisor_state
from codex_own_pr._st_scope import repo_lock_sibling_glob as repo_lock_sibling_glob
from codex_own_pr._st_scope import resolve_coordinator_agent as resolve_coordinator_agent
from codex_own_pr._st_scope import write_repo_lock_metadata as write_repo_lock_metadata
from codex_own_pr._st_scope import write_supervisor_state as write_supervisor_state
from codex_own_pr._st_watchlock import _probe_pid_started_at as _probe_pid_started_at
from codex_own_pr._st_watchlock import _ps_lstart as _ps_lstart
from codex_own_pr._st_watchlock import _read_watch_state_lock_holder as _read_watch_state_lock_holder
from codex_own_pr._st_watchlock import _release_watch_state_lock as _release_watch_state_lock
from codex_own_pr._st_watchlock import _remove_watch_state_lock as _remove_watch_state_lock
from codex_own_pr._st_watchlock import _write_watch_state_lock_holder as _write_watch_state_lock_holder
from codex_own_pr._st_watchlock import acquire_watch_state_lock as acquire_watch_state_lock
from codex_own_pr._st_watchlock import add_watch_refs as add_watch_refs
from codex_own_pr._st_watchlock import read_watch_refs as read_watch_refs
from codex_own_pr._st_watchlock import remove_watch_refs as remove_watch_refs
from codex_own_pr._st_watchlock import write_watch_refs as write_watch_refs
from codex_own_pr._st_watchrefs import _read_watch_override_provenance as _read_watch_override_provenance
from codex_own_pr._st_watchrefs import _write_raw_watch_override_refs as _write_raw_watch_override_refs
from codex_own_pr._st_watchrefs import _write_watch_override_provenance as _write_watch_override_provenance
from codex_own_pr._st_watchrefs import add_excluded_watch_refs as add_excluded_watch_refs
from codex_own_pr._st_watchrefs import add_manual_watch_override_refs as add_manual_watch_override_refs
from codex_own_pr._st_watchrefs import add_supervisor_watch_override_refs as add_supervisor_watch_override_refs
from codex_own_pr._st_watchrefs import add_watch_override_refs as add_watch_override_refs
from codex_own_pr._st_watchrefs import read_excluded_watch_refs as read_excluded_watch_refs
from codex_own_pr._st_watchrefs import read_watch_override_refs as read_watch_override_refs
from codex_own_pr._st_watchrefs import (
    reconcile_foreign_ultramerge_watch_refs as reconcile_foreign_ultramerge_watch_refs,
)
from codex_own_pr._st_watchrefs import (
    register_supervisor_watch_override_refs as register_supervisor_watch_override_refs,
)
from codex_own_pr._st_watchrefs import remove_excluded_watch_refs as remove_excluded_watch_refs
from codex_own_pr._st_watchrefs import write_excluded_watch_refs as write_excluded_watch_refs
from codex_own_pr._st_watchrefs import write_watch_override_refs as write_watch_override_refs


# The legacy ``pr_<n>.env`` mirror, in the order the writer has always emitted it:
# (field, kind). kind: "int", "epoch" (float written as an int), "bool" ("1"/"0"),
# "fingerprint" (normalised on read), "str".


# --- Watch-state lock (hstack#869) -----------------------------------------
# The six watch-ref mutate helpers below (add_/remove_* for watch, excluded,
# and override refs) are read-modify-write sequences:
# ``existing = set(read_X()); existing |= refs; write_X(sorted(existing))``.
# ``write_X`` is atomic (``_atomic_write_json`` + ``os.rename``), but the
# surrounding read->write is NOT serialized, so a ``daemon watch add`` racing
# the daemon's own watch-state write drops one update (classic lost-update).
# This dedicated lock serializes those mutations PER STATE DIR, without
# contending on the broad ``acquire_repo_lock`` (which guards unrelated
# daemon-startup / peer-enforcement work).
#
# Ported from KLLM PR #369's watch_attach_lock: mkdir-atomic acquire +
# holder.json metadata + ``os.kill`` liveness + ``ps -o lstart`` PID-reuse
# guard. KLLM held the lock at every caller site; here it is internal to the
# six helpers, so CLI / daemon / supervisor callers need no changes.


