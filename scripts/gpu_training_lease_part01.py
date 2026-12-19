"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


DEFAULT_TTL_SECONDS = 4 * 60 * 60


DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 60


EXIT_CONFLICT = 3


EXIT_NOT_ACTIVE = 4


EXIT_BAD_TOKEN = 5


EXIT_COMMAND_FAILED = 6


# The runner-pool namespace could not be resolved, so no <PREFIX>_RUNNERS_ROOT can
# be named without guessing. Distinct from EXIT_COMMAND_FAILED so a caller can tell
# a host-identity problem from a child command that ran and failed.
EXIT_POOL_PREFIX_UNRESOLVED = 7


EXIT_ACTIVE_GUARD = 75


LOCK_TIMEOUT_SECONDS = 10


LEASE_VERSION = 2


# EVERY environment name ``resolve_runner_pool_env_prefix`` (host_ci_config.sh)
# consults for the runner-pool namespace, in ITS precedence order: it takes
# ``HOST_CI_ENV_PREFIX`` first and falls back to ``HSTACK_HOST_CI_ENV_PREFIX``,
# then to the ``.hstack.yaml`` beside the resolver, then to HSTACK. A producer
# that hands a child the recorded prefix must therefore pin the WHOLE chain: any
# name left unpinned is a name the operator's shell can still export to OUTRANK
# what was journalled. The two file-based fallbacks need no pinning — they rank
# BELOW both of these, so pinning these makes the child return before it reads
# any file.
POOL_PREFIX_ENV_NAMES = ("HOST_CI_ENV_PREFIX", "HSTACK_HOST_CI_ENV_PREFIX")


class LeaseResumeError(RuntimeError):
    """Persisted host-yield state cannot be resumed without guessing."""


class PoolPrefixUnresolvedError(RuntimeError):
    """The runner-pool namespace cannot be resolved, so no root can be named.

    A RuntimeError rather than SystemExit ON PURPOSE. SystemExit derives from
    BaseException, so raising it from inside a yield walked straight past the
    claim rollback handler: the lease had already been persisted, the rollback
    never ran, and the caller was left with a durable token-protected lease
    whose token was never printed (hstack#1508 review HIGH). Raised here,
    caught with the other yield failures, and mapped to
    EXIT_POOL_PREFIX_UNRESOLVED at the CLI boundary.
    """


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return value


def _now() -> float:
    return time.time()


