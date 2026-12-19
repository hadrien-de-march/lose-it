"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import json
import os
import signal
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
import time
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._daemon_decisions import (
    classify_pr_status,
)
from codex_own_pr._daemon_launch import (
    validate_repo_root_health,
)
from codex_own_pr._daemon_runtime import run_cleanup_steps
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.snapshots import (
    PRSnapshot,
)
from codex_own_pr.state import (
    PRState,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _fleet_apply_backoff(
    self: PRDaemon, reason: str, *, base_backoff_seconds: int
) -> None:
    """Mirror of ``_meta_fix_apply_backoff`` for the in-process
    fleet step. Doubles consecutive backoffs, caps at one hour,
    logs once per reason change so a permanently broken fleet
    config does not spam the daemon log. hstack#909.

    Cadence-counter rewind (review MEDIUM): the fleet step only
    fires when ``_fleet_cycle_count % every_n == 1``. The failure
    ran on a fire-tick, but the counter has ALREADY been bumped to
    a fire-tick value by ``_maybe_run_fleet_step`` before reaching
    this method. Without the rewind, when the backoff window
    clears the next ``_maybe_run_fleet_step`` call bumps the
    counter to a non-fire tick and the recovery attempt waits up
    to ``every_n - 1`` extra polls. Decrement the counter so the
    FIRST post-backoff call lands on the same fire-tick value the
    failure ran on.
    """
    self._fleet_cycle_count = max(0, self._fleet_cycle_count - 1)
    self._fleet_consecutive_failures += 1
    backoff_seconds = min(
        base_backoff_seconds * (2 ** (self._fleet_consecutive_failures - 1)),
        3600,
    )
    self._fleet_skip_until_monotonic = time.monotonic() + backoff_seconds
    first_hit = self._fleet_consecutive_failures == 1
    if first_hit or self._fleet_degraded_reason != reason:
        self._fleet_degraded_reason = reason
        _seam().logger.warning(
            "fleet step degraded: %s. Backing off %ds before retry "
            "(consecutive failures=%d). hstack#909.",
            reason,
            backoff_seconds,
            self._fleet_consecutive_failures,
        )


def _launch_sort_key(self: PRDaemon, pr_number: int) -> tuple[int, int, int, float, int]:
    """Sort key giving every tracked PR forward progress.

    Priority tiers (lowest int = drives first):

    Tier 0 — **PR-category priority**. When daemon resources are
    capped (max_concurrent_children), spend cycles on the
    highest-impact PR first. Categories, lowest = highest priority:

        0  ultramerge-labeled PRs (operator-elevated velocity)
        1  main PRs (non-follow-up authored PRs)
        2  Follow-up HIGHs from #N (most-critical deferred work)
        3  Follow-up findings from #N (mixed HIGH+MEDIUM deferral)
        4  Follow-up MEDIUMs from #N (Rule 3 MEDIUMs)
        5  Follow-up LOWs / unknown title

    Origin: KLLM 2026-05-20 — codex daemon focused on irrelevant
    MEDIUM follow-ups while critical ultramerge PRs starved.

    Tier 1 — never-attempted bucket (0) before already-tried (1)
    so a newly-added PR gets its initial shot first.

    Tier 2 — ``run_count`` ascending: FEWEST-attempts PR among
    retries goes first (starvation fix from hstack#187 r2).

    Tier 3 — ``next_retry_epoch`` so the PR closest to retrying
    takes the next slot at capacity.

    Tier 4 — ``pr_number`` final tiebreaker.
    """
    state = _seam().read_pr_state(self.config.state_dir, pr_number)
    never_attempted = (
        state.run_count == 0
        and state.last_exit == -1
        and not state.last_attempt_fingerprint
    )
    in_backoff = state.next_retry_epoch > time.time()
    category = self._pr_category_priority(pr_number)
    return (
        category,
        0 if never_attempted else 1,
        state.run_count,
        state.next_retry_epoch if in_backoff else 0.0,
        pr_number,
    )


def _pr_category_priority(self: PRDaemon, pr_number: int) -> int:
    """Return the priority tier for ``pr_number``. Lower = higher priority.

    Categories:
        0  ultramerge label
        1  main PR (no Follow-up title prefix)
        2  Follow-up HIGHs from #N
        3  Follow-up findings from #N (mixed-mode)
        4  Follow-up MEDIUMs from #N
        5  Follow-up LOWs / fallback for unknown titles

    Reads labels + title via a cached gh query — cache is scoped
    to a single poll cycle (cleared in ``_poll_once``) so multiple
    sort_key calls within one cycle don't re-query gh for the
    same PR. Without the cache, ``sorted(watch_set, key=…)``
    would invoke this helper O(n log n) times per cycle.

    On gh failure / network / parse error: return tier 5 (lowest
    priority) so a transient gh outage doesn't promote broken
    signals to first-in-queue.
    """
    # Use ``getattr`` with sentinel, not ``or {}`` — an empty dict
    # is falsy, so ``getattr(...) or {}`` would return a fresh
    # throwaway dict every call instead of the instance's cache.
    cache: dict[int, int] | None = getattr(self, "_category_cache", None)
    if cache is None:
        cache = {}
        self._category_cache = cache
    if pr_number in cache:
        return cache[pr_number]
    try:
        proc = subprocess.run(
            [gh_executable(), "pr", "view", str(pr_number), "--json", "labels,title", "--jq",
             '{labels: [.labels[].name], title: .title}'],
            capture_output=True, text=True, check=False, cwd=self.config.repo_root, timeout=10.0)
        failure = "" if proc.returncode == 0 else f"gh rc={proc.returncode}: {(proc.stderr or '').strip()[:200]}"
        if not failure:
            payload = json.loads(proc.stdout or "{}")
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        failure = f"{type(exc).__name__}: {exc}"
    if failure:
        _seam().logger.warning("PR #%d priority probe in %s failed (%s); ranking it tier 5 (lowest)",
                               pr_number, self.config.repo_root, failure)
        cache[pr_number] = 5
        return 5
    labels = payload.get("labels") or []
    if isinstance(labels, list) and "ultramerge" in labels:
        cache[pr_number] = 0
        return 0
    tier = _seam()._followup_title_tier((payload.get("title") or "").strip())
    cache[pr_number] = 1 if tier is None else tier  # None = plain main PR
    return cache[pr_number]


def _classify_pr_status(
    self: PRDaemon,
    pr_number: int,
    snapshot: PRSnapshot | None,
    state: PRState,
) -> tuple[str, str]:
    return classify_pr_status(
        config=self.config,
        pr_number=pr_number,
        snapshot=snapshot,
        state=state,
        children_keys=set(self._children),
        children_count=len(self._children),
        has_active_child_runtime=_seam().has_active_child_runtime_for_pr,
        has_external_response=_seam().has_external_response_after,
        recover_block_anchor=self._recover_block_anchor_if_missing,
        should_launch=self._should_launch,
    )


def _validate_repo_root_health(self: PRDaemon) -> None:
    validate_repo_root_health(self.config.repo_root)


def _collect_owned_pgids(self: PRDaemon) -> set[int]:
    return _seam()._collect_owned_pgids(self.config.state_dir)


def _reap_orphan_codex_children(self: PRDaemon) -> int:
    return _seam()._reap_orphan_codex_children(self.config.state_dir)


def run_loop(self: PRDaemon) -> None:
    """Main polling loop. Runs until all PRs terminal or SIGTERM."""
    repo_lock_path = _seam().compute_repo_lock_path(self.config.repo_root)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    prev_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, self._handle_signal)
    signal.signal(signal.SIGINT, self._handle_signal)
    self._setup_logging()
    _seam().logger.info("Daemon started  pid=%d  state_dir=%s", os.getpid(), self.config.state_dir)
    _startup_lease_sweep(self)
    self._startup_reap()
    self._write_startup_ready()
    try:
        _poll_until_done(self)
    finally:
        _shutdown_cleanup(self, repo_lock_path, prev_sigterm, prev_sigint)


