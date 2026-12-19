"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import os
import sqlite3
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr.state import (
    is_expected_missing_hstack,
    note_optional_hstack_unavailable,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _setup_gh_config_dir(self: PRDaemon) -> None:
    """Pin an isolated ``GH_CONFIG_DIR`` for this daemon (hstack#870).

    Symmetric with the bash daemon's ``_setup_daemon_gh_config``.
    Degrades (skips) when ``repo_root`` or the helper is absent —
    mirrors ``_check_source_freshness`` — but bails (``SystemExit``)
    on a genuine setup failure (unknown org / account not logged in /
    gh error) so a mis-accounted daemon never starts and thrashes a
    peer daemon's global active account.
    """
    repo_root = self.config.repo_root
    helper = _gh_config_helper(repo_root)
    if helper is None:
        return
    gh_config_dir = _resolve_gh_config_dir(repo_root, helper)
    os.environ["HSTACK_GH_CACHE_DISABLE"] = "1"
    _seam().logger.info(
        "gh-config isolation: GH_CONFIG_DIR=%s; disabled gh-cache so "
        "reads use the isolated config (hstack#870)",
        gh_config_dir,
    )


def _gh_config_helper(repo_root: str) -> Path | None:
    """The bash setup helper under ``repo_root``, or ``None`` (warned) when isolation is skipped."""
    if not repo_root:
        _seam().logger.warning(
            "gh-config isolation skipped: empty repo_root in DaemonConfig"
        )
        return None
    helper = Path(repo_root) / "scripts" / "setup-daemon-gh-config.sh"
    if not helper.is_file():
        _seam().logger.warning(
            "gh-config isolation skipped: helper not found at %s "
            "(downgraded — fix the sync)",
            helper,
        )
        return None
    return helper


def _resolve_gh_config_dir(repo_root: str, helper: Path) -> Path:
    """Set up the dir via the Python wrapper, or the same bash helper when the wrapper is unavailable."""
    try:
        from hstack.daemon_gh_config import (
            GHConfigDirError,
            setup_gh_config_dir,
        )
    except ImportError as exc:
        # The bash helper below is the SAME canonical implementation, so
        # the fallback is complete either way. Only the EXPECTED
        # vendored-mode miss (``hstack`` tree absent) logs quietly
        # once-per-process (hstack#1050); a present-but-broken
        # ``hstack.daemon_gh_config`` (missing transitive dep, removed
        # symbol) stays loud so a genuinely broken install is not silenced
        # as "vendored mode" (hstack#1055 — #1053 review MEDIUM).
        if is_expected_missing_hstack(exc):
            note_optional_hstack_unavailable("gh-config isolation", exc)
        else:
            _seam().logger.warning(
                "gh-config isolation wrapper import failed unexpectedly "
                "(%s: %s); falling back to the bash helper",
                type(exc).__name__,
                exc,
            )
        return _run_gh_config_helper(helper, repo_root)
    try:
        return setup_gh_config_dir(repo_root=Path(repo_root))
    except GHConfigDirError as exc:
        _seam().logger.error(
            "daemon refusing to start: gh-config isolation failed "
            "(rc=%d): %s",
            exc.exit_code,
            exc,
        )
        raise SystemExit(exc.exit_code) from exc


def _run_gh_config_helper(helper: Path, repo_root: str) -> Path:
    """Run the bash helper; any failure refuses the start (``SystemExit``). Exports ``GH_CONFIG_DIR``."""
    try:
        proc = subprocess.run(
            ["bash", str(helper), repo_root], capture_output=True, text=True, timeout=60, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _seam().logger.error(
            "daemon refusing to start: gh-config isolation helper "
            "failed (%s: %s)",
            type(exc).__name__,
            exc,
        )
        raise SystemExit(8) from exc
    gh_config_dir = _gh_config_dir_from(proc)
    os.environ["GH_CONFIG_DIR"] = gh_config_dir
    return Path(gh_config_dir)


def _gh_config_dir_from(proc: subprocess.CompletedProcess[str]) -> str:
    """The helper's printed GH_CONFIG_DIR; a non-zero rc or an empty answer refuses the start."""
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "(no diagnostic)"
        _seam().logger.error(
            "daemon refusing to start: gh-config isolation helper "
            "failed (rc=%d): %s",
            proc.returncode,
            detail,
        )
        raise SystemExit(proc.returncode)
    gh_config_dir = proc.stdout.strip()
    if not gh_config_dir:
        _seam().logger.error(
            "daemon refusing to start: gh-config isolation helper "
            "printed no GH_CONFIG_DIR path"
        )
        raise SystemExit(8)
    return gh_config_dir


def _check_source_freshness(self: PRDaemon) -> None:
    """Refuse to start on a stale source tree (Phase 2b).

    This gate is the SECOND line of defence — the bash launcher
    (``codex-own-pr-daemon.sh``) runs the canonical gate BEFORE
    ``exec python3 -m codex_own_pr daemon ...`` so any fast-forward
    pull happens before the Python interpreter loads the daemon
    modules (hstack#907). By the time THIS Python-side check runs,
    the daemon modules are already imported; an auto-pull from
    here would update files on disk without re-loading them and
    the daemon would still run the stale code.

    We therefore default to ``refuse`` (no auto-pull) and rely on
    the bash launcher for ``pull``-mode semantics. Direct
    ``python3 -m codex_own_pr daemon`` callers that bypass the
    bash launcher still get the original loud refuse-on-stale
    behaviour. Set ``HSTACK_DAEMON_AUTO_PULL=1`` only if you
    understand the in-process-import implication above.

    The helper is the canonical
    ``scripts/check-daemon-source-freshness.sh`` shipped alongside
    this module; if missing (e.g. mid-sync downstream), we log a
    warning and continue — a missing gate is itself worth fixing,
    but not worth blocking the daemon over.
    """
    mode = "pull" if os.environ.get("HSTACK_DAEMON_AUTO_PULL", "").strip() == "1" else "refuse"
    rc = self._run_freshness_probe(mode=mode, context="refusing to start")
    if rc is None or rc == 0:
        return
    raise SystemExit(7)


def _run_freshness_probe(self: PRDaemon, *, mode: str, context: str) -> int | None:
    """Run the canonical source-freshness helper; return its rc.

    Shared by the one-shot startup gate (``_check_source_freshness``,
    which raises ``SystemExit(7)`` on a non-zero rc) and the periodic
    in-loop re-check (``_maybe_run_freshness_check``, which self-
    terminates). Returns ``None`` when the check cannot run at all
    (empty ``repo_root`` or the helper is missing mid-sync) — both are
    warned and treated as non-fatal, exactly as the original startup
    gate did. A timeout is treated as a stale-refusal (rc 7) so a hung
    probe never silently passes. ``context`` only flavours the log line.
    """
    repo_root = self.config.repo_root
    script = _freshness_script(repo_root)
    if script is None:
        return None
    try:
        proc = subprocess.run(
            ["bash", str(script), repo_root, mode], capture_output=True, text=True, timeout=60.0, check=False,
        )
    except subprocess.TimeoutExpired:
        _seam().logger.error("daemon %s: freshness check timed out after 60s in %s", context, repo_root)
        return 7
    if proc.returncode != 0:
        _seam().logger.error(
            "daemon %s: freshness check rc=%d in %s\n"
            "stdout:\n%sstderr:\n%s",
            context, proc.returncode, repo_root, proc.stdout, proc.stderr,
        )
    return proc.returncode


def _freshness_script(repo_root: str) -> Path | None:
    """The freshness helper under ``repo_root``, or ``None`` (warned) when the check cannot run."""
    if not repo_root:
        _seam().logger.warning(
            "freshness check skipped: empty repo_root in DaemonConfig"
        )
        return None
    script = Path(repo_root) / "scripts" / "check-daemon-source-freshness.sh"
    if not script.is_file():
        _seam().logger.warning(
            "freshness check skipped: helper not found at %s "
            "(downgraded check — fix the sync)",
            script,
        )
        return None
    return script


def _maybe_run_freshness_check(self: PRDaemon) -> bool:
    """Re-run the source-freshness gate every N polls; shut down if stale.

    hstack#1122 follow-up 1: the startup freshness gate is one-shot, so a
    daemon whose checkout goes stale mid-run (origin/main advanced) keeps
    executing stale code and holding leases until restart. This re-runs the
    canonical helper in **refuse** mode (NEVER auto-pull — the daemon
    modules are already imported, so an in-process pull would run stale code
    against fresh files) on a cadence and triggers a graceful shutdown on a
    non-zero rc, so the ``finally`` block releases every held PR-writer
    lease. Returns True when the loop should exit.

    Unlike the self-orphan gate this is NOT limited to supervised children:
    a standalone daemon on a stale checkout is just as dangerous.
    """
    cadence = max(0, int(self.config.freshness_recheck_every_n_cycles))
    if cadence <= 0:
        return False
    self._freshness_cycle_count += 1
    if self._freshness_cycle_count % cadence != 0:
        return False
    rc = self._run_freshness_probe(mode="refuse", context="self-terminating")
    if rc is None or rc == 0:
        return False
    _seam().logger.warning(
        "Daemon source went stale mid-run (freshness rc=%d) — shutting "
        "down and releasing all held PR-writer leases so a fresh daemon "
        "can restart on current code (hstack#1122 follow-up).",
        rc,
    )
    self._shutdown = True
    return True


def _register_with_registry(self: PRDaemon) -> None:
    try:
        from hstack.registry import Registry

        _register_daemon_row(self, Registry())
    except ImportError as exc:
        if is_expected_missing_hstack(exc):
            # Vendored/consumer-repo mode: the ``hstack`` package tree is
            # not on sys.path. Expected, graceful, quiet (hstack#1050) —
            # registry visibility is a dashboard-join enhancement; the
            # daemon's own JSON state plus on-disk repo-lock discovery
            # (hstack#1049) keep ``daemon status`` working without it.
            # Routed through the once-per-process notice so repeated
            # PRDaemon constructions (status loops, dashboard collectors)
            # don't re-spam.
            note_optional_hstack_unavailable("registry", exc)
        else:
            # ``hstack.registry`` IS present but its import failed for
            # another reason (missing transitive dep, removed symbol).
            # That is NOT the expected vendored-mode condition (hstack#1055
            # — #1053 review MEDIUM), so keep the loud diagnostic rather
            # than silencing a genuinely broken install as "vendored".
            _warn_registry_failure(exc)
        self._registry_daemon_id = None
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        # Genuine runtime failure (corrupt DB, locked SQLite, …): this is
        # NOT the expected vendored-mode condition, so keep it loud.
        _warn_registry_failure(exc)
        self._registry_daemon_id = None


def _warn_registry_failure(exc: BaseException) -> None:
    _seam().logger.warning(
        "registry: register_daemon failed — visibility degraded: %s: %s",
        type(exc).__name__,
        exc,
    )


def _register_daemon_row(self: PRDaemon, registry: Any) -> None:
    """Register this daemon and remember its id, repo prefix and instance."""
    # hstack#634 defect 2: ``repo_env_prefix`` + ``agent`` are now
    # real ``DaemonConfig`` fields populated at ``cmd_daemon_start``
    # (and round-tripped through ``write_config``/``read_config``).
    # Use them directly — the prior ``try/except AttributeError``
    # silently defaulted every codex daemon to the same
    # ``(codex, "", "")`` triple, so Phase 2c peer-enforcement
    # yielded all-but-one supervised child via ``SystemExit(0)``
    # before logging, producing the silent supervisor flap.
    repo_prefix = self.config.repo_env_prefix.lower()
    watch_mode = "all_open" if self.config.all_open else "scoped"
    watch_refs: list[int] = []
    try:
        watch_refs = list(self.config.watch_refs or [])
    except AttributeError:
        watch_refs = []
    instance = self.config.agent
    self._registry_daemon_id = registry.register_daemon(
        executor="codex",
        repo_prefix=repo_prefix,
        repo_root=self.config.repo_root,
        pid=os.getpid(),
        instance=instance,
        watch_mode=watch_mode,
        watch_refs=watch_refs,
        interval_s=float(self.config.interval),
    )
    self._registry_repo_prefix = repo_prefix
    self._registry_instance = instance
    _seam().logger.info(
        "registry: registered daemon_id=%d", self._registry_daemon_id
    )
