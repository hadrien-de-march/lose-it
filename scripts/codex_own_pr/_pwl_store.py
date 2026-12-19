"""Split out of pr_writer_lease to keep both under the size cap (#1489); pr_writer_lease re-exports
these names.
"""

from __future__ import annotations

import contextlib
import getpass
import importlib
import json
import os
import shutil
import sys
import tempfile
import time
from types import ModuleType
from typing import Any

from codex_own_pr._pwl_config import (
    _INIT_PID,
    DEFAULT_MUTEX_TIMEOUT_SECONDS,
    DEFAULT_TTL_SECONDS,
    HANDOFF_REQUEST_KEY,
    RESERVED_FOR_KEY,
    _base_dir,
    _canonical_origin_url,
    _metadata_path,
    _read_lease_json,
    _repo_identity,
    repo_digests,
)


def _seam() -> ModuleType:
    """``codex_own_pr.pr_writer_lease``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.pr_writer_lease")


def lease_path(repo_root: str, pr_number: int) -> str:
    return lease_paths(repo_root, pr_number)[0]


def lease_paths(repo_root: str, pr_number: int) -> list[str]:
    _real_root, origin_url, _git_common_dir = _repo_identity(repo_root)
    canonical_origin = _canonical_origin_url(origin_url) if origin_url else ""
    paths = [
        os.path.join(_base_dir(), digest, f"pr-{pr_number}.lock")
        for digest in repo_digests(repo_root)
    ]
    paths.extend(_metadata_lease_paths_for_origin(canonical_origin, pr_number))
    deduped: list[str] = []
    for path in paths:
        if path not in deduped:
            deduped.append(path)
    return deduped


def _metadata_lease_paths_for_origin(canonical_origin: str, pr_number: int) -> list[str]:
    if not canonical_origin:
        return []
    base_dir = _base_dir()
    try:
        digest_names = os.listdir(base_dir)
    except FileNotFoundError:
        return []
    paths: list[str] = []
    for digest_name in digest_names:
        path = os.path.join(base_dir, digest_name, f"pr-{pr_number}.lock")
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is None:
            continue
        metadata_origin = str(metadata.get("origin_url") or "")
        if _canonical_origin_url(metadata_origin) == canonical_origin:
            paths.append(path)
    return paths


def _mutex_path(path: str) -> str:
    return f"{path}.mutex"


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return data if isinstance(data, dict) else None


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.remove(tmp_path)
        raise


def _pid_alive(pid: object, host: str) -> bool:
    if not pid or host != _seam()._hostname():
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if pid_int == _INIT_PID:
        # Not "alive" for lease purposes: no acquirer can BE init, so this
        # records a bogus owner rather than a live one. Answering False is
        # what lets the TTL actually elapse — see :data:`_INIT_PID`.
        return False
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _lease_owner_definitely_dead(metadata: dict[str, Any]) -> bool:
    """Return True only when we can prove the holder process is dead
    on THIS host.

    Returns False for cross-host leases (we can't introspect remote
    PIDs) so the caller falls back to TTL — TTL is the only signal
    we have for holders on a different machine. Returns False when
    the metadata doesn't carry a usable ``pid`` either.

    The distinct path matters because :func:`_lease_is_live` needs
    BOTH conditions (TTL fresh AND owner alive) to avoid the
    failure mode where a holder crashes WITHOUT writing a single
    heartbeat: ``acquired_at == heartbeat_at`` is fresh enough for
    TTL but the process is gone. Production incidents 2026-05-20
    KLLM #345 and QTP #2292 both hit this shape — a manual codex
    CLI session and a Claude daemon each crashed inside the TTL
    window without releasing, and downstream daemons skipped those
    PRs every poll cycle until the 6 h TTL elapsed.
    """
    pid = metadata.get("pid")
    host = str(metadata.get("host") or "")
    if pid is None or host != _seam()._hostname():
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        # Sentinel non-positive PID means the lease metadata
        # explicitly carries "no live process" — count as dead so
        # the takeover path triggers.
        return True
    if pid_int == _INIT_PID:
        # Definitely dead in the sense that matters: no acquirer can be init,
        # so this owner does not exist. Reporting it as such is what lets
        # ``sweep-broken-pid-leases`` reap a lease already written with it —
        # without this branch the sweeper reports "0 broken-PID leases found"
        # while staring straight at one. See :data:`_INIT_PID`.
        return True
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Process exists but owned by another user — assume alive.
        return False
    return False


def _lease_is_live(metadata: dict[str, Any], *, now: float | None = None) -> bool:
    """A lease is live only while its owner PROVES it: a heartbeat inside the TTL.

    The recorded pid can END a lease early -- a provably dead owner frees it
    inside the TTL (KLLM #345 / QTP #2292: a holder that crashed before its
    first heartbeat blocked the PR for hours) -- but it can never EXTEND one.
    It used to: once the TTL lapsed this fell back to "recorded pid alive",
    and a recorded pid is routinely a process that outlives the write -- the
    shared host ``claude`` binary, a daemon's own pid driving every PR, a
    login shell. Measured on a shared host (hstack#1681): three such pids
    covered all ten leases in the store, none ever heartbeated, so none could
    ever expire. Same-host leases now expire exactly as cross-host ones
    always did, and an owner that is genuinely still writing keeps its lease
    by heartbeating it (``heartbeat-loop``, ``run``, the daemons' keep-alive).
    """
    if _lease_owner_definitely_dead(metadata):
        return False
    current = _seam()._now() if now is None else now
    return current <= _lease_heartbeat_at(metadata) + _lease_ttl(metadata)


def _lease_ttl(metadata: dict[str, Any]) -> float:
    return float(metadata.get("ttl_seconds") or DEFAULT_TTL_SECONDS)


def _lease_heartbeat_at(metadata: dict[str, Any]) -> float:
    return float(metadata.get("heartbeat_at") or metadata.get("acquired_at") or 0.0)


def _mutex_is_stale(mutex: str) -> bool | None:
    """Whether an existing mutex dir is reclaimable; ``None`` when it vanished while being read."""
    now = _seam()._now()
    holder = _read_json(os.path.join(mutex, "holder.json"))
    if holder is None:
        try:
            age = now - os.stat(mutex).st_mtime
        except FileNotFoundError:
            return None
        return age > 60
    age = now - float(holder.get("acquired_at") or 0.0)
    return age > 60 and not _pid_alive(
        holder.get("pid"), str(holder.get("host") or "")
    )


def _acquire_mutex(path: str, timeout_seconds: float = DEFAULT_MUTEX_TIMEOUT_SECONDS) -> None:
    mutex = _mutex_path(path)
    deadline = _seam()._now() + timeout_seconds
    while True:
        try:
            os.makedirs(os.path.dirname(mutex), exist_ok=True)
            os.mkdir(mutex)
            _atomic_write_json(
                os.path.join(mutex, "holder.json"),
                {"pid": os.getpid(), "host": _seam()._hostname(), "acquired_at": _seam()._now()},
            )
            return
        except FileNotFoundError:
            # The digest dir was pruned between ``makedirs`` and ``mkdir``
            # (release-time rmdir or the startup sweep, hstack#1168); the
            # next iteration recreates it. Once OUR mkdir lands, the digest
            # dir is non-empty and ``os.rmdir``-based pruning refuses it.
            continue
        except FileExistsError:
            stale = _mutex_is_stale(mutex)
            if stale is None:
                continue
            if stale:
                shutil.rmtree(mutex, ignore_errors=True)
                continue
            if _seam()._now() >= deadline:
                raise TimeoutError(f"timed out waiting for lease mutex {mutex}")
            time.sleep(0.05)


def _release_mutex(path: str) -> None:
    shutil.rmtree(_mutex_path(path), ignore_errors=True)


def _acquire_mutexes(paths: list[str]) -> list[str]:
    acquired: list[str] = []
    try:
        for path in sorted(dict.fromkeys(paths)):
            _seam()._acquire_mutex(path)
            acquired.append(path)
    except Exception:
        _release_mutexes(acquired)
        raise
    return acquired


def _release_mutexes(paths: list[str]) -> None:
    for path in reversed(paths):
        _seam()._release_mutex(path)


def _default_owner() -> str:
    for env_name in (
        "HSTACK_PR_WRITER_OWNER",
        "OWN_PR_DAEMON_AGENT",
        "CLAUDE_AGENT",
        "CODEX_AGENT",
    ):
        value = os.environ.get(env_name, "").strip()
        if value:
            return value
    return getpass.getuser() or "unknown"


def _holder_command() -> str:
    return " ".join(sys.argv[:8])


def public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    redacted = dict(metadata)
    for key in ("token", RESERVED_FOR_KEY):
        if key in redacted:
            redacted[key] = "<redacted>"
    request = redacted.get(HANDOFF_REQUEST_KEY)
    if isinstance(request, dict) and "request_id" in request:
        redacted[HANDOFF_REQUEST_KEY] = {**request, "request_id": "<redacted>"}
    return redacted


def read_lease(repo_root: str, pr_number: int) -> dict[str, Any] | None:
    for path in lease_paths(repo_root, pr_number):
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is not None:
            return metadata
    return None


def _effective_owner_pid(owner_pid: int | None) -> int:
    """The pid the lease will record, refused when it is not positive or is init."""
    effective_owner_pid = owner_pid if owner_pid is not None else os.getpid()
    pid_origin = (
        "the owner_pid argument"
        if owner_pid is not None
        else "os.getpid() (no owner_pid was passed)"
    )
    if effective_owner_pid <= 0:
        raise ValueError(
            "owner_pid must be a positive integer; got "
            f"{effective_owner_pid!r} from {pid_origin}"
        )
    if effective_owner_pid == _INIT_PID:
        raise ValueError(
            f"owner_pid must not be {_INIT_PID} (init/launchd), and it came "
            f"from {pid_origin}: a lease "
            "recording it can never expire, because every liveness probe "
            "here reads init as alive — including the sweeper that exists to "
            'free stuck leases. Pass the LIVE session\'s PID ("$$" from the '
            "long-lived shell), not a literal."
        )
    return effective_owner_pid


def _move_dead_leases_aside(existing_by_path: list[tuple[str, dict[str, Any] | None]]) -> None:
    for candidate_path, existing in existing_by_path:
        # Stale-aside cases:
        #   1. metadata file is readable but holder is dead/expired
        #      (``existing is not None``, liveness filtered above).
        #   2. lease dir exists with NO/UNREADABLE metadata — left
        #      over from a crashed prior ``acquire_lease`` that
        #      ``mkdir``'d then died before ``_atomic_write_json``,
        #      or had its holder file removed mid-flight. Without
        #      this branch, ``os.makedirs(exist_ok=False)`` below
        #      fails with ``[Errno 17] File exists`` on every retry
        #      and the daemon's ``record_launch_failure`` burns
        #      through ``_LAUNCH_FAILURE_CAP`` after two polls,
        #      permanently parking the PR. Root cause for hstack
        #      PR #781's coordinator-stuck-on-781 incident.
        if existing is None and not os.path.isdir(candidate_path):
            continue
        stale_dir = f"{candidate_path}.stale.{int(_seam()._now())}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            os.replace(candidate_path, stale_dir)