def _startup_lease_sweep(self: PRDaemon) -> None:
    # Clear leases written by the legacy ``acquire_lease`` shape that
    # recorded the short-lived python3 subprocess PID instead of the
    # long-lived caller's. Without this sweep on startup, the next
    # poll observes those leases as dead-owner and silently
    # authorises takeovers that race the original caller.
    #
    # hstack#1163: probe-and-re-home BEFORE sweeping, same as shutdown
    # (hstack#1157). A lease inherited from a DEAD prior daemon loop looks
    # dead-owner to this sweep while its separate-session WRITER may still
    # be pushing (e.g. the prior loop's shutdown re-home FAILED and it
    # exited retaining the loop-owned lease). Re-home live writers' leases
    # to the writer pid and exclude them from the sweep; if the runtimes
    # cannot be enumerated, skip the startup sweep entirely (fail safe —
    # the dead-owner signal is unverifiable without writer probes).
    startup_protected = self._rehome_live_writer_leases()
    if startup_protected is None:
        _seam().logger.error(
            "lease-sweep: skipped on startup — per-PR child runtimes could "
            "not be enumerated, so dead-owner is not a safe sweep signal "
            "(an inherited lease's writer may still be pushing). "
            "hstack#1163."
        )
        return
    try:
        swept = _seam().sweep_broken_pid_leases(skip_pr_numbers=startup_protected)
    except OSError:
        _seam().logger.exception("lease-sweep: failed while scanning broken-PID leases")
        return
    if swept:
        _seam().logger.info("lease-sweep: moved %d broken-PID lease(s) aside", swept)
    else:
        _seam().logger.info("lease-sweep: 0 broken-PID leases found")


