"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from types import ModuleType
from typing import Any

from codex_own_pr._st_env import (
    logger,
)
from codex_own_pr._st_locks import (
    _WATCH_STATE_LOCK_PID_REUSE_TOLERANCE_SECONDS,
    _WATCH_STATE_LOCK_POLL_SECONDS,
    _WATCH_STATE_LOCK_STALE_SECONDS,
    _WATCH_STATE_LOCK_TIMEOUT_SECONDS,
    WatchStateLockBrokenHolder,
    WatchStateLockRemovalError,
    WatchStateLockTimeout,
    WatchStatePidProbeError,
    _legacy_watch_refs_path,
    _pid_alive,
    _read_legacy_line_list,
    _watch_refs_path,
    _watch_state_lock_path,
    _watch_state_lock_reclaim_path,
    _write_legacy_line_list,
)
from codex_own_pr._st_scope import (
    _atomic_write_json,
    _read_json,
)


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def _probe_pid_started_at(pid: int) -> float | None:
    """Epoch start time of *pid* via ``ps -o lstart`` (C locale), or None.

    PID-reuse guard: a holder whose live pid STARTED after the lock's
    ``acquired_at`` is a different (reused) process, so the lock is
    reclaimable even though ``os.kill(pid, 0)`` succeeds. Probed only during a
    staleness check (lock contention) — never on the hot acquire path — so a
    simple watch mutation costs no subprocess. Raises
    :class:`WatchStatePidProbeError` when the probe itself fails.
    """
    if pid <= 0:
        return None
    raw = _ps_lstart(pid)
    from datetime import datetime

    try:
        return datetime.strptime(raw, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError as exc:
        raise WatchStatePidProbeError(
            f"pid start-time probe returned unparsable output for watch-state lock "
            f"holder pid={pid}: {raw!r}"
        ) from exc


def _ps_lstart(pid: int) -> str:
    """``ps -o lstart=`` for *pid* in the C locale; raises WatchStatePidProbeError on any failure."""
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    try:
        result = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WatchStatePidProbeError(
            f"pid start-time probe failed for watch-state lock holder pid={pid} "
            f"({type(exc).__name__}: {exc})"
        ) from exc
    if result.returncode != 0:
        raise WatchStatePidProbeError(
            f"pid start-time probe failed for watch-state lock holder pid={pid} "
            f"(ps exit={result.returncode}: {result.stderr.strip()})"
        )
    raw = result.stdout.strip()
    if not raw:
        raise WatchStatePidProbeError(
            f"pid start-time probe returned empty output for watch-state lock holder pid={pid}"
        )
    return raw


def _read_watch_state_lock_holder(lock_path: str) -> dict[str, Any] | None:
    """Read + shallow-validate holder.json.

    Returns None when the lock dir exists but holder.json is absent (a
    partially-acquired dir). Raises :class:`WatchStateLockBrokenHolder` when
    holder.json is present but unreadable or not a JSON object.
    """
    holder_path = os.path.join(lock_path, "holder.json")
    try:
        with open(holder_path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise WatchStateLockBrokenHolder(
            f"{holder_path} unreadable/malformed ({type(exc).__name__}: {exc})"
        ) from exc
    if not isinstance(payload, dict):
        raise WatchStateLockBrokenHolder(
            f"{holder_path} must contain a JSON object"
        )
    return payload


def _watch_state_lock_dir_age(lock_path: str) -> float | None:
    try:
        return time.time() - os.stat(lock_path).st_mtime
    except FileNotFoundError:
        return None


def _watch_state_lock_is_stale(lock_path: str) -> bool:
    """Whether an existing lock dir can be safely reclaimed.

    Stale when the holder is dead (``os.kill``), its pid was reused
    (``lstart`` mismatch), or it has been held longer than the stale TTL
    (crashed mid-mutation). A dir with no holder.json yet is stale only once
    older than the TTL. A fresh-but-malformed holder.json re-raises
    :class:`WatchStateLockBrokenHolder` for the caller to surface. PID-probe
    failures raise :class:`WatchStatePidProbeError` instead of degrading to a
    hidden "no reuse evidence" result.
    """
    try:
        holder = _read_watch_state_lock_holder(lock_path)
    except WatchStateLockBrokenHolder:
        age = _watch_state_lock_dir_age(lock_path)
        if age is None:
            return False
        if age > _WATCH_STATE_LOCK_STALE_SECONDS:
            return True
        raise
    if holder is None:
        age = _watch_state_lock_dir_age(lock_path)
        return age is not None and age > _WATCH_STATE_LOCK_STALE_SECONDS
    pid = int(holder.get("pid", -1))
    if not _pid_alive(pid):
        return True
    acquired_at = float(holder.get("acquired_at", 0.0))
    started_at = _seam()._probe_pid_started_at(pid)
    if (
        started_at is not None
        and started_at > acquired_at + _WATCH_STATE_LOCK_PID_REUSE_TOLERANCE_SECONDS
    ):
        # Live pid started after the lock was recorded -> reused pid.
        return True
    return (time.time() - acquired_at) > _WATCH_STATE_LOCK_STALE_SECONDS


def _write_watch_state_lock_holder(lock_path: str) -> None:
    # No ps probe here: acquiring is the hot path (every watch mutation).
    # Reuse is detected later, only on contention, by comparing the live pid's
    # start time against acquired_at (see ``_watch_state_lock_is_stale``).
    _atomic_write_json(
        os.path.join(lock_path, "holder.json"),
        {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "acquired_at": time.time(),
        },
    )


def _remove_watch_state_lock(lock_path: str, *, require_removed: bool = False) -> None:
    """Remove holder.json + the lock dir. Idempotent."""
    try:
        os.remove(os.path.join(lock_path, "holder.json"))
    except FileNotFoundError:
        pass
    except OSError as exc:
        if require_removed:
            raise WatchStateLockRemovalError(
                f"stale watch-state lock holder {lock_path}/holder.json "
                f"could not be removed ({type(exc).__name__}: {exc})"
            ) from exc
        raise
    try:
        os.rmdir(lock_path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        if require_removed:
            raise WatchStateLockRemovalError(
                f"stale watch-state lock {lock_path} could not be removed "
                f"({type(exc).__name__}: {exc})"
            ) from exc


@contextmanager
def _acquire_watch_state_reclaim_lock(lock_path: str, *, deadline: float) -> Iterator[None]:
    """Serialize stale-lock deletion so contenders must re-check before rm."""
    import fcntl

    reclaim_path = _watch_state_lock_reclaim_path(lock_path)
    fd = os.open(reclaim_path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise WatchStateLockTimeout(
                        f"timed out waiting for watch-state reclaim lock {reclaim_path}"
                    ) from None
                time.sleep(_WATCH_STATE_LOCK_POLL_SECONDS)
                continue
            locked = True
            break
        yield
    finally:
        try:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _reclaim_stale_watch_state_lock(lock_path: str, *, deadline: float) -> bool:
    """Reclaim a stale lock after serializing and re-checking freshness."""
    with _acquire_watch_state_reclaim_lock(lock_path, deadline=deadline):
        if not os.path.exists(lock_path):
            return True
        if not _watch_state_lock_is_stale(lock_path):
            return False
        _remove_watch_state_lock(lock_path, require_removed=True)
        return True


def _release_watch_state_lock(lock_path: str) -> None:
    """Release the lock IFF this process still owns it. Idempotent.

    If we were reclaimed as stale and another process now owns the dir, its
    holder.json carries a different pid and we leave it untouched.
    """
    try:
        holder = _read_watch_state_lock_holder(lock_path)
    except WatchStateLockBrokenHolder:
        holder = None
    if holder is not None and int(holder.get("pid", -1)) != os.getpid():
        return
    _remove_watch_state_lock(lock_path, require_removed=holder is not None)


@contextmanager
def acquire_watch_state_lock(
    state_dir: str,
    *,
    timeout_seconds: float = _WATCH_STATE_LOCK_TIMEOUT_SECONDS,
) -> Iterator[None]:
    """Serialize watch-ref read-modify-write for *state_dir* (hstack#869).

    mkdir-atomic acquire with a ``timeout_seconds`` deadline; reclaims a stale
    holder (dead pid, reused pid, or held past the stale TTL). Raises
    :class:`WatchStateLockTimeout` if a live holder outlasts the deadline, or
    :class:`WatchStateLockBrokenHolder` if an existing holder.json is fresh
    but unreadable. Raises :class:`WatchStateLockRemovalError` if a stale lock
    is identified but cannot be removed cleanly. Raises
    :class:`WatchStatePidProbeError` if the PID-reuse probe fails.
    """
    lock_path = _take_watch_state_lock_dir(state_dir, timeout_seconds)
    try:
        yield
    except BaseException:
        _release_watch_state_lock_under_exception(lock_path)
        raise
    else:
        _release_watch_state_lock(lock_path)


def _take_watch_state_lock_dir(state_dir: str, timeout_seconds: float) -> str:
    """mkdir-acquire the watch-state lock (reclaiming stale holders) and record this holder; its path."""
    os.makedirs(state_dir, exist_ok=True)
    lock_path = _watch_state_lock_path(state_dir)
    deadline = time.monotonic() + timeout_seconds
    while True:
        try:
            os.mkdir(lock_path)
        except FileExistsError:
            if _reclaim_stale_watch_state_lock(lock_path, deadline=deadline):
                continue
            if time.monotonic() >= deadline:
                raise WatchStateLockTimeout(
                    f"timed out after {timeout_seconds:.0f}s waiting for "
                    f"watch-state lock {lock_path}"
                ) from None
            time.sleep(_WATCH_STATE_LOCK_POLL_SECONDS)
            continue
        try:
            _write_watch_state_lock_holder(lock_path)
        except BaseException:
            _remove_watch_state_lock(lock_path)
            raise
        break
    return lock_path


def _release_watch_state_lock_under_exception(lock_path: str) -> None:
    # An exception is in flight from the with-block body. The lock release
    # below can raise WatchStateLockRemovalError (e.g. stale leftovers in
    # the lock dir prevent rmdir). Letting that propagate from a bare
    # ``finally`` replaces the original exception, masking the real
    # failure callers actually need to see (hstack#915). Catch + warn so
    # the body's exception is the one that surfaces; the release error is
    # always loggable for forensics.
    try:
        _release_watch_state_lock(lock_path)
    except WatchStateLockRemovalError as release_exc:
        logger.warning(
            "watch-state lock release failed while propagating an in-flight "
            "exception for %s: %s. Suppressing the release error so the "
            "original exception is not masked.",
            lock_path,
            release_exc,
        )


def read_watch_refs(state_dir: str) -> list[int]:
    """Read the list of watched PR numbers."""
    refs: set[int] = set()

    data = _read_json(_watch_refs_path(state_dir))
    if isinstance(data, list):
        refs.update(int(x) for x in data)

    refs.update(_read_legacy_line_list(_legacy_watch_refs_path(state_dir)))
    return sorted(refs)


def write_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Write the watch refs list atomically."""
    normalized = sorted(set(refs))
    _atomic_write_json(_watch_refs_path(state_dir), normalized)
    _write_legacy_line_list(_legacy_watch_refs_path(state_dir), normalized)


def add_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Add PR numbers to the watch list (deduplicated)."""
    with acquire_watch_state_lock(state_dir):
        existing = set(read_watch_refs(state_dir))
        existing.update(refs)
        write_watch_refs(state_dir, sorted(existing))


def remove_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Remove PR numbers from the watch list."""
    with acquire_watch_state_lock(state_dir):
        existing = set(read_watch_refs(state_dir))
        existing -= set(refs)
        write_watch_refs(state_dir, sorted(existing))
