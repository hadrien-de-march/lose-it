"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import os
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._daemon_decisions import (
    should_launch_decision,
)
from codex_own_pr._daemon_launch import (
    record_daemon_probe_failure,
)
from codex_own_pr._daemon_watchset import (
    OWNER_SCOPED_ALL_OPEN_ENV_VAR,
)
from codex_own_pr._infrastructure_gc import (
    DISK_RC_ERROR,
    PORT_RC_ERROR,
    PORT_RC_WARN,
    GCStepResult,
    discover_incident_pools,
)
from codex_own_pr.snapshots import (
    PRSnapshot,
)
from codex_own_pr.state import (
    PRState,
    add_excluded_watch_refs,
    normalize_agent_identity,
    read_watch_override_refs,
    resolve_daemon_agent,
    resolve_head_ref_owner_identity,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _should_launch(
    self: PRDaemon, pr_number: int, snapshot: PRSnapshot, state: PRState
) -> tuple[bool, str]:
    # Hard disk-pressure gate. When the most recent GC step
    # observed ``check-disk-health.sh`` rc=2 (>= refuse_pct), refuse
    # to spawn new children until the next GC step shows recovery
    # — even if the per-PR signal would otherwise green-light a
    # launch. Active children continue to run; this is the spawn
    # gate, not a kill switch. Origin: 2026-05-22 ENOSPC — the
    # daemon ate the last megabyte and bricked the host because
    # the host's per-PR signal was "looks fine, go".
    if self._gc_disk_refused:
        return False, "disk_pct_critical"
    if self._gc_ports_refused:
        return False, "ports_pct_critical"
    return should_launch_decision(
        config=self.config,
        launch_failure_cap=_seam()._LAUNCH_FAILURE_CAP,
        preflight_refusal_cap=_seam()._PREFLIGHT_REFUSAL_CAP,
        pr_number=pr_number,
        snapshot=snapshot,
        state=state,
        children_count=len(self._children),
        compute_fingerprint=_seam().compute_fingerprint,
        has_external_response=_seam().has_external_response_after,
        recover_block_anchor=self._recover_block_anchor_if_missing,
    )


def _maybe_run_gc_step(self: PRDaemon) -> None:
    """Call ``InfrastructureGC.step`` every ``gc_every_n_cycles`` polls.

    Updates refuse latches in both directions: rc=2 sets the disk/port
    latch; the next step that observes a non-refuse rc clears it. A
    probe error leaves its latch untouched so a broken environment cannot
    accidentally re-open the spawn gate during recovery.
    """
    cadence = max(0, int(self.config.gc_every_n_cycles))
    if cadence <= 0:
        return
    self._gc_cycle_count += 1
    if self._gc_cycle_count % cadence != 0:
        return
    # Attach events to a registration that may have recovered since startup.
    self._gc.daemon_id = self._registry_daemon_id
    try:
        result = self._execute_gc_step()
    except Exception as exc:  # noqa: BLE001 — GC must not crash the daemon
        _seam().logger.warning("InfrastructureGC.step crashed: %s", exc)
        return
    self._log_gc_docker_result(result)
    self._log_gc_worktree_result(result)
    self._update_gc_port_latch(result)
    self._update_gc_disk_latch(result)


def _execute_gc_step(self: PRDaemon) -> GCStepResult:
    return self._gc.step(
        pool_dirs=discover_incident_pools(),
        lock_tmpdir="/tmp",
        disk_check_path=os.path.expanduser("~"),
        incident_ttl_days=int(self.config.gc_incident_ttl_days),
        incident_max_gb=float(self.config.gc_incident_max_gb),
        disk_refuse_pct=int(self.config.gc_disk_refuse_pct),
        disk_warn_pct=int(self.config.gc_disk_warn_pct),
        lock_min_age_hours=int(self.config.gc_lock_min_age_hours),
        port_refuse_pct=int(self.config.gc_port_refuse_pct),
        port_warn_pct=int(self.config.gc_port_warn_pct),
        docker_gc_enabled=bool(self.config.gc_docker_enabled),
        docker_stale_days=int(self.config.gc_stale_docker_days),
        docker_stale_minutes=int(self.config.gc_stale_docker_minutes),
        docker_image_until_hours=int(self.config.gc_docker_image_until_hours),
        docker_allow_prefixes=list(self.config.gc_docker_allow_prefixes),
        worktree_gc_mode=str(self.config.gc_worktree_mode),
    )


def _log_gc_docker_result(self: PRDaemon, result: GCStepResult) -> None:
    # Log the docker GC outcome on EVERY cycle, BEFORE the disk-latch
    # branches below. Phase 3d runs regardless of disk state (disk-refuse
    # gates child SPAWNING, not the GC step), so the docker reap is most
    # valuable exactly on a refused/ENOSPC cycle — yet the old code logged
    # it only on the healthy ``else`` branch, hiding rc=5/6 and reaps
    # during the very scenario this phase remediates (hstack#1121 cycle-5
    # MEDIUM). ``docker_error`` is written ONLY on a real anomaly (non-zero
    # rc, OR an rc=0 keep-but-couldn't-verify such as a missing
    # ``--pull never`` probe image), so surface it regardless of rc.
    _seam().logger.info(
        "InfrastructureGC: docker_rc=%d docker_reaped=%d",
        result.docker_rc,
        result.docker_reaped,
    )
    if result.docker_error:
        _seam().logger.warning(
            "InfrastructureGC: docker GC rc=%d note: %s",
            result.docker_rc,
            result.docker_error,
        )


def _log_gc_worktree_result(self: PRDaemon, result: GCStepResult) -> None:
    # Phase 3e worktree size-cap GC: log the mode + rc on every cycle it
    # ran (mode != "off"). The per-slot would-evict / evict detail is in
    # the captured stdout tail; surface the rc and any stderr so a dryrun
    # operator can watch what enforce WOULD reap before flipping it on.
    worktree_mode = str(self.config.gc_worktree_mode)
    if worktree_mode != "off":
        tail = result.worktree_payload.get("stdout_tail", "")
        _seam().logger.info(
            "InfrastructureGC: worktree_gc mode=%s rc=%d",
            worktree_mode,
            result.worktree_rc,
        )
        # A non-zero rc means an eviction FAILED — but the CLI reports
        # those as ``[FAIL]`` lines on stdout (captured in stdout_tail)
        # with an empty stderr, so warn on rc OR stderr and include the
        # stdout tail; otherwise the failed slot/cause stays hidden.
        if result.worktree_rc != 0 or result.worktree_error:
            _seam().logger.warning(
                "InfrastructureGC: worktree GC rc=%d note=%s output:\n%s",
                result.worktree_rc,
                result.worktree_error or "(none)",
                tail,
            )
        elif worktree_mode == "dryrun" and tail:
            # The whole point of dryrun is to review the would-evict list
            # before flipping to enforce — surface it even on a clean rc=0.
            _seam().logger.info(
                "InfrastructureGC: worktree_gc dry-run candidates:\n%s",
                tail,
            )


def _update_gc_port_latch(self: PRDaemon, result: GCStepResult) -> None:
    if result.ports_rc == PORT_RC_ERROR:
        _seam().logger.warning(
            "InfrastructureGC: IPv4 port probe returned rc=3 (error) — "
            "latch state preserved (refused=%s): %s",
            self._gc_ports_refused,
            result.ports_error or "(no stderr)",
        )
    else:
        self._gc_ports_refused = bool(result.ports_refused)
        if result.ports_refused:
            _seam().logger.warning(
                "InfrastructureGC: IPv4 ephemeral ports >= refuse_pct=%d — "
                "refusing new child spawns until next GC step shows recovery",
                self.config.gc_port_refuse_pct,
            )
        elif result.ports_rc == PORT_RC_WARN:
            _seam().logger.warning(
                "InfrastructureGC: IPv4 ephemeral port headroom warning: %s",
                result.ports_payload,
            )


def _update_gc_disk_latch(self: PRDaemon, result: GCStepResult) -> None:
    if result.disk_rc == DISK_RC_ERROR:
        # Probe ran but the underlying df command failed — we cannot
        # determine current disk state, so leave the latch as-is.
        # Clearing it on rc=3 would re-open the spawn gate against a
        # potentially full filesystem.
        _seam().logger.warning(
            "InfrastructureGC: disk probe returned rc=3 (error) — "
            "latch state preserved (refused=%s)",
            self._gc_disk_refused,
        )
        return
    self._gc_disk_refused = bool(result.disk_refused)
    if result.disk_refused:
        _seam().logger.warning(
            "InfrastructureGC: disk pct >= refuse_pct=%d (path=%s) — "
            "refusing new child spawns until next GC step shows recovery",
            self.config.gc_disk_refuse_pct,
            os.path.expanduser("~"),
        )
    else:
        _seam().logger.info(
            "InfrastructureGC: disk rc=%d ports_rc=%d incidents_pools=%d lock_rc=%d",
            result.disk_rc,
            result.ports_rc,
            len(result.incidents_results),
            result.lock_rc,
        )


def _is_owner_scoped(self: PRDaemon) -> bool:
    """True when this daemon partitions PR ownership by its agent identity.

    hstack#1051: owner-scoping is an EXPLICIT mode (operator
    ``--owner-scoped`` / supervisor children) read from the env that the
    start path sets or strips deterministically — never silently inherited
    from a session/worktree shell. When False (the default ``--all-open``
    universal daemon), the daemon owns EVERY open PR and the per-PR writer
    lease — not agent identity — arbitrates concurrent writers.
    """
    return os.environ.get(OWNER_SCOPED_ALL_OPEN_ENV_VAR) == "1"


def _ultramerge_owner_filter_enabled(self: PRDaemon) -> bool:
    """Filter ultramerge discovery unless this is the universal daemon.

    Explicit-ref daemons have ``all_open=False`` and still enforce the
    cross-agent boundary even though ``_is_owner_scoped`` is reserved for
    supervisor/``--owner-scoped`` all-open children.  Therefore only the
    explicit universal contract — ``all_open`` without owner scoping —
    may discover every owner's ultramerge PR.
    """
    return not (self.config.all_open and not self._is_owner_scoped())


def _check_cross_agent_pr_boundary(self: PRDaemon, pr_number: int) -> bool:
    # hstack#1051: a UNIVERSAL ``--all-open`` daemon (NOT owner-scoped)
    # owns EVERY open PR by design. The cross-agent boundary REFUSAL
    # (hstack#320) is bypassed in this mode: the per-PR writer lease
    # (keyed by PR number, shared across the codex + Claude daemons) is
    # the real anti-stomp guard, so two daemons can never both write the
    # same PR regardless of which agent's branch it is. The fail-closed
    # boundary stays fully in force for OWNER-SCOPED daemons (explicit
    # ``--owner-scoped`` / supervisor children) which DO partition PRs by
    # identity and must not cross into a peer agent's branch.
    if self.config.all_open and not self._is_owner_scoped():
        return True
    # ``add_excluded_watch_refs`` and ``resolve_daemon_agent`` are
    # passed through daemon's globals so test monkeypatches like
    # ``monkeypatch.setattr(daemon_module, "resolve_daemon_agent",
    # ...)`` reach the helper. ``run_subprocess`` is wired to
    # ``daemon_module.subprocess.run`` for the same reason.
    # hstack#372 (QTP#1738): the helper now fail-CLOSES on any
    # probe failure, calling ``_record_cross_agent_probe_failure``
    # to persist ``daemon_block_reason`` + a retry backoff so the
    # caller doesn't re-probe every poll.
    return _seam().check_cross_agent_pr_boundary(
        pr_number,
        self.config.repo_root,
        self.config.state_dir,
        resolve_daemon_agent,
        add_excluded_watch_refs,
        read_watch_override_refs,
        self._record_cross_agent_probe_failure,
        run_subprocess=subprocess.run,
    )


def _record_cross_agent_probe_failure(self: PRDaemon, pr_number: int, reason: str) -> None:
    record_daemon_probe_failure(
        self.config.state_dir,
        self.config.interval,
        pr_number,
        reason,
    )


def _direct_finish_owner_check(self: PRDaemon, snapshot: PRSnapshot) -> bool:
    """Re-check branch ownership before daemon-side finish mutations.

    Unlike the general launch boundary, this check deliberately ignores
    ``watch_override_refs``. An override may authorize an LLM session, but
    it cannot authorize the daemon's no-LLM defer/comment/finish path.
    Universal daemons retain their explicit all-owner contract.
    """
    if self.config.all_open and not self._is_owner_scoped():
        return True
    daemon_owner = normalize_agent_identity(
        resolve_daemon_agent(self.config.repo_root, default="")
    )
    branch_owner = resolve_head_ref_owner_identity(
        snapshot.head_ref,
        repo_root=self.config.repo_root,
    )
    if daemon_owner and branch_owner == daemon_owner:
        return True
    _seam().logger.warning(
        "cross_agent_pr_skip pr=%d branch_owner=%s daemon_agent=%s "
        "head_ref=%s source=direct_finish_owner_check",
        snapshot.number,
        branch_owner or "unresolved",
        daemon_owner or "unresolved",
        snapshot.head_ref or "<empty>",
    )
    return False
