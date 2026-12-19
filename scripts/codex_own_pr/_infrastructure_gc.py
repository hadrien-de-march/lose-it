"""Per-poll infrastructure GC step for the codex own-pr daemon.

Wraps the Phase 3a/3b/3c helpers (``check-disk-health.sh``,
``check-ip-port-headroom.sh``, ``gc-stale-incidents.sh``,
``gc-stale-worktree-locks.sh``) into a
single ``InfrastructureGC.step`` the daemon calls every N polls.

Origin: 2026-05-22 ENOSPC incident — ``.incidents/`` archives grew to
322 GB and ate 100% of the host's data volume. The daemon happily
kept spawning sessions onto a filesystem that could not absorb a
single git checkout. This module is the daemon's self-defense: it
periodically GCs its own debris and refuses to spawn new sessions
when the disk is critical.
"""

from __future__ import annotations

import json
import logging
import os as os  # Phase helpers and consumer patches use the original module binding.
import sqlite3
import subprocess as subprocess
import sys as sys  # Optional phases retain the original interpreter binding.
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from hstack.registry import Registry

logger = logging.getLogger("codex_own_pr.daemon")


class _SubprocessRunner(Protocol):
    """Structural type matching ``subprocess.run`` so tests can inject a fake.

    The protocol is intentionally narrow — only the call shape the
    helpers actually use (``capture_output``, ``text``, ``check``,
    ``timeout``) — so a test double can be a plain function without
    matching every kwarg of ``subprocess.run``.
    """

    def __call__(
        self,
        args: list[str],
        *,
        capture_output: bool = ...,
        text: bool = ...,
        check: bool = ...,
        timeout: float | None = ...,
    ) -> subprocess.CompletedProcess[str]: ...

# Exit codes (mirrored from the bash helpers — duplicated here so a
# typo in one place doesn't silently flip a "warn" outcome into a
# "refuse" outcome).
DISK_RC_HEALTHY = 0
DISK_RC_WARN = 1
DISK_RC_REFUSE = 2
DISK_RC_ERROR = 3
PORT_RC_HEALTHY = 0
PORT_RC_WARN = 1
PORT_RC_REFUSE = 2
PORT_RC_ERROR = 3

# Per-helper subprocess wall-clock cap. The helpers do real I/O
# (``du -sk`` on a multi-GB pool can take a while), but no individual
# step should burn more than this in the common path. If it does, kill
# the helper and let the next cycle retry — the alternative is a stuck
# daemon poll.
_HELPER_TIMEOUT_SECONDS = 120.0

# Phase 3d (docker GC) gets a wider ceiling than the other helpers: the
# first cleanup after a long leak can delete tens of GB across image /
# builder / volume prunes, and the mtime probe spawns a throwaway alpine
# per batch. Steady-state runs are fast, but the one-shot catch-up I/O
# can legitimately exceed the 120s cap. If it blows even this, kill it
# and let the next cycle retry — a stuck poll is worse than a slow sweep.
_DOCKER_HELPER_TIMEOUT_SECONDS = 600.0

# Phase 3e (worktree size-cap) sums slot sizes across the agent buckets
# before evicting — a deep ``du``-equivalent over hundreds of slots. Give
# it a generous ceiling; a timeout yields rc=5 and is retried next cycle.
_WORKTREE_HELPER_TIMEOUT_SECONDS = 300.0


@dataclass
class IncidentGCResult:
    """One pool's outcome from ``gc-stale-incidents.sh``."""

    pool: str
    payload: dict[str, object] = field(default_factory=dict)
    rc: int = 0
    error: str = ""


@dataclass
class GCStepResult:
    """Aggregate outcome of one ``InfrastructureGC.step`` invocation."""

    disk_rc: int = DISK_RC_HEALTHY
    disk_payload: dict[str, object] = field(default_factory=dict)
    disk_error: str = ""
    ports_rc: int = PORT_RC_HEALTHY
    ports_payload: dict[str, object] = field(default_factory=dict)
    ports_error: str = ""
    incidents_results: list[IncidentGCResult] = field(default_factory=list)
    lock_payload: dict[str, object] = field(default_factory=dict)
    lock_rc: int = 0
    lock_error: str = ""
    disk_refused: bool = False
    ports_refused: bool = False
    # Phase 3d — stale docker-stack GC (hstack#1120). ``docker_rc`` is the
    # helper's exit code (0 success, 5 partial removal failure); the
    # payload carries the reaped counters + reclaimed bytes. All default
    # to "did not run" so a step with ``docker_gc_enabled=False`` (the
    # default) reports a clean no-op rather than a phantom failure.
    docker_rc: int = 0
    docker_payload: dict[str, object] = field(default_factory=dict)
    docker_error: str = ""
    # Phase 3e — worktree size-cap eviction (hstack#1221). ``worktree_rc``
    # is the ``hstack worktree gc`` exit code (0 success, 1/5 partial
    # failure); the payload carries the mode + a stdout tail (the per-slot
    # would-evict / evict lines). Defaults are "did not run" so a step with
    # ``worktree_gc_mode="off"`` (the default) reports a clean no-op.
    worktree_rc: int = 0
    worktree_payload: dict[str, object] = field(default_factory=dict)
    worktree_error: str = ""

    @property
    def docker_reaped(self) -> int:
        """Total containers + volumes reaped by Phase 3d this step.

        Reads the helper's ``reaped_total`` from the parsed JSON payload,
        defaulting to 0 when the phase did not run or the helper emitted
        no parseable count.
        """
        value = self.docker_payload.get("reaped_total", 0)
        return value if isinstance(value, int) else 0


