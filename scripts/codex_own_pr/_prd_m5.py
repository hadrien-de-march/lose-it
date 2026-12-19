"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import os
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._daemon_children import (
    check_head_changes,
    refresh_children,
    stop_all_children,
)
from codex_own_pr._daemon_runtime import setup_logging

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _run_meta_fix_step_safe(self: PRDaemon) -> None:
    """Invoke ``sys.executable -m hstack.daemon_self_fix step``.

    Wrapped in a method so tests can monkeypatch a no-op. Failure
    modes (subprocess crash, gh down, missing hstack source) are
    logged and absorbed — Phase 6 must never crash a daemon.

    hstack#909: timeouts hard-kill the child's process group (the
    subprocess may have spawned sub-processes of its own), and
    consecutive timeouts trigger exponential backoff so the daemon
    does not burn the full 120s timeout every poll on a wedged
    sidecar. The backoff window is reset to baseline on the next
    successful step.
    """
    # Bounded-retry guard: are we still in a back-off window from a
    # prior timeout / unrecoverable failure?
    now = time.monotonic()
    if now < self._meta_fix_skip_until_monotonic:
        return

    hstack_src = self._resolve_daemon_self_fix_hstack_src()
    if hstack_src is None:
        # ``_resolve_daemon_self_fix_hstack_src`` already logged
        # once per cycle. Apply a long backoff so the daemon stops
        # retrying every poll — operator action required to fix.
        self._meta_fix_apply_backoff(
            "managed hstack source not found on PYTHONPATH",
            base_backoff_seconds=1800,
        )
        return
    proc = _spawn_self_fix_step(_self_fix_env(hstack_src))
    if proc is None:
        return
    finished, stderr = _await_self_fix_step(self, proc)
    if not finished:
        return
    if proc.returncode != 0:
        _seam().logger.warning(
            "daemon_self_fix step exited rc=%d stderr=%s",
            proc.returncode,
            (stderr or "").strip()[:240],
        )
        # Non-zero rc is recoverable — don't back off.
        return
    _reset_meta_fix_backoff(self)


def _self_fix_env(hstack_src: Path) -> dict[str, str]:
    """The environment with the managed hstack ``src`` prepended to ``PYTHONPATH``."""
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(hstack_src)
        if not existing_pythonpath
        else f"{hstack_src}{os.pathsep}{existing_pythonpath}"
    )
    return env


