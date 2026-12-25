"""Orchestration loop for the codex own-pr daemon.

Polls GitHub for PR changes, decides whether to launch Codex children,
enforces timeouts/backoff, and exits when all PRs are terminal. Logic
is split across ``_daemon_*`` siblings (``_daemon_classify``,
``_daemon_completion``, ``_daemon_children``, ``_daemon_cross_agent``,
``_daemon_decisions``, ``_daemon_docker_health``, ``_daemon_launch``,
``_daemon_reaper``, ``_daemon_recovery``, ``_daemon_runtime``,
``_daemon_startup_claim``, ``_daemon_try_launch``, ``_daemon_watchset``);
the public surface (everything previously importable from
``codex_own_pr.daemon``) is re-exported here unchanged so callers
like ``cli.py`` and the test suite keep working byte-identically.
"""

from __future__ import annotations

import os
import signal
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
import time  # noqa: F401 -- tests patch time.* through this module's attribute

from codex_own_pr import (
    _prd_init,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m1,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m2,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m3,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m4,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m5,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m6,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m7,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m8,  # noqa: E402 -- PRDaemon methods (#1489)
    _prd_m9,  # noqa: E402 -- PRDaemon methods (#1489)
)
from codex_own_pr._child_runtime import _read_runtime_pid_pgid as _read_runtime_pid_pgid
from codex_own_pr._child_runtime import _reassign_pr_writer_lease_to_pid as _reassign_pr_writer_lease_to_pid
from codex_own_pr._child_runtime import list_child_runtime_prs as list_child_runtime_prs
from codex_own_pr._daemon_classify import (
    _MERGE_STATE_BLOCKED,
    BLOCKER_CHECKS,
    BLOCKER_CLASSES_ORDERED,
    BLOCKER_DAEMON,
    BLOCKER_MERGE_STATE,
    BLOCKER_REVIEW,
    BLOCKER_USER_DECISION,
    PROBE_DEGRADED,
    _ProbeDegraded,
    classify_pr_blockers,
)
from codex_own_pr._daemon_cross_agent import check_cross_agent_pr_boundary as check_cross_agent_pr_boundary
from codex_own_pr._daemon_docker_health import (
    _DOCKER_SIZE_SUFFIXES,
    _check_docker_vm_health,
    _parse_docker_size_to_bytes,
)
from codex_own_pr._daemon_reaper import (
    _collect_owned_pgids,
    _reap_orphan_codex_children,
)
from codex_own_pr._daemon_startup_claim import (
    _AUTOCLAIM_ENV,
    _heartbeat_startup_claim,
    _release_startup_claim,
    _resolve_claim_script_for_release,
)