def _default_lease_path() -> Path:
    configured = os.environ.get("HSTACK_GPU_TRAINING_LEASE")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".hstack" / "gpu-training.lease.json"


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        with path.open(encoding="utf-8") as fh:
            loaded = json.load(fh)
    except FileNotFoundError:
        return None
    except json.JSONDecodeError as exc:
        raise SystemExit(f"gpu-training-lease: corrupt lease file {path}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise SystemExit(f"gpu-training-lease: corrupt lease file {path}: expected JSON object")
    return loaded


def _write_json(path: Path, data: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


class _LeaseLock:
    def __init__(self, lease_path: Path) -> None:
        self.path = lease_path.with_name(f".{lease_path.name}.lock")
        self.owner_token = secrets.token_hex(16)
        self._fd: int | None = None

    def __enter__(self) -> _LeaseLock:
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        self.path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            fd = self._try_lock(deadline)
            if fd is None:
                time.sleep(0.1)
                continue
            self._record_owner(fd)
            self._fd = fd
            return self

    def _try_lock(self, deadline: float) -> int | None:
        """One non-blocking attempt: the locked fd, or ``None`` to retry; past ``deadline`` it exits."""
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        except IsADirectoryError:
            # Pre-flock releases used a mkdir lock at this path. Never delete
            # it after a stale observation: another claimant could have
            # replaced it in between. A live legacy holder normally removes
            # it within this bounded critical-section timeout; an abandoned
            # directory fails closed and names the manual cleanup target.
            if time.monotonic() >= deadline:
                raise SystemExit(
                    "gpu-training-lease: timed out waiting for legacy directory lock "
                    f"{self.path}; verify that no gpu-training-lease process is active "
                    "before removing it"
                )
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            if time.monotonic() >= deadline:
                raise SystemExit(f"gpu-training-lease: timed out waiting for lock {self.path}")
            return None
        return fd

    def _record_owner(self, fd: int) -> None:
        """Write this holder's pid + token into the locked file; on any failure release the lock first."""
        try:
            owner = json.dumps(
                {"owner_pid": os.getpid(), "owner_token": self.owner_token},
                sort_keys=True,
            )
            os.ftruncate(fd, 0)
            os.write(fd, f"{owner}\n".encode())
            os.fsync(fd)
        except BaseException:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
            raise

    def __exit__(self, _exc_type: object, _exc: object, _tb: object) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            # The kernel releases only this open file description's lock. The
            # persistent diagnostic file is intentionally not unlinked: unlinking
            # a locked inode would let another claimant lock a replacement inode
            # concurrently.
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _pid_alive(pid_raw: object) -> bool:
    if pid_raw in (None, ""):
        return True
    try:
        pid = int(pid_raw)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _expiry(data: dict[str, object]) -> float:
    heartbeat_raw = data.get("heartbeat_at")
    if heartbeat_raw is None:
        heartbeat_raw = data.get("claimed_at")
    heartbeat_at = float(heartbeat_raw or 0)
    ttl_seconds = float(data.get("ttl_seconds") or DEFAULT_TTL_SECONDS)
    return heartbeat_at + ttl_seconds


def _is_active(data: dict[str, object] | None, *, now: float | None = None) -> bool:
    if data is None:
        return False
    owner_alive = _pid_alive(data.get("owner_pid"))
    if data.get("yield_in_progress") is True:
        return _pid_alive(data.get("yield_pid"))
    checked_at = _now() if now is None else now
    return checked_at < _expiry(data) and owner_alive


def _lease_status(path: Path) -> tuple[str, dict[str, object] | None]:
    data = _read_json(path)
    if data is None:
        return "missing", None
    if _is_active(data):
        return "active", data
    return "expired", data


def _summary(data: dict[str, object] | None) -> str:
    if not data:
        return "no GPU training lease"
    owner = data.get("owner") or "unknown"
    reason = data.get("reason") or "no reason"
    expires_in = int(max(0, _expiry(data) - _now()))
    pid = data.get("owner_pid") or "unknown"
    return f"GPU training lease held by {owner} pid={pid} reason={reason!r} expires_in={expires_in}s"


def _require_token(data: dict[str, object], token: str | None, *, force: bool, context: str) -> None:
    if force:
        return
    expected = str(data.get("token") or "")
    if not expected or token != expected:
        owner = data.get("owner") or "unknown"
        owner_pid = data.get("owner_pid") or "unknown"
        print(
            f"gpu-training-lease: refusing {context}; token does not match "
            f"lease held by {owner} pid={owner_pid}",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_BAD_TOKEN)


def _probe_pool_prefix(
    resolver: Path, base_env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Ask ``resolver`` for the runner-pool namespace, capturing both streams.

    stderr is CAPTURED rather than discarded: it is the only description of WHY a
    resolver refused, and the caller puts it in the message an operator reads.
    """
    return subprocess.run(
        [
            "bash",
            "-c",
            'source "$1" || exit 1\n'
            "resolve_runner_pool_env_prefix >/dev/null || exit 1\n"
            'printf %s "$RUNNER_POOL_ENV_PREFIX"\n',
            "bash",
            str(resolver),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=base_env,
    )


# The shape ``host_ci_config.sh`` demands of a prefix before it will use one, so a
# value this path accepts is a value the maintainer child would also have accepted.
_POOL_PREFIX_RE = re.compile(r"[A-Z][A-Z0-9_]*")


# ``_host_ci_normalize_pool_prefix`` upper-cases with ``LC_ALL=C tr '[:lower:]'
# '[:upper:]'``, which maps the 26 ASCII letters and NOTHING else. ``str.upper()``
# is Unicode-aware, so it folds ``ı`` to ``I`` and ``ß`` to ``SS`` — values the
# C-locale resolver leaves untouched and then REJECTS. Normalizing with anything
# wider than ASCII therefore accepts a namespace the declaration never validly
# named, which is the divergence this whole path exists to close
# (hstack#1549 review round 2 HIGH).
_ASCII_UPPERCASE = str.maketrans(
    "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
)


def _declared_pool_env_prefix(base_env: dict[str, str]) -> tuple[str, str] | None:
    """The operator-declared prefix and the variable that declared it, or ``None``.

    Selection mirrors the resolver's
    ``${HOST_CI_ENV_PREFIX:-${HSTACK_HOST_CI_ENV_PREFIX:-}}`` exactly: the first
    NON-EMPTY value wins outright, whether or not it turns out to be usable.

    It is deliberately not a search for the first VALID one. ``resolve_runner_
    pool_env_prefix`` does not fall through to the lower-precedence variable when
    the higher one is unusable — it fails — so a path that fell through would
    return ``KLLM`` where the resolver refuses on ``HOST_CI_ENV_PREFIX=9bad``,
    resolving a different pool than the maintainer child on a host that sets both
    (hstack#1549 review HIGH). Emptiness, not blankness, is the test for the same
    reason: ``${VAR:-…}`` treats ``"   "`` as set, and the resolver then rejects
    it rather than moving on.

    The names come from ``POOL_PREFIX_ENV_NAMES`` — the same tuple the claim path
    pins on a child, guarded by the resolver-sync test — rather than a second
    literal beside it. Two copies of one precedence chain drift apart silently,
    and only one of them was under test (hstack#1549 review round 2 MEDIUM).
    """
    for name in POOL_PREFIX_ENV_NAMES:
        declared = base_env.get(name, "")
        if declared != "":
            return declared, name
    return None


# The names the loading script binds back onto itself.
__all_moved__ = (
    'DEFAULT_HEARTBEAT_INTERVAL_SECONDS', 'DEFAULT_TTL_SECONDS', 'EXIT_ACTIVE_GUARD', 'EXIT_BAD_TOKEN',
    'EXIT_COMMAND_FAILED', 'EXIT_CONFLICT', 'EXIT_NOT_ACTIVE', 'EXIT_POOL_PREFIX_UNRESOLVED', 'LEASE_VERSION',
    'LOCK_TIMEOUT_SECONDS', 'LeaseResumeError', 'POOL_PREFIX_ENV_NAMES', 'PoolPrefixUnresolvedError',
    '_ASCII_UPPERCASE', '_LeaseLock', '_POOL_PREFIX_RE', '_declared_pool_env_prefix', '_default_lease_path',
    '_expiry', '_is_active', '_lease_status', '_now', '_pid_alive', '_positive_int', '_probe_pool_prefix',
    '_read_json', '_require_token', '_summary', '_write_json',
)
