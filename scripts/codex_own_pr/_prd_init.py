"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from typing import TYPE_CHECKING

from codex_own_pr._child_runtime import _read_runtime_pid_pgid as _read_runtime_pid_pgid
from codex_own_pr._child_runtime import _reassign_pr_writer_lease_to_pid as _reassign_pr_writer_lease_to_pid
from codex_own_pr._child_runtime import list_child_runtime_prs as list_child_runtime_prs
from codex_own_pr._daemon_cross_agent import check_cross_agent_pr_boundary as check_cross_agent_pr_boundary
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
    InfrastructureGC,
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
)
from codex_own_pr.state import compute_repo_lock_path as compute_repo_lock_path
from codex_own_pr.state import read_excluded_watch_refs as read_excluded_watch_refs
from codex_own_pr.state import read_pr_state as read_pr_state
from codex_own_pr.state import read_watch_refs as read_watch_refs
from codex_own_pr.state import release_repo_lock_if_owned as release_repo_lock_if_owned
from codex_own_pr.state import write_pr_state as write_pr_state
from codex_own_pr.state import write_pulse as write_pulse

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def __init__(
    self: PRDaemon,
    config: DaemonConfig,
    *,
    enforce_source_freshness: bool = True,
    startup_side_effects: bool = True,
) -> None:
    self.config = config
    self._children: ChildMap = ChildMap()
    self._shutdown = False
    # ``hstack.registry`` is the SQLite-backed source-of-truth for
    # cross-daemon visibility. The codex daemon ALSO writes its
    # legacy per-PR JSON state files; the registry adds heartbeat
    # / liveness signal the dashboard can join against. Failures
    # land in the log; the daemon's own work continues.
    self._registry_daemon_id: int | None = None
    self._registry_repo_prefix: str = ""
    self._registry_instance: str = ""
    if startup_side_effects:
        _run_startup_side_effects(self, enforce_source_freshness=enforce_source_freshness)
    _init_gc_state(self)
    _init_sidecar_state(self)


def _run_startup_side_effects(self: PRDaemon, *, enforce_source_freshness: bool) -> None:
    """Kill-switch, gh-config isolation, freshness gate, registry and single-canonical checks, in order."""
    # Operator kill-switch (hstack#1471): refuse to start when EITHER the
    # ENV VAR is set OR the disable SENTINEL FILE already exists. Checked
    # FIRST — before ``_setup_gh_config_dir`` and any gh/fetch/freshness
    # spend — so a daemon a supervisor starts DIRECTLY with the switch
    # already engaged does no work before refusing. The ENV VAR is a
    # STARTUP-ONLY refusal (a running process's environment is IMMUTABLE);
    # the sentinel FILE is ALSO the RUNTIME control re-read each poll by
    # ``_killswitch_engaged``.
    self._refuse_start_if_disabled()
    # Per-daemon gh-config isolation (hstack#870). MUST precede the
    # freshness check (which shells git, and git may use ``gh auth
    # git-credential``) and every later gh call, so this daemon pins
    # its own GH_CONFIG_DIR and a peer daemon's ``gh auth switch``
    # (a different repo's daemon under a different account) can never
    # flip our active account. Symmetric with the bash daemon's
    # ``_setup_daemon_gh_config``.
    self._setup_gh_config_dir()
    # Phase 2b freshness gate: refuse to start when the daemon's
    # source tree is behind ``origin/main``. Mirrors the bash
    # daemon's ``cmd_start`` gate. MUST run before any registry
    # write so a stale daemon does not poison the dashboard with
    # a "started" record it cannot honor.
    if enforce_source_freshness:
        self._check_source_freshness()
    self._register_with_registry()
    # Phase 2c: enforce single canonical daemon per (executor,
    # repo_prefix, instance). May raise SystemExit(0) when a live
    # canonical peer is already serving this slot.
    self._enforce_single_canonical()


def _init_gc_state(self: PRDaemon) -> None:
    """Infrastructure-GC counters, latching refusal gates and the GC driver."""
    # Infrastructure GC (Phase 3a/3b/3c). Counter increments every
    # poll; ``step`` runs when it crosses the configured cadence.
    # ``_gc_disk_refused`` / ``_gc_ports_refused`` are latching gates:
    # once a GC step observes critical disk or IPv4 ephemeral-port
    # exhaustion, ``_should_launch`` refuses to spawn new children until
    # the next successful probe shows recovery.
    self._gc_cycle_count: int = 0
    self._freshness_cycle_count: int = 0
    self._gc_disk_refused: bool = False
    self._gc_ports_refused: bool = False
    self._gc: InfrastructureGC = InfrastructureGC(
        scripts_dir=self._resolve_scripts_dir(),
        registry_factory=self._registry_factory,
        daemon_id=self._registry_daemon_id,
    )


def _init_sidecar_state(self: PRDaemon) -> None:
    """Fleet-step cadence and the meta-fix / fleet sidecar back-off state (hstack#909)."""
    # Phase 4 fleet-step cadence: run cross-PR orchestration every
    # ``HSTACK_DAEMON_FLEET_EVERY_N_CYCLES`` polls (default 5).
    # Counter starts at 0 so the FIRST poll triggers a fleet step
    # — operators restarting the daemon expect immediate
    # duplicate-release / cross-org-close detection.
    self._fleet_cycle_count = 0
    self._fleet_gh_repo: str | None = None
    # hstack#909: sidecar (meta-fix + fleet) degradation tracking.
    # Bounded retry with exponential backoff after a timeout/import
    # error so a permanently broken sidecar can't burn the full
    # 120s timeout every poll and stall PR ownership. The state is
    # monotonic-clock based (immune to wall-clock jumps) and reset
    # to baseline on each successful step.
    self._meta_fix_skip_until_monotonic: float = 0.0
    self._meta_fix_consecutive_failures: int = 0
    self._meta_fix_degraded_reason: str = ""
    self._fleet_skip_until_monotonic: float = 0.0
    self._fleet_consecutive_failures: int = 0
    self._fleet_degraded_reason: str = ""
