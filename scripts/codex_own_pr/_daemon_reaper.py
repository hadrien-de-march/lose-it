"""Orphan-codex-children reaper for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._reap_orphan_codex_children`` and
``PRDaemon._collect_owned_pgids`` are thin wrappers over these
module-level helpers.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess

from codex_own_pr.child import _read_runtime_pid_pgid, _runtime_dir

logger = logging.getLogger("codex_own_pr.daemon")


def _entry_pgid(state_dir: str, entry: str) -> int | None:
    """The pgid a ``children/pr-<num>`` entry recorded, or None (not a PR entry, unreadable, unset)."""
    if not entry.startswith("pr-"):
        return None
    try:
        pr_number = int(entry[3:])
    except ValueError:
        return None
    try:
        _pid, pgid = _read_runtime_pid_pgid(
            _runtime_dir(state_dir, pr_number)
        )
    except OSError:
        return None
    return pgid


def _collect_owned_pgids(state_dir: str) -> set[int]:
    """Return the set of pgids recorded in this daemon's state_dir.

    Children record their pgid in
    ``<state_dir>/children/pr-<num>/active-child.{meta,state}``
    at launch time. The reaper uses this set as its ownership
    scope — only candidates whose pgid is in here will be
    reaped. Cross-repo daemons have different state_dirs, so
    this is an exact ownership check independent of any
    path-substring pattern.

    hstack#344 round-4 redesign.
    """
    pgids: set[int] = set()
    children_dir = os.path.join(state_dir, "children")
    try:
        entries = os.listdir(children_dir)
    except FileNotFoundError:
        return pgids
    except OSError as exc:
        logger.warning(
            "Cannot enumerate %r for orphan-reaper ownership scope: %s",
            children_dir,
            exc,
        )
        return pgids
    for entry in entries:
        pgid = _entry_pgid(state_dir, entry)
        if pgid is not None:
            pgids.add(pgid)
    return pgids



def _log_missing_pgrep() -> None:
    logger.info(
        "Orphan reaper no-op: pgrep is not on PATH (minimal image?). "
        "Stale codex own-pr wrapper/runner processes will not be "
        "detected by this daemon — install pgrep or implement an "
        "alternative scanner."
    )


def _probe_reaper_candidates() -> list[str]:
    try:
        pgrep = subprocess.run(
            ["pgrep", "-f", "codex-own-pr.sh|codex_own_pr run"],
            capture_output=True, text=True,
            timeout=5, check=False,
        )
    except FileNotFoundError:
        # ``pgrep`` is missing on this image — minimal Docker / chroot.
        # Log a NOTE so an operator reading the log can see why the
        # reaper isn't doing anything (the PR's stated "no-op on
        # minimal images" behaviour matches THIS log line; without
        # the log the operator has no clue). hstack#309 round-1
        # MEDIUM #2.
        _log_missing_pgrep()
        return []
    except subprocess.TimeoutExpired:
        logger.warning(
            "Orphan reaper no-op: pgrep did not respond within 5s "
            "(degraded shell environment?). Stale codex own-pr "
            "wrapper/runner processes will not be detected this cycle."
        )
        return []
    if pgrep.returncode != 0:
        if pgrep.returncode == 1 and not pgrep.stderr.strip():
            return []
        logger.warning(
            "Orphan reaper probe failed: pgrep exit=%d stderr=%r",
            pgrep.returncode,
            pgrep.stderr,
        )
        return []
    if not pgrep.stdout.strip():
        return []

    return pgrep.stdout.split()


def _candidate_group(raw_pid: str, my_pid: int) -> tuple[int, int] | None:
    try:
        pid = int(raw_pid)
    except ValueError:
        return None
    if pid == my_pid:
        return None
    try:
        return pid, os.getpgid(pid)
    except ProcessLookupError:
        return None
    except PermissionError as exc:
        logger.warning("Cannot inspect process group for orphan candidate pid=%d: %s", pid, exc)
        return None


def _parent_pid(pid: int) -> tuple[int | None, bool]:
    """Return the parent PID and whether a missing scanner must end the cycle."""
    try:
        ps = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True, text=True,
            timeout=5, check=False,
        )
    except FileNotFoundError:
        # ``ps`` missing on a minimal image. Without it we
        # cannot resolve the parent PID; abandon the reap for
        # this cycle (a partial best-effort would still reap
        # SOME orphans, but we can't tell ANY of them apart
        # from healthy daemon-children). Log once per cycle.
        # hstack#309 round-1 MEDIUM #1.
        logger.info(
            "Orphan reaper no-op: ps is not on PATH (minimal image?). "
            "Cannot resolve parent PIDs for codex_own_pr run "
            "candidates; bailing this cycle."
        )
        return None, True
    except subprocess.TimeoutExpired:
        logger.warning(
            "Orphan reaper skipped candidate pid=%d: ps parent probe "
            "timed out after 5s",
            pid,
        )
        return None, False
    if ps.returncode != 0:
        # ps failed → process likely vanished between pgrep
        # and ps. Move on; nothing to reap.
        return None, False
    ppid_raw = ps.stdout.strip()
    try:
        return int(ppid_raw), False
    except ValueError:
        return None, False


def _parent_is_dead(ppid: int) -> bool:
    # Orphan = parent is init (PID 1) OR parent doesn't exist.
    # On macOS/Linux, when a parent dies the kernel re-parents
    # children to init (PID 1). A non-1 PPID with a dead
    # parent process is also possible during the brief window
    # before reparenting; check that explicitly.
    is_orphan = ppid == 1
    if not is_orphan:
        try:
            os.kill(ppid, 0)
        except ProcessLookupError:
            is_orphan = True
        except PermissionError:
            # Process exists but is owned by another user; it
            # is not an orphan and must never be reaped by this
            # daemon based on a permission failure alone.
            is_orphan = False
    return is_orphan


def _terminate_orphan(pid: int, pgid: int, ppid: int) -> bool:
    logger.warning(
        "Reaping orphan codex own-pr process group pgid=%d via "
        "candidate pid=%d (ppid=%d, parent dead): hstack#301 reaper",
        pgid,
        pid,
        ppid,
    )
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return False
    except PermissionError as exc:
        logger.warning(
            "Cannot SIGTERM orphan process group pgid=%d "
            "(candidate pid=%d): %s",
            pgid,
            pid,
            exc,
        )
        return False
    return True


def _reap_orphan_codex_children(state_dir: str) -> int:
    """Kill any ``codex_own_pr run`` processes whose parent has died.

    Scans the OS for ``codex_own_pr run`` processes. For each, if
    the parent process (PPID) is dead OR is PID 1 (init — the
    parent was reaped by the OS), the child is an ORPHAN — its
    original daemon parent is gone but the child is still holding
    a compose project's containers, volumes, and runtime state.

    Returns the number of orphans killed. Best-effort: failures
    on individual kills are logged but don't propagate.

    This addresses hstack#301's first responsibility: stale
    daemons (parent dead) leaking child processes + their
    compose projects. Combined with hstack#300's per-spawn
    cleanup trap, the leak is closed: the trap handles the
    graceful-exit case, and this reaper handles the
    parent-OOM-killed case where the trap never had a chance
    to fire.
    """
    candidates = _probe_reaper_candidates()
    if not candidates:
        return 0
    my_pid = os.getpid()
    killed = 0
    reaped_pgids: set[int] = set()
    # Ownership scope: enumerate the pgids THIS daemon's
    # ``state_dir`` has on file as launched children. Earlier
    # versions of this reaper tried to scope by command-line
    # path-pattern matching (``self.config.repo_root`` →
    # round-1 missed our own children, ``worktree_root`` →
    # round-2 broke on symlinks, round-3 silent-fallback
    # re-introduced the host-wide bug, round-4 found pool
    # roots aren't unique across repos in shared-pool setups).
    # Each cmdline-pattern axis caught a real defect, but the
    # underlying ambiguity is that no PATH SUBSTRING uniquely
    # identifies "children launched by this daemon's state_dir"
    # — different operator configs can make the same path show
    # up across repos. Switching to PID-GROUP IDENTITY removes
    # that ambiguity entirely: children record their pgid in
    # ``<state_dir>/children/pr-<num>/active-child.{meta,state}``
    # at launch time, so a candidate's pgid being in this set
    # is exact proof THIS daemon (or a previous instance with
    # the same state_dir) launched it. Cross-repo daemons have
    # different state_dirs, so no false positives are possible
    # under any operator config. hstack#344 round-4 HIGH redesign.
    owned_pgids = _collect_owned_pgids(state_dir)
    if not owned_pgids:
        logger.info(
            "Orphan reaper no-op: state_dir=%r has no recorded "
            "child pgids — nothing to verify ownership against, "
            "skipping this cycle.", state_dir,
        )
        return killed
    for raw_pid in candidates:
        candidate = _candidate_group(raw_pid, my_pid)
        if candidate is None:
            continue
        pid, pgid = candidate
        if pgid in reaped_pgids or pgid not in owned_pgids:
            continue
        ppid, scanner_missing = _parent_pid(pid)
        if scanner_missing:
            return killed
        if ppid is not None and _parent_is_dead(ppid) and _terminate_orphan(pid, pgid, ppid):
            reaped_pgids.add(pgid)
            killed += 1
    return killed