# ``try_launch_pr`` dispatches to ``orchestrate_defer`` from
# ``codex_own_pr._daemon_orchestrate_defer`` for HIGH+ultramerge,
# mixed-ultramerge, and MEDIUM-only verdicts BEFORE spawning the LLM
# child (see ``_daemon_try_launch._run_finish_deferred_merge`` and the
# ``if orchestrate_defer(...)`` branch). The orchestrate path is
# intentionally NOT imported here — daemon.py drives the lifecycle, the
# launch module owns dispatch — but the call chain is:
# ``daemon.py:_try_launch_pr -> _daemon_try_launch.try_launch_pr ->
# _daemon_orchestrate_defer.orchestrate_defer``. Surfaced as
# reviewer-confused HIGH on QTP PR #2330 ("never imported from
# daemon.py") which read this file in isolation.
# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
# Seams: tests monkeypatch these names on this module; moved code looks them up here (#1489).
from codex_own_pr._daemon_watchset import OWNER_SCOPED_ALL_OPEN_ENV_VAR as OWNER_SCOPED_ALL_OPEN_ENV_VAR
from codex_own_pr._dmn_core import _BACKOFF_CAP as _BACKOFF_CAP
from codex_own_pr._dmn_core import _CLAIM_BACKOFF_CAP as _CLAIM_BACKOFF_CAP
from codex_own_pr._dmn_core import _CLAIM_EXHAUSTION_COMMENT_SIGIL as _CLAIM_EXHAUSTION_COMMENT_SIGIL
from codex_own_pr._dmn_core import _CLAIM_EXHAUSTION_ESCALATE_AFTER as _CLAIM_EXHAUSTION_ESCALATE_AFTER
from codex_own_pr._dmn_core import _CLAIM_EXHAUSTION_EXIT as _CLAIM_EXHAUSTION_EXIT
from codex_own_pr._dmn_core import _FOLLOWUP_TIER_BY_SEVERITY as _FOLLOWUP_TIER_BY_SEVERITY
from codex_own_pr._dmn_core import _FOLLOWUP_TITLE_TIER_RE as _FOLLOWUP_TITLE_TIER_RE
from codex_own_pr._dmn_core import _LAUNCH_FAILURE_CAP as _LAUNCH_FAILURE_CAP
from codex_own_pr._dmn_core import _PREFLIGHT_REFUSAL_CAP as _PREFLIGHT_REFUSAL_CAP
from codex_own_pr._dmn_core import _SENTINEL_FILES as _SENTINEL_FILES

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
from codex_own_pr._dmn_core import UTC as UTC
from codex_own_pr._dmn_core import _absolute_against_cwd as _absolute_against_cwd
from codex_own_pr._dmn_core import _followup_title_tier as _followup_title_tier
from codex_own_pr._dmn_core import _sentinel_engaged as _sentinel_engaged
from codex_own_pr._dmn_core import _unresolvable_component as _unresolvable_component
from codex_own_pr._dmn_core import _utc_now_iso as _utc_now_iso
from codex_own_pr._dmn_core import logger as logger
from codex_own_pr._dmn_sentinel import _STARTUP_DISABLE_ENV_VARS as _STARTUP_DISABLE_ENV_VARS
from codex_own_pr._dmn_sentinel import _disable_sentinel_present as _disable_sentinel_present
from codex_own_pr._dmn_sentinel import _engaged_disable_sentinel as _engaged_disable_sentinel
from codex_own_pr._dmn_sentinel import _resolve_disable_sentinel_path as _resolve_disable_sentinel_path
from codex_own_pr._dmn_sentinel import _resolve_shared_disable_sentinel_path as _resolve_shared_disable_sentinel_path
from codex_own_pr._dmn_sentinel import refuse_daemon_start_if_disabled as refuse_daemon_start_if_disabled
from codex_own_pr._infrastructure_gc import (
    DISK_RC_ERROR,
    DISK_RC_REFUSE,
    PORT_RC_ERROR,
    PORT_RC_REFUSE,
    PORT_RC_WARN,
    GCStepResult,
    InfrastructureGC,
    discover_incident_pools,
)
from codex_own_pr.child import (
    ChildMap,
)
from codex_own_pr.child import _writer_runtime_is_live as _writer_runtime_is_live
from codex_own_pr.child import check_idle as check_idle
from codex_own_pr.child import check_runtime as check_runtime
from codex_own_pr.child import has_active_child_runtime_for_pr as has_active_child_runtime_for_pr
from codex_own_pr.child import launch_child as launch_child
from codex_own_pr.child import reap_child as reap_child
from codex_own_pr.child import terminate_child as terminate_child
from codex_own_pr.pr_writer_lease import release_leases_held_by_pid as release_leases_held_by_pid
from codex_own_pr.pr_writer_lease import sweep_broken_pid_leases as sweep_broken_pid_leases
from codex_own_pr.snapshots import compute_fingerprint as compute_fingerprint
from codex_own_pr.snapshots import fetch_snapshot as fetch_snapshot
from codex_own_pr.snapshots import has_external_response_after as has_external_response_after
from codex_own_pr.snapshots import latest_escalation_comment as latest_escalation_comment
from codex_own_pr.state import (
    DaemonConfig,
    read_watch_override_refs,
    resolve_daemon_agent,
)
from codex_own_pr.state import compute_repo_lock_path as compute_repo_lock_path
from codex_own_pr.state import read_excluded_watch_refs as read_excluded_watch_refs
from codex_own_pr.state import read_pr_state as read_pr_state
from codex_own_pr.state import read_watch_refs as read_watch_refs
from codex_own_pr.state import release_repo_lock_if_owned as release_repo_lock_if_owned
from codex_own_pr.state import write_pr_state as write_pr_state
from codex_own_pr.state import write_pulse as write_pulse

