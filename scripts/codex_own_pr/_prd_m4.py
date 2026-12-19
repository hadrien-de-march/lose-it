"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
import time
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr._daemon_watchset import (
    register_ultramerge_overrides,
)
from codex_own_pr.state import (
    resolve_daemon_agent,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _disable_sentinel_present(self: PRDaemon) -> bool:
    """Instance view of the module-level fail-closed sentinel check (the
    single source of truth) across BOTH sentinels. See
    ``_disable_sentinel_present`` at module scope."""
    return _seam()._disable_sentinel_present()


def _refuse_start_if_disabled(self: PRDaemon) -> None:
    """Refuse to START when the kill-switch is engaged (env var OR sentinel file).

    Both startup controls are checked HERE, as the very first startup action
    — before ``_setup_gh_config_dir`` and any gh/fetch/freshness spend — so a
    daemon a supervisor starts DIRECTLY with the switch already engaged does
    NO work before refusing (the per-poll sentinel check in
    ``_killswitch_engaged`` would only fire AFTER gh-config isolation and the
    freshness fetch have already spent):

      * ENV VARS ``OWN_PR_DISABLED=1`` / ``CODEX_OWN_PR_DISABLED=1`` /
        ``CODEX_OWN_PR_DAEMON_DISABLED=1`` (``_STARTUP_DISABLE_ENV_VARS``) —
        STARTUP-ONLY controls (a running process's environment is IMMUTABLE,
        so ``export ...=1`` can never reach an already-running daemon; they
        are deliberately NOT re-read per poll). Mirrors the bash helper's
        start-time refusal for the codex executor.
      * SENTINEL FILE (``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` / default
        ``~/.codex/codex-own-pr-daemon.disabled``) — ALSO the RUNTIME control
        re-read each poll by ``_killswitch_engaged``. Checking it HERE too
        means a child launched while the file already exists refuses before
        spending, instead of doing gh-config / fetch work and only noticing
        the sentinel on the first ``_poll_once``.

    Raises ``SystemExit(0)`` — a clean refusal matching the launcher's
    ``exit 0``, not an error. Delegates to the module-level
    ``refuse_daemon_start_if_disabled`` (also called by ``cmd_daemon_loop``
    BEFORE its gh-config/auth work) so the two never diverge.
    """
    _seam().refuse_daemon_start_if_disabled()


def _killswitch_engaged(self: PRDaemon) -> bool:
    """Operator RUNTIME kill-switch: the disable SENTINEL FILE, re-checked EVERY poll.

    The ENV VARS (``_STARTUP_DISABLE_ENV_VARS``) are NOT re-read here: a
    running process's environment is immutable, so a per-poll env re-read
    would be dead code that cannot stop a live daemon. The env var is a
    STARTUP-ONLY refusal, enforced once by
    ``_refuse_start_if_disabled`` (and by the bash launcher).

    The sentinel FILES are the runtime control that CAN be created after the
    daemon started; re-reading them at the top of each poll iteration makes
    creating one halt the loop within one cycle, so an operator can cut all
    autonomous daemon codex spend on an ALREADY-running daemon instantly. The
    paths are resolved by ``_engaged_disable_sentinel`` — shared with the
    startup refusal so the two never diverge.

      * SHARED file: ``$OWN_PR_DISABLE_FILE`` (default
        ``~/.hstack/own-pr.disabled``) — the switch that stops BOTH
        executors. Honoured HERE and not only at startup because a RUNNING
        daemon is exactly what it has to be able to stop: while this check
        read the codex-own sentinel alone, creating the shared file stopped
        the Claude loop and left this daemon polling and spending, which is
        the opposite of the one-switch-stops-both promise (round-9 review
        HIGH on hstack#1633).
      * CODEX-OWN file: ``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` (default
        ``~/.codex/codex-own-pr-daemon.disabled``).

    The warning NAMES the engaged sentinel: the two files live under
    different dotdirs, and an operator told only "the kill-switch engaged"
    cannot tell which one to remove to bring the daemon back.
    """
    engaged = _seam()._engaged_disable_sentinel()
    if engaged is None:
        return False
    scope, path = engaged
    _seam().logger.warning(
        "Operator kill-switch engaged mid-run (%s sentinel %s present or "
        "inaccessible) — shutting down and releasing all held PR-writer "
        "leases. Re-enable with: rm -f %s",
        scope,
        path,
        path,
    )
    return True


def _poll_once(self: PRDaemon) -> bool:
    """One polling iteration. Returns True when the loop should exit."""
    if _poll_must_stop(self):
        return True
    _poll_housekeeping(self)
    if _poll_watched_prs(self):
        return True
    _poll_sidecars_then_sleep(self)
    return False


def _poll_must_stop(self: PRDaemon) -> bool:
    """The kill-switch, self-orphan and freshness gates, checked first, in that order."""
    # Operator kill-switch (hstack#1471): re-check the disable SENTINEL FILE
    # EVERY poll so a file created after the daemon started halts the loop
    # promptly — the launcher and the startup env check only gate a fresh
    # START, which cannot stop work already running, and the env var (an
    # immutable startup-only control) is deliberately NOT re-read here.
    # Checked FIRST so a disabled daemon does no gh/git work this cycle; the
    # finally block releases every held lease.
    if self._killswitch_engaged():
        self._shutdown = True
        return True
    # Self-orphan gate (hstack#1122): a SUPERVISED child whose supervisor
    # died is reparented to init (PPID==1). Such a zombie loop otherwise
    # keeps polling for days, auto-claiming PRs and holding writer leases
    # that block every manual push. Detect it FIRST and shut down — the
    # finally block releases all held leases. (Gated on
    # OWN_PR_DAEMON_SUPERVISED because a non-supervised single daemon's
    # starter intentionally exits, making PPID==1 normal there.)
    if self._supervised_and_orphaned():
        _seam().logger.warning(
            "Daemon self-orphan detected: supervised child PPID==1 "
            "(supervisor died) — shutting down and releasing all held "
            "PR-writer leases (hstack#1122)."
        )
        self._shutdown = True
        return True
    # Periodic in-loop source-freshness re-check (hstack#1122 follow-up):
    # self-terminate if the checkout went stale mid-run so the daemon stops
    # running stale code and releases its held leases (refuse-mode only —
    # never an in-loop pull). Applies to standalone daemons too, not only
    # supervised ones, unlike the self-orphan gate above.
    return bool(self._maybe_run_freshness_check())


def _poll_housekeeping(self: PRDaemon) -> None:
    """Health, pulse, heartbeats, GC, reaping, child refresh, ultramerge overrides and the fleet step."""
    self._validate_repo_root_health()
    _seam().write_pulse(self.config.state_dir)
    _seam()._heartbeat_startup_claim(self.config.repo_root)
    self._registry_heartbeat()
    # Infrastructure GC step — fires every ``gc_every_n_cycles``
    # polls. Done BEFORE the per-PR loop so a critical-disk reading
    # gates ``_should_launch`` for the same cycle's children. A
    # cadence of 0 disables GC entirely (escape hatch for hosts
    # the operator wants to manage manually).
    self._maybe_run_gc_step()
    # Clear the per-cycle PR-category cache so the new poll
    # picks up label/title changes that happened since last cycle
    # (e.g. an operator adding the ``ultramerge`` label mid-flight).
    self._category_cache: dict[int, int] = {}
    # Per-cycle reap: catches the case where a sibling daemon
    # (different state_dir) died mid-loop. Cheap — single pgrep +
    # per-pid ps check. hstack#301.
    try:
        self._reap_orphan_codex_children()
    except Exception as exc:  # noqa: BLE001
        _seam().logger.warning("Per-cycle reaper failed: %s", exc)
    self._refresh_children()
    self._check_head_changes()
    _register_ultramerge_watch_refs(self)
    # Phase 4 fleet-step: cross-PR orchestration (duplicate-release
    # detection + cross-org-issue closure) every N cycles. Runs
    # BEFORE the per-PR loop so detection results can influence
    # this cycle's launch decisions in future phases. Best-effort:
    # any exception is logged and swallowed.
    self._maybe_run_fleet_step()


def _register_ultramerge_watch_refs(self: PRDaemon) -> None:
    # Auto-register same-owner ultramerge-labeled PRs into watch_refs
    # BEFORE enumerating the watch set so a freshly labeled PR is picked
    # up THIS cycle (hstack#817 / QTP #2340). The label is a velocity
    # policy, never cross-agent authorization; foreign or unresolved PRs
    # are skipped and unsafe legacy override state is removed (hstack
    # #1439). ``register_ultramerge_overrides`` already swallows the
    # EXPECTED failure mode (a ``gh`` transport
    # error) internally and returns []. Anything it still raises
    # is a genuine state-file integrity failure (corrupt /
    # unwritable ``watch_refs.json`` etc.) — NOT caught here, so
    # it surfaces loud rather than letting the poll continue with
    # a silently stale watch set. (hstack#819 round-1 MEDIUM:
    # don't mask state-file failures behind a broad except.)
    register_ultramerge_overrides(
        self.config.state_dir,
        repo_root=self.config.repo_root,
        daemon_agent=resolve_daemon_agent(
            self.config.repo_root,
            default="",
        ),
        owner_scoped=self._ultramerge_owner_filter_enabled(),
    )


def _poll_watched_prs(self: PRDaemon) -> bool:
    """Enumerate the watch set and try each PR in launch order; True when an exit condition is met."""
    watch_set = self._enumerate_watch_set()
    if self._check_exit_conditions(watch_set):
        _seam().logger.info("Exit condition met, shutting down")
        return True

    for pr_number in sorted(watch_set, key=self._launch_sort_key):
        if self._shutdown:
            break
        self._try_launch_pr(pr_number)
    return False


def _poll_sidecars_then_sleep(self: PRDaemon) -> None:
    # Phase 6 meta-fix substep — best-effort, cadence-guarded, and
    # subprocess-isolated so a detector regression cannot kill the
    # supervisor. The CLI honors its own cadence guard so calling
    # every poll cycle costs only a brief Python startup + immediate
    # return between actual detection runs.
    self._run_meta_fix_step_safe()

    # Heal open drafts: convert ANY open draft in the daemon's repo
    # to ready-for-review and stamp the ``do-not-merge`` label so a
    # slipped draft cannot silently merge after conversion. Runs every
    # poll (cheap: one ``gh pr list`` plus ready/edit/comment per
    # draft, and ``is:draft`` returns empty after the first heal).
    # The hook layer ``scripts/claude-block-dangerous.sh`` blocks
    # ``gh pr create --draft`` at the CLI; this is the authoritative
    # catch for non-CLI paths (web UI, GitHub API, MCP connector).
    # Origin: hstack#917 — doc-only no-drafts rule was bypassed.
    self._run_heal_drafts_step_safe()

    # Sleep in small increments to respond to signals quickly.
    deadline = time.time() + self.config.interval
    while time.time() < deadline and not self._shutdown:
        time.sleep(1.0)