@dataclass
class InfrastructureGC:
    """Owns the three GC helpers + the registry event-emission seam.

    Construct once per daemon; call ``step`` from ``_poll_once`` every
    N cycles. The class is stateless across calls so a restart picks
    up cleanly without persisting GC state across daemon lifetimes.
    """

    scripts_dir: Path
    registry_factory: Callable[[], Registry] | None = None
    daemon_id: int | None = None
    runner: _SubprocessRunner = subprocess.run

    def step(  # noqa: PLR0913
        self, *, pool_dirs: list[str], lock_tmpdir: str, disk_check_path: str,
        incident_ttl_days: int, incident_max_gb: float,
        disk_refuse_pct: int, disk_warn_pct: int, lock_min_age_hours: int,
        port_refuse_pct: int = 90, port_warn_pct: int = 80,
        docker_gc_enabled: bool = False, docker_stale_days: int = 5, docker_stale_minutes: int = 0,
        docker_image_until_hours: int = 120, docker_prune_networks: bool = False, docker_prune_builder: bool = True,
        docker_exclude_patterns: list[str] | None = None, docker_allow_prefixes: list[str] | None = None,
        worktree_gc_mode: str = "off",
    ) -> GCStepResult:
        """Run the GC helpers in order; emit registry events.

        Phases 3a-3c (disk health, IPv4 port headroom, ``.incidents/``
        pools, worktree locks) always run. Phase 3d (stale docker stacks,
        hstack#1120) runs only when ``docker_gc_enabled``; Phase 3e
        (worktree size-cap eviction, hstack#1221) runs only when
        ``worktree_gc_mode != "off"``.
        """
        from codex_own_pr import _infrastructure_gc_optional as optional
        from codex_own_pr import _infrastructure_gc_phases as phases

        result = GCStepResult()
        phases._disk_phase(self, result, disk_check_path, disk_refuse_pct, disk_warn_pct)
        phases._ports_phase(self, result, port_refuse_pct, port_warn_pct)
        phases._incidents_phase(self, result, pool_dirs, incident_ttl_days, incident_max_gb)
        phases._locks_phase(self, result, lock_tmpdir, lock_min_age_hours)
        optional._docker_phase(
            self, result, docker_gc_enabled, docker_stale_days, docker_stale_minutes,
            docker_exclude_patterns, docker_allow_prefixes, docker_prune_networks,
            docker_prune_builder, docker_image_until_hours,
        )
        optional._worktree_phase(self, result, worktree_gc_mode)
        return result

    def _record(self, *, kind: str, payload: dict[str, object]) -> None:
        """Best-effort registry event emission. Logs + swallows on failure."""
        if self.registry_factory is None or self.daemon_id is None:
            return
        try:
            registry = self.registry_factory()
            registry.record_daemon_event(
                self.daemon_id,
                kind=kind,
                payload=payload,
            )
        except (OSError, RuntimeError, sqlite3.Error, AttributeError) as exc:
            logger.warning(
                "registry: record_daemon_event(kind=%s) failed: %s: %s",
                kind,
                type(exc).__name__,
                exc,
            )


def _incident_pool_candidates(base: Path) -> Iterator[Path]:
    """``<root>/<slot>/.incidents`` for every slot dir under the two worktree roots, in sorted order."""
    for root_name in ("ClaudeWorktrees", "CodexWorktrees"):
        root = base / root_name
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            yield child / ".incidents"


def discover_incident_pools(
    extra_pools: list[str] | None = None,
    *,
    home: Path | None = None,
) -> list[str]:
    """Allowlist-based discovery of ``.incidents/`` pools to GC.

    Scans ``~/ClaudeWorktrees/<repo>/`` and ``~/CodexWorktrees/<repo>/``
    for direct children whose ``.incidents/`` subdir exists. The
    structure under those two roots is owned by ``worktree-claim.sh``,
    so this is safe — we never glob arbitrary user dirs. ``extra_pools``
    lets the daemon's config inject additional known pools (e.g. test
    fixtures) without widening the discovery surface.
    """
    base = home or Path.home()
    candidates: list[str] = []
    seen: set[str] = set()

    def push(path: Path) -> None:
        try:
            resolved = str(path.resolve())
        except OSError:
            return
        if resolved in seen:
            return
        if not path.is_dir():
            return
        seen.add(resolved)
        candidates.append(resolved)

    for incidents in _incident_pool_candidates(base):
        push(incidents)

    for extra in extra_pools or []:
        push(Path(extra))

    return candidates


def _parse_json_payload(stdout: str) -> dict[str, object]:
    """Parse the helper's stdout JSON, returning ``{}`` on bad output.

    A helper that exits non-zero with garbage on stdout shouldn't
    crash the daemon poll — the registry event still captures rc and
    stderr.
    """
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if isinstance(payload, dict):
        return payload
    return {}


def _format_max_gb(value: float) -> str:
    """Format ``--max-gb`` so an integer round-trip stays integral.

    ``str(50.0)`` is ``'50.0'`` which the bash helper accepts, but
    integers (50.0 → ``'50'``) yield cleaner observability — the
    registry event's ``data.max_gb`` stays a JSON int rather than
    flipping to a float across types.
    """
    if value == int(value):
        return str(int(value))
    return repr(value)