# Re-exports kept for backward compatibility with cli.py + tests.
__all__ = [
    "_AUTOCLAIM_ENV",
    "_BACKOFF_CAP",
    "_CLAIM_BACKOFF_CAP",
    "_CLAIM_EXHAUSTION_COMMENT_SIGIL",
    "_CLAIM_EXHAUSTION_ESCALATE_AFTER",
    "_CLAIM_EXHAUSTION_EXIT",
    "_DOCKER_SIZE_SUFFIXES",
    "_LAUNCH_FAILURE_CAP",
    "_MERGE_STATE_BLOCKED",
    "_PREFLIGHT_REFUSAL_CAP",
    "_ProbeDegraded",
    "BLOCKER_CHECKS",
    "BLOCKER_CLASSES_ORDERED",
    "BLOCKER_DAEMON",
    "BLOCKER_MERGE_STATE",
    "BLOCKER_REVIEW",
    "BLOCKER_USER_DECISION",
    "DISK_RC_ERROR",
    "DISK_RC_REFUSE",
    "GCStepResult",
    "InfrastructureGC",
    "PORT_RC_ERROR",
    "PORT_RC_REFUSE",
    "PORT_RC_WARN",
    "PRDaemon",
    "PROBE_DEGRADED",
    "_check_docker_vm_health",
    "_collect_owned_pgids",
    "_heartbeat_startup_claim",
    "_parse_docker_size_to_bytes",
    "_reap_orphan_codex_children",
    "_release_startup_claim",
    "_resolve_claim_script_for_release",
    "_utc_now_iso",
    "classify_pr_blockers",
    "discover_incident_pools",
    "read_watch_override_refs",
    "resolve_daemon_agent",
    "refuse_daemon_start_if_disabled",
]