def _spawn_self_fix_step(env: dict[str, str]) -> subprocess.Popen[str] | None:
    try:
        # ``start_new_session=True`` puts the child in its own
        # process group so a timeout-driven SIGKILL reaches every
        # descendant. Without it, ``subprocess.run`` only signals
        # the immediate child, leaving any sub-process it spawned
        # (e.g. an inner ``gh`` call hung on the network) orphaned
        # and continuing to consume the daemon's lock files / I/O
        # budget. hstack#909.
        return subprocess.Popen(  # noqa: S603 - argv constructed above
            [sys.executable, "-m", "hstack.daemon_self_fix", "step", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        _seam().logger.warning("daemon_self_fix step subprocess failed: %s", exc)
        return None


def _await_self_fix_step(self: PRDaemon, proc: subprocess.Popen[str]) -> tuple[bool, str | None]:
    """``(True, stderr)``, or ``(False, None)`` after a timeout (process group killed, back-off applied)."""
    try:
        _stdout, stderr = proc.communicate(timeout=120)
    except subprocess.TimeoutExpired:
        self._meta_fix_kill_process_group(proc)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            # The SIGKILL was already delivered to the process
            # group. If the child still hasn't been reaped after
            # 5s, the kernel is wedged (uninterruptible-disk-wait
            # in zombied descendant, ptrace lock, …) — log the
            # pid loudly so the operator can investigate rather
            # than silently leaving the wedged sidecar running
            # in the background. The PGID equals the PID under
            # ``start_new_session=True`` so no lookup is needed
            # (and the lookup would race the leader exit).
            # hstack#909 review MEDIUM + round-3 HIGH.
            _seam().logger.warning(
                "daemon_self_fix step did not reap within 5s of "
                "SIGKILL to pgid=%d (pid=%d) — wedged in kernel; "
                "the daemon proceeds but the orphaned subprocess "
                "may keep holding I/O / locks. Investigate.",
                proc.pid,
                proc.pid,
            )
        self._meta_fix_apply_backoff(
            "step subprocess timed out after 120s",
            base_backoff_seconds=300,
        )
        return False, None
    return True, stderr


def _reset_meta_fix_backoff(self: PRDaemon) -> None:
    # Success: reset the backoff state.
    if self._meta_fix_consecutive_failures or self._meta_fix_degraded_reason:
        _seam().logger.info(
            "daemon_self_fix step recovered after %d consecutive failure(s)",
            self._meta_fix_consecutive_failures,
        )
    self._meta_fix_consecutive_failures = 0
    self._meta_fix_skip_until_monotonic = 0.0
    self._meta_fix_degraded_reason = ""


def _meta_fix_apply_backoff(
    self: PRDaemon, reason: str, *, base_backoff_seconds: int
) -> None:
    """Record a failure and arm an exponential backoff window.

    Backoff doubles each consecutive failure starting from
    ``base_backoff_seconds``, capped at one hour. The first hit
    logs the reason; subsequent hits within the same backoff
    chain stay quiet so a permanently broken sidecar does not
    spam the daemon log every poll. hstack#909.
    """
    self._meta_fix_consecutive_failures += 1
    backoff_seconds = min(
        base_backoff_seconds * (2 ** (self._meta_fix_consecutive_failures - 1)),
        3600,
    )
    self._meta_fix_skip_until_monotonic = time.monotonic() + backoff_seconds
    first_hit = self._meta_fix_consecutive_failures == 1
    if first_hit or self._meta_fix_degraded_reason != reason:
        self._meta_fix_degraded_reason = reason
        _seam().logger.warning(
            "daemon_self_fix degraded: %s. Backing off %ds before retry "
            "(consecutive failures=%d). hstack#909.",
            reason,
            backoff_seconds,
            self._meta_fix_consecutive_failures,
        )


def _resolve_daemon_self_fix_hstack_src(self: PRDaemon) -> Path | None:
    """Locate managed hstack ``src`` for the Phase-6 subprocess."""
    attempted: list[str] = []
    seen: set[Path] = set()
    for label, src in _self_fix_src_candidates():
        found = _consider_self_fix_src(label, src, seen, attempted)
        if found is not None:
            return found
    _seam().logger.warning(
        "daemon_self_fix step skipped: cannot locate managed hstack "
        "source for PYTHONPATH; tried %s",
        "; ".join(attempted) if attempted else "<no candidate paths>",
    )
    return None


def _self_fix_src_candidates() -> Iterator[tuple[str, Path]]:
    """``HSTACK_REPO/src``, the managed root's checkout, then every ancestor of daemon.py -- lazily, in order."""
    hstack_repo = os.environ.get("HSTACK_REPO", "").strip()
    if hstack_repo:
        yield "HSTACK_REPO", Path(hstack_repo) / "src"
    managed_root_raw = os.environ.get("HSTACK_MANAGED_ROOT", "").strip()
    managed_root = Path(managed_root_raw) if managed_root_raw else Path.home() / ".hstack"
    yield "managed root", managed_root / "repos" / "hstack" / "src"
    probe = Path(_seam().__file__).resolve().parent
    while True:
        yield "daemon.py walk-up", probe / "src"
        if probe.parent == probe:
            break
        probe = probe.parent


def _consider_self_fix_src(label: str, src: Path, seen: set[Path], attempted: list[str]) -> Path | None:
    """``src`` when it carries ``hstack/daemon_self_fix``; otherwise record why (each path once) and ``None``."""
    resolved = src.expanduser()
    try:
        key = resolved.resolve()
    except OSError:
        key = resolved.absolute()
    if key in seen:
        return None
    seen.add(key)
    module_dir = resolved / "hstack" / "daemon_self_fix"
    if module_dir.is_dir():
        return resolved
    reason = "src dir missing" if not resolved.is_dir() else "missing hstack/daemon_self_fix"
    attempted.append(f"{label}: {resolved} ({reason})")
    return None


def _run_heal_drafts_step_safe(self: PRDaemon) -> None:
    """Invoke the canonical ``scripts/heal-open-drafts.sh`` helper.

    Wrapped in a method so tests can monkeypatch a no-op. Failure
    modes (heal script missing, gh down, transient API error) are
    logged and absorbed — draft healing must never crash the daemon.
    Idempotent at the script level: once a draft is healed it no
    longer appears in the ``is:draft`` search.
    """
    try:
        repo = self._cached_repo_slug()
    except Exception as exc:  # noqa: BLE001 — heal step must never crash daemon
        _seam().logger.warning("heal-open-drafts: repo-slug resolution failed: %s", exc)
        return
    if not repo:
        return
    heal_script = self._resolve_heal_drafts_script()
    if heal_script is None:
        return
    try:
        result = subprocess.run(
            ["bash", str(heal_script), "--repo", repo],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        _seam().logger.warning("heal-open-drafts subprocess failed: %s", exc)
        return
    if result.returncode != 0:
        _seam().logger.warning(
            "heal-open-drafts exited rc=%d stderr=%s",
            result.returncode,
            (result.stderr or "").strip()[:240],
        )


def _resolve_heal_drafts_script(self: PRDaemon) -> Path | None:
    """Locate ``scripts/heal-open-drafts.sh`` for the daemon's repo.

    Mirrors the resolution strategy used by the bash daemon's
    ``_gc_scripts_dir`` helper: prefer the claimed worktree, then
    the configured repo root, then the directory holding this
    module (lets the daemon work when invoked directly out of
    ``templates/scripts/``).
    """
    candidates: list[Path] = []
    repo_root = self.config.repo_root
    if repo_root:
        candidates.append(Path(repo_root) / "scripts" / "heal-open-drafts.sh")
    hstack_repo = os.environ.get("HSTACK_REPO", "").strip()
    if hstack_repo:
        candidates.append(Path(hstack_repo) / "scripts" / "heal-open-drafts.sh")
    candidates.append(
        Path(_seam().__file__).resolve().parent.parent / "heal-open-drafts.sh"
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _handle_signal(self: PRDaemon, signum: int, frame: Any) -> None:
    _seam().logger.info("Signal %d received, requesting shutdown", signum)
    self._shutdown = True


def _setup_logging(self: PRDaemon) -> None:
    setup_logging(self.config.state_dir)


def _refresh_children(self: PRDaemon) -> None:
    refresh_children(
        children=self._children,
        child_idle_timeout=self.config.child_idle_timeout,
        child_max_runtime=self.config.child_max_runtime,
        reap_child=_seam().reap_child,
        check_idle=_seam().check_idle,
        check_runtime=_seam().check_runtime,
        terminate_child=_seam().terminate_child,
        on_child_completed=self._on_child_completed,
    )


def _check_head_changes(self: PRDaemon) -> None:
    check_head_changes(
        children=self._children,
        fetch_snapshot=_seam().fetch_snapshot,
    )


def _stop_all_children(self: PRDaemon) -> None:
    stop_all_children(
        children=self._children,
        terminate_child=_seam().terminate_child,
    )
