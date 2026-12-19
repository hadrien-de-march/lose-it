"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
import time
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _enforce_single_canonical(self: PRDaemon) -> None:
    """Phase 2c — yield to a canonical peer or reap zombies.

    After registering our own row, query the registry for live
    peers on the same ``(executor, repo_prefix, instance)`` triple.
    On ``action='yielded_to_peer'`` raise ``SystemExit(0)`` cleanly
    — the canonical peer is already serving the operator's intent,
    so the parent ``cmd_start`` should treat this as success.
    On ``action='reaped_zombies'`` continue startup; we now own
    the slot.

    Fail-open: a registry import / SQLite glitch must not take
    down a daemon that would otherwise run fine. The Phase 2b
    heartbeat-freshness check is the next-line safety net.
    """
    if self._registry_daemon_id is None:
        _seam().logger.info(
            "peer-enforcement: registry unavailable at startup; "
            "skipping (heartbeat-freshness check will catch duplicates "
            "in the steady-state loop)"
        )
        return
    result = _peer_enforcement_result(self, self._registry_daemon_id)
    if result is None:
        return
    _seam().logger.info(
        "peer-enforcement: action=%s reaped_pids=%s "
        "yielded_to_peer_pid=%s note=%s",
        result.action,
        result.reaped_pids,
        result.yielded_to_peer_pid,
        result.note,
    )
    if result.action == "yielded_to_peer":
        # PeerEnforcement.enforce() already marked our row stopped
        # with reason=startup_yielded_to_peer. Exit 0 so the parent
        # cmd_start treats this as success — registering and then
        # yielding is the same as "daemon is running for this
        # triple" from the operator's POV.
        raise SystemExit(0)


def _peer_enforcement_result(self: PRDaemon, daemon_id: int) -> Any:
    """Run ``PeerEnforcement.enforce``; ``None`` (warned, fail-open) when it cannot import or raises."""
    try:
        import socket

        from hstack.registry import Registry
        from hstack.registry.peer_enforcement import PeerEnforcement
    except ImportError as exc:
        _seam().logger.warning("peer-enforcement: import failed (%s: %s); skipping", type(exc).__name__, exc)
        return None
    try:
        enforcer = PeerEnforcement(
            registry=Registry(),
            host=socket.gethostname(),
            interval_s=float(self.config.interval),
        )
        return enforcer.enforce(
            daemon_id=daemon_id,
            executor="codex",
            repo_prefix=self._registry_repo_prefix,
            instance=self._registry_instance,
        )
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        _seam().logger.warning("peer-enforcement: enforce() raised (%s: %s); failing open", type(exc).__name__, exc)
        return None


def _registry_heartbeat(self: PRDaemon) -> None:
    if self._registry_daemon_id is None:
        return
    try:
        from hstack.registry import Registry

        Registry().heartbeat(self._registry_daemon_id)
    except (OSError, LookupError, RuntimeError, sqlite3.Error) as exc:
        _seam().logger.warning(
            "registry: heartbeat failed — visibility may decay: %s: %s",
            type(exc).__name__,
            exc,
        )


def _registry_factory(self: PRDaemon) -> Any:
    """Return a fresh Registry handle, or raise.

    Used by ``InfrastructureGC`` so each event-write opens its own
    connection. Same lazy-import pattern as ``_registry_heartbeat``
    — we want the daemon to keep running even if hstack.registry is
    unavailable on a given host (degraded-but-alive).
    """
    from hstack.registry import Registry

    return Registry()


def _resolve_scripts_dir(self: PRDaemon) -> Path:
    """Locate the rendered scripts dir for this daemon's repo.

    Prefer ``<repo_root>/scripts/`` (the consumer-side rendered copy
    from ``hstack sync``); fall back to the in-canonical template
    dir derived from this module's location so the codex daemon
    running directly out of the hstack repo also finds the helpers.
    """
    consumer_scripts = Path(self.config.repo_root) / "scripts"
    if (consumer_scripts / "check-disk-health.sh").exists():
        return consumer_scripts
    # ``codex_own_pr/daemon.py`` lives at
    # ``templates/scripts/codex_own_pr/daemon.py`` (canonical) or
    # ``src/hstack/resources/templates/scripts/codex_own_pr/daemon.py``
    # (in-package). Either way, the helpers are one directory up.
    return Path(_seam().__file__).resolve().parent.parent


def _registry_mark_stopped(self: PRDaemon, reason: str) -> None:
    if self._registry_daemon_id is None:
        return
    try:
        from hstack.registry import Registry

        Registry().mark_daemon_stopped(
            self._registry_daemon_id, reason=reason
        )
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        _seam().logger.warning(
            "registry: mark_daemon_stopped failed: %s: %s",
            type(exc).__name__,
            exc,
        )