class PRDaemon:
    """Main daemon that polls PRs and launches Codex children."""

    __init__ = _prd_init.__init__

    _setup_gh_config_dir = _prd_m1._setup_gh_config_dir

    _check_source_freshness = _prd_m1._check_source_freshness

    _run_freshness_probe = _prd_m1._run_freshness_probe

    _maybe_run_freshness_check = _prd_m1._maybe_run_freshness_check

    _register_with_registry = _prd_m1._register_with_registry

    _enforce_single_canonical = _prd_m2._enforce_single_canonical

    _registry_heartbeat = _prd_m2._registry_heartbeat

    _registry_factory = _prd_m2._registry_factory

    _resolve_scripts_dir = _prd_m2._resolve_scripts_dir

    _registry_mark_stopped = _prd_m2._registry_mark_stopped

    _resolve_fleet_gh_repo = _prd_m2._resolve_fleet_gh_repo

    _maybe_run_fleet_step = _prd_m2._maybe_run_fleet_step

    _fleet_step_due = _prd_m2._fleet_step_due

    _execute_fleet_step = _prd_m2._execute_fleet_step

    _reset_fleet_backoff = _prd_m2._reset_fleet_backoff

    _fleet_apply_backoff = _prd_m3._fleet_apply_backoff

    _launch_sort_key = _prd_m3._launch_sort_key  # gitleaks:allow (an alias, not a key)

    _pr_category_priority = _prd_m3._pr_category_priority

    _classify_pr_status = _prd_m3._classify_pr_status

    _validate_repo_root_health = _prd_m3._validate_repo_root_health

    _collect_owned_pgids = _prd_m3._collect_owned_pgids

    _reap_orphan_codex_children = _prd_m3._reap_orphan_codex_children

    run_loop = _prd_m3.run_loop

    _startup_reap = _prd_m3._startup_reap

    _write_startup_ready = _prd_m3._write_startup_ready

    _disable_sentinel_path = _prd_m3._disable_sentinel_path

    _disable_sentinel_present = _prd_m4._disable_sentinel_present

    _refuse_start_if_disabled = _prd_m4._refuse_start_if_disabled

    _killswitch_engaged = _prd_m4._killswitch_engaged

    _poll_once = _prd_m4._poll_once

    _run_meta_fix_step_safe = _prd_m5._run_meta_fix_step_safe

    @staticmethod
    def _meta_fix_kill_process_group(proc: "subprocess.Popen[str]") -> None:
        """SIGKILL the subprocess's process group; tolerate races.

        With ``start_new_session=True`` the child calls ``setsid()``
        and becomes the leader of a new session AND a new process
        group whose PGID equals its PID. So we signal the group by
        ``proc.pid`` directly — calling ``os.getpgid(proc.pid)``
        first would race against the leader exiting (its descendants
        in the same group can outlive it) and silently skip the
        SIGKILL. hstack#909 round-3 review HIGH.
        """
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, PermissionError):
            # Best-effort: if the group is already gone, that's fine.
            pass

    _meta_fix_apply_backoff = _prd_m5._meta_fix_apply_backoff

    _resolve_daemon_self_fix_hstack_src = _prd_m5._resolve_daemon_self_fix_hstack_src

    _run_heal_drafts_step_safe = _prd_m5._run_heal_drafts_step_safe

    _resolve_heal_drafts_script = _prd_m5._resolve_heal_drafts_script

    _handle_signal = _prd_m5._handle_signal

    _setup_logging = _prd_m5._setup_logging

    _refresh_children = _prd_m5._refresh_children

    _check_head_changes = _prd_m5._check_head_changes

    _stop_all_children = _prd_m5._stop_all_children

    @staticmethod
    def _supervised_and_orphaned() -> bool:
        """True when this is a SUPERVISED child whose supervisor has died.

        A supervised ``_daemon-loop``'s direct parent is the long-lived
        supervisor; when it dies the kernel reparents us to init (PPID==1).
        A NON-supervised single daemon's starter exits on purpose, so PPID==1
        is normal there — hence the ``OWN_PR_DAEMON_SUPERVISED`` gate
        (hstack#1122).
        """
        return (
            os.environ.get("OWN_PR_DAEMON_SUPERVISED") == "1"
            and os.getppid() == 1
        )

    _rehome_live_writer_leases = _prd_m6._rehome_live_writer_leases

    _release_writer_leases = _prd_m6._release_writer_leases

    _collect_watch_refs = _prd_m6._collect_watch_refs

    _enumerate_watch_set = _prd_m6._enumerate_watch_set

    _filter_exhausted_refs = _prd_m6._filter_exhausted_refs

    _retire_pr = _prd_m6._retire_pr

    _recover_block_anchor_if_missing = _prd_m6._recover_block_anchor_if_missing

    _should_launch = _prd_m7._should_launch

    _maybe_run_gc_step = _prd_m7._maybe_run_gc_step

    _execute_gc_step = _prd_m7._execute_gc_step

    _log_gc_docker_result = _prd_m7._log_gc_docker_result

    _log_gc_worktree_result = _prd_m7._log_gc_worktree_result

    _update_gc_port_latch = _prd_m7._update_gc_port_latch

    _update_gc_disk_latch = _prd_m7._update_gc_disk_latch

    _is_owner_scoped = _prd_m7._is_owner_scoped

    _ultramerge_owner_filter_enabled = _prd_m7._ultramerge_owner_filter_enabled

    _check_cross_agent_pr_boundary = _prd_m7._check_cross_agent_pr_boundary

    _record_cross_agent_probe_failure = _prd_m7._record_cross_agent_probe_failure

    _direct_finish_owner_check = _prd_m7._direct_finish_owner_check

    _try_launch_pr = _prd_m8._try_launch_pr

    _maybe_intercept_step_back = _prd_m8._maybe_intercept_step_back

    _try_infra_rerun_for_launch = _prd_m8._try_infra_rerun_for_launch

    _cached_repo_slug = _prd_m8._cached_repo_slug

    _emit_ci_classification_event = _prd_m8._emit_ci_classification_event

    _check_docker_vm_health = _prd_m8._check_docker_vm_health

    _launch_for_pr = _prd_m8._launch_for_pr

    _record_launch_failure = _prd_m8._record_launch_failure

    _record_preflight_refusal = _prd_m8._record_preflight_refusal

    _on_child_completed = _prd_m8._on_child_completed

    _compute_backoff = _prd_m8._compute_backoff

    _compute_claim_backoff = _prd_m8._compute_claim_backoff

    _post_claim_exhaustion_comment = _prd_m8._post_claim_exhaustion_comment

    _check_exit_conditions = _prd_m9._check_exit_conditions

    _retire_terminal_pr = _prd_m9._retire_terminal_pr