def _poll_until_done(self: PRDaemon) -> None:
    try:
        while not self._shutdown:
            if self._poll_once():
                break
    except KeyboardInterrupt:
        _seam().logger.info("KeyboardInterrupt received, shutting down")
    except RuntimeError:
        _seam().logger.exception("Infrastructure failure in own-pr daemon; shutting down")
        raise
    except Exception:
        # Any other uncaught exception (ImportError from a 3.11-only
        # import on macOS system python, OSError from a missing
        # path, AttributeError from a stale monkeypatch, …) must
        # land in ``daemon.log`` before the process exits — without
        # this catch the traceback prints to the parent's redirected
        # ``daemon_stderr.log`` only, which is the exact silent-death
        # mode hstack#634 defect 2 covers. Re-raise so the parent
        # ``cmd_daemon_start`` still treats the loop as failed and
        # surfaces "Daemon failed to initialize" with the diag-log
        # pointer.
        _seam().logger.exception("Unhandled exception in own-pr daemon loop; shutting down")
        raise


def _shutdown_cleanup(self: PRDaemon, repo_lock_path: Path, prev_sigterm: Any, prev_sigint: Any) -> None:
    """Stop children, release leases/claim/lock, record the stop, restore signals (runs in ``finally``)."""
    cleanup_error = run_cleanup_steps([
        ("_stop_all_children", self._stop_all_children),
        # Release writer leases AFTER children are stopped (so their
        # PIDs are dead and get swept) — hstack#1122.
        ("_release_writer_leases", self._release_writer_leases),
        ("_release_startup_claim",
         lambda: _seam()._release_startup_claim(self.config.repo_root)),
        ("release_repo_lock_if_owned",
         lambda: _seam().release_repo_lock_if_owned(repo_lock_path, os.getpid())),
    ])
    stop_reason = "exit_clean"
    if cleanup_error is not None:
        stop_reason = (
            f"cleanup_error:{type(cleanup_error).__name__}"
        )
    elif self._shutdown:
        stop_reason = "signal"
    self._registry_mark_stopped(stop_reason)
    signal.signal(signal.SIGTERM, prev_sigterm)
    signal.signal(signal.SIGINT, prev_sigint)
    _seam().logger.info("Daemon stopped")
    if cleanup_error is not None:
        raise cleanup_error


def _startup_reap(self: PRDaemon) -> None:
    """Reap orphan children from prior dead-daemon instances (hstack#301)."""
    try:
        startup_reaped = self._reap_orphan_codex_children()
        if startup_reaped:
            _seam().logger.info(
                "Startup reaper killed %d orphan codex_own_pr child(ren)",
                startup_reaped,
            )
    except Exception as exc:  # noqa: BLE001 — reaper must not crash daemon startup
        _seam().logger.warning("Startup reaper failed (continuing): %s", exc)


def _write_startup_ready(self: PRDaemon) -> None:
    """Mark daemon ready by writing pid to ``startup.ready``."""
    ready_path = os.path.join(self.config.state_dir, "startup.ready")
    with open(ready_path, "w") as f:
        f.write(str(os.getpid()))


def _disable_sentinel_path(self: PRDaemon) -> str:
    """Resolve the CODEX-OWN kill-switch SENTINEL FILE path.

    ``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` overrides the default
    ``~/.codex/codex-own-pr-daemon.disabled``. This is the SINGLE source of
    truth for both the STARTUP refusal (``_refuse_start_if_disabled``) and
    the per-poll RUNTIME check (``_killswitch_engaged``), so the two can
    never resolve the file differently.

    It resolves ONE of the two sentinels; ``_engaged_disable_sentinel``
    answers WHICH of them is engaged (the shared one included).
    """
    return _seam()._resolve_disable_sentinel_path()