def _resolve_fleet_gh_repo(self: PRDaemon) -> str | None:
    """Resolve the ``owner/name`` slug for fleet ops; cache it.

    ``gh repo view`` is invoked from the daemon's repo root (so
    forks / multi-remote checkouts resolve to the correct slug).
    A None return means we couldn't determine the slug this cycle
    — fleet step will skip rather than guess.
    """
    if self._fleet_gh_repo is not None:
        return self._fleet_gh_repo
    try:
        completed = subprocess.run(
            ["gh", "repo", "view", "--json", "nameWithOwner",
             "--jq", ".nameWithOwner"],
            cwd=self.config.repo_root,
            capture_output=True,
            text=True,
            timeout=15.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _seam().logger.warning("fleet: could not resolve gh repo slug: %s", exc)
        return None
    if completed.returncode != 0:
        _seam().logger.warning(
            "fleet: gh repo view exited %d: %s",
            completed.returncode,
            completed.stderr.strip(),
        )
        return None
    slug = completed.stdout.strip()
    if not slug:
        return None
    self._fleet_gh_repo = slug
    return slug


def _maybe_run_fleet_step(self: PRDaemon) -> None:
    """Run one fleet-step cycle every N polls. No-op otherwise.

    Cadence: ``HSTACK_DAEMON_FLEET_EVERY_N_CYCLES`` (default 5).
    Best-effort: any exception is logged + swallowed; the per-PR
    loop continues regardless.

    hstack#909: ``ImportError`` (no module named ``hstack`` / sub-
    modules) and other permanent-shape failures trigger an
    exponential backoff so the daemon does not log "fleet step
    failed (continuing)" on every cadence tick when the import is
    going to keep failing for the same reason. A successful step
    resets the backoff to baseline.
    """
    if not self._fleet_step_due():
        return
    slug = self._resolve_fleet_gh_repo()
    if slug is None:
        return
    try:
        self._execute_fleet_step(slug)
    except ImportError as exc:
        # ImportError is a permanent-shape failure (PYTHONPATH not
        # set up, ``hstack.fleet`` not installed, …). Back off long
        # — operator action required to fix; retrying every 5
        # cycles spams the log.
        self._fleet_apply_backoff(
            f"hstack.fleet not importable: {exc}",
            base_backoff_seconds=1800,
        )
        return
    except Exception as exc:  # noqa: BLE001 — fleet step must not crash poll
        # Transient runtime failure: log + short backoff so we
        # don't burn cycles if it's wedged, but recover quickly
        # when the underlying issue clears.
        self._fleet_apply_backoff(
            f"fleet step raised {type(exc).__name__}: {exc}",
            base_backoff_seconds=60,
        )
        return
    self._reset_fleet_backoff()


def _fleet_step_due(self: PRDaemon) -> bool:
    # Bounded-retry guard: drop out without bumping the cadence
    # counter so the next eligible tick after the backoff window
    # is the SAME tick that would have fired absent the backoff.
    now = time.monotonic()
    if now < self._fleet_skip_until_monotonic:
        return False
    try:
        every_n_raw = os.environ.get(
            "HSTACK_DAEMON_FLEET_EVERY_N_CYCLES", "5"
        ).strip()
        every_n = max(1, int(every_n_raw) if every_n_raw.isdigit() else 5)
    except ValueError:
        every_n = 5
    self._fleet_cycle_count += 1
    if self._fleet_cycle_count % every_n != 1:
        # Modulo on `% every_n != 1` ensures the FIRST tick (count=1)
        # always fires, then every Nth tick after. Operators
        # restarting the daemon expect immediate detection.
        return False
    return True


def _execute_fleet_step(self: PRDaemon, slug: str) -> None:
    from hstack.fleet import step as fleet_step
    from hstack.registry import Registry

    registry = Registry() if self._registry_daemon_id is not None else None
    result = fleet_step(
        repo=slug,
        registry=registry,
        daemon_id=self._registry_daemon_id,
    )
    _seam().logger.info(
        "fleet step: gh_repo=%s duplicate_groups=%d cross_org_closures=%d errors=%d",
        result.gh_repo,
        len(result.duplicates),
        len([c for c in result.cross_org_closures if c.action == "closed"]),
        len(result.errors),
    )


def _reset_fleet_backoff(self: PRDaemon) -> None:
    if self._fleet_consecutive_failures or self._fleet_degraded_reason:
        _seam().logger.info(
            "fleet step recovered after %d consecutive failure(s)",
            self._fleet_consecutive_failures,
        )
    self._fleet_consecutive_failures = 0
    self._fleet_skip_until_monotonic = 0.0
    self._fleet_degraded_reason = ""
