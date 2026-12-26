#!/usr/bin/env python3
"""Private, bounded response storage for gh_etag_cache.py; keys never contain request text.

An entry is read and replaced without a lock: a save is one atomic rename, and a read checks the age, the owner and
the checksum of the one file it opened. Only the sweep that keeps the folder within its bounds takes ``.lock``, at
most every ``SWEEP_SECONDS``, one caller at a time; no caller waits for it. Until 2026-12-23 every load and every save
swept the whole folder under that lock (three sweeps of 3,368 entries for one GET), so on a loaded host a call spent
12 s there after GitHub had answered.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from pathlib import Path

from gh_quota_ledger import CACHE_CAUSES, TOKEN_SHAPES

TYPE_CHECKING = False
if TYPE_CHECKING:
    from gh_quota_pages import PageLog

MAX_ENTRIES = 4096
MAX_BYTES = 256 * 1024 * 1024
MAX_ENTRY_BYTES = 2 * 1024 * 1024
MAX_AGE_SECONDS = 24 * 3600
#: How long one sweep of the folder is good for: between two, it can pass its bounds by what a minute's calls save.
SWEEP_SECONDS = 60.0
_ETAG = re.compile(r'(?:W/)?"[\x21\x23-\x7e]{1,1024}"')
MAX_DIAGNOSTIC_LINES = 1000
_TEMPORARY = ".tmp-"
_DIAGNOSTIC_FILES = {"diagnostics.log", ".diagnostics.lock"}


class StoredEntry:
    """A verified entry and ``confirmed_at``, the mtime of the very file its bytes were read from (hstack#4989).

    Every save is an atomic replace made when GitHub answered (a 200 or a 304), so that mtime is when GitHub last
    confirmed THESE bytes. A later stat of the path can name a newer entry a concurrent poller saved since.
    """

    __slots__ = ("etag", "body", "confirmed_at")

    def __init__(self, etag: str, body: bytes, confirmed_at: float) -> None:
        self.etag, self.body, self.confirmed_at = etag, body, confirmed_at


class DamagedEntry(ValueError):
    """An allowlisted validation failure, never the offending data."""


def failure_cause(exc: Exception) -> str:
    """Classify without reading exception messages, filenames, commands or subprocess output."""
    if isinstance(exc, DamagedEntry):
        return str(exc) if str(exc) in CACHE_CAUSES else "schema"
    if isinstance(exc, PermissionError):
        return "permission"
    if isinstance(exc, OSError):
        return "oserror"
    return "corrupt-json" if isinstance(exc, (ValueError, TypeError)) else "execution"


class CacheEvents:
    """Keep private diagnostics and warn once per failed operation, preserving gh stdout and exit code."""

    def __init__(self, root: Path, filesystem: FileOperations | None = None) -> None:
        self.root = root
        self.filesystem = filesystem or FileOperations()
        self.outcome, self.cause, self.log_error = "bypass", "", ""
        self.remaining: int | None = None  # the response's X-RateLimit-Remaining, for the call ledger
        self.revalidated_304 = False  # GitHub accepted the saved ETag (a 304 it does not count), for the ledger
        self.http_status: int | None = None  # a relayed --include read's status (gh_quota_status), for the ledger
        self.page_log: PageLog | None = None  # set while a paginated read's request log is taken out of its stderr
        self.requests: int | None = None  # the requests that read sent, 0 when its log did not read (gh_quota_pages)
        self.bypass = ""  # why gh_etag_cache.prepare let an ineligible call by (a BYPASS_CAUSES word), for the ledger
        self.failures: dict[str, str] = {}
        self.warned: set[str] = set()
        self.stderr_unterminated = False
        self.stderr_seen = b""  # the tail of what reached stderr: a rate-limit report keeps an answer out of a cache

    def fail(self, outcome: str, operation: str, key: str, cause: str,
             exc: Exception | None = None, host: str = "") -> None:
        if not self.cause:
            self.outcome, self.cause = outcome, cause
        if operation in {"load", "save", "evict", "resolve-credential"}:
            self.failures.setdefault(operation, cause if cause in CACHE_CAUSES else "execution")
        event: dict[str, object] = {
            "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "operation": operation,
            "key": key, "cause": cause, "exception": type(exc).__name__ if exc else "",
            "errno": exc.errno if isinstance(exc, OSError) else None}
        if not key:
            event["cache_path"] = TOKEN_SHAPES.sub("[redacted]", str(self.root).partition("?")[0])
        if host:
            event["hostname"] = (TOKEN_SHAPES.sub("[redacted]", host)
                                 if re.fullmatch(r"[a-z0-9.-]{1,253}", host) else "[invalid-host]")
        try:
            self.filesystem.diagnostic(self.root, event)
        except OSError as log_exc:
            # A full/unwritable directory cannot hold its own diagnostic. Preserve this in the ledger;
            # gh stdout and exit code stay unchanged; one hstack/gh-cache: stderr warning per failed operation.
            self.log_error = failure_cause(log_exc)

    def stream_stderr(self, stderr: bytes) -> None:
        """Forward native progress immediately, remembering whether diagnostics need a separator."""
        stderr = self.page_log.feed(stderr) if self.page_log is not None else stderr
        if stderr:
            self.stderr_seen = (self.stderr_seen + stderr)[-65536:]
            sys.stderr.buffer.write(stderr)
            sys.stderr.buffer.flush()
            self.stderr_unterminated = not stderr.endswith(b"\n")

    def write_stderr(self, stderr: bytes) -> None:
        """Emit gh's stderr first, then one sanitized hstack/gh-cache: line per failed operation."""
        path = TOKEN_SHAPES.sub("[redacted]", str(self.root).partition("?")[0]) + "/diagnostics.log"
        path = json.dumps(path, ensure_ascii=True)[1:-1]
        pending = {operation: cause for operation, cause in self.failures.items() if operation not in self.warned}
        self.stream_stderr(stderr)
        if pending and self.stderr_unterminated:
            self.stream_stderr(b"\n")
        for operation, cause in pending.items():
            message = (f"hstack/gh-cache: {operation} failed ({cause}); request served without the cache; "
                       f"details in {path}\n")
            self.stream_stderr(message.encode())
            self.warned.add(operation)


def _private_directory(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(errno.EACCES, "cache directory is not private")


def _diagnostic(root: Path, event: dict[str, object]) -> None:
    _private_directory(root)
    fd = os.open(root / ".diagnostics.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _append_diagnostic(root / "diagnostics.log", event)
    finally:
        os.close(fd)


def _append_diagnostic(path: Path, event: dict[str, object]) -> None:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise PermissionError(errno.EACCES, "diagnostic log is not a private file")
        os.fchmod(handle.fileno(), 0o600)
        # Bound the read as well as the resulting file, even if an old log was oversized.
        handle.seek(max(0, info.st_size - MAX_DIAGNOSTIC_LINES * 1024))
        lines = handle.readlines()[-(MAX_DIAGNOSTIC_LINES - 1):]
        lines.append((json.dumps(event) + "\n").encode())
        handle.seek(0)
        handle.write(b"".join(lines))
        handle.truncate()


def _sweep_when_due(root: Path, events: CacheEvents) -> None:
    """Sweep unless a sweep ended under ``SWEEP_SECONDS`` ago (its time is what ``.lock`` holds) or one is running."""
    fd = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not _sweep_due(fd):
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        if _sweep_due(fd):  # nobody ended one between the first look and the lock
            events.filesystem.sweep(root, time.time(), events)
            os.pwrite(fd, repr(time.time()).ljust(20).encode(), 0)  # unrounded: rounded up, it is in the future
    finally:
        os.close(fd)


def _sweep_due(fd: int) -> bool:
    try:
        last = float(os.pread(fd, 20, 0) or 0)
    except ValueError:
        return True
    return not 0 <= time.time() - last < SWEEP_SECONDS


def _sweep(root: Path, now: float, events: CacheEvents) -> None:
    entries: list[tuple[float, Path, os.stat_result]] = []
    for path in root.iterdir():
        if path.name in {".lock", *_DIAGNOSTIC_FILES}:
            continue
        info = _kept(path, now, events)
        if info is not None and not path.name.startswith(_TEMPORARY):  # one being written makes room for nobody
            entries.append((info.st_mtime, path, info))
    count, total = len(entries), sum(info.st_size for _, _, info in entries)
    for _, path, listed in sorted(entries):
        if count <= MAX_ENTRIES and total <= MAX_BYTES:
            break
        kept = _evicted(path, listed)
        count -= kept is None
        total += (kept or 0) - listed.st_size


def _evicted(path: Path, listed: os.stat_result) -> int | None:
    """Remove the entry the sweep ``listed``: ``None`` once it is gone, else the size of the newer entry a save put
    in its place since. That one was just confirmed, so it stays; the listing of a full folder takes long enough
    for it to happen."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (info.st_dev, info.st_ino, info.st_mtime_ns) != (listed.st_dev, listed.st_ino, listed.st_mtime_ns):
        return info.st_size
    path.unlink(missing_ok=True)
    return None


def _kept(path: Path, now: float, events: CacheEvents) -> os.stat_result | None:
    """The entry's status, or ``None`` once it is gone: removed here when damaged, too old or no entry at all."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None  # a save's temporary file that has its final name by now
    now = max(now, time.time())  # an entry saved since the caller read its clock is not from the future
    cause = _eviction_cause(info, now) if path.suffix == ".json" else ""
    if cause:
        events.fail("damaged", "evict", _entry_key(path), cause, DamagedEntry(cause))
    if cause or path.suffix != ".json" or now - info.st_mtime >= MAX_AGE_SECONDS:
        path.unlink(missing_ok=True)
        return None
    return info


def _entry_key(path: Path) -> str:
    import hashlib  # this file loads with every gh call, and most calls never touch the store

    return path.stem if re.fullmatch(r"[0-9a-f]{64}", path.stem) else hashlib.sha256(path.name.encode()).hexdigest()


def _eviction_cause(info: os.stat_result, now: float) -> str:
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        return "permission"
    if info.st_size > MAX_ENTRY_BYTES:
        return "oversize"
    return "future-mtime" if info.st_mtime > now else ""


def _checksum(etag: str, body: bytes) -> str:
    import hashlib

    return hashlib.sha256(etag.encode() + b"\0" + body).hexdigest()


def _read(path: Path) -> StoredEntry:
    import base64

    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError(errno.EACCES, "cache entry is not private")
        data = json.loads(handle.read(MAX_ENTRY_BYTES + 1))
    if not isinstance(data, dict) or not isinstance(data.get("etag"), str):
        raise DamagedEntry("schema")
    etag = data["etag"]
    if not _ETAG.fullmatch(etag) or not isinstance(data.get("body"), str):
        raise DamagedEntry("schema")
    try:
        body = base64.b64decode(data["body"], validate=True)
    except ValueError as exc:
        raise DamagedEntry("base64") from exc
    if data.get("sha256") != _checksum(etag, body):
        raise DamagedEntry("checksum")
    return StoredEntry(etag, body, info.st_mtime)


def load(root: Path, key: str, events: CacheEvents | None = None) -> StoredEntry | None:
    """A verified entry with its confirmation time, or a miss on missing, old, corrupt or inaccessible storage."""
    events = events or CacheEvents(root)
    operation = "load"
    try:
        _private_directory(root)
        operation = "evict"
        _sweep_when_due(root, events)
        path = root / f"{key}.json"
        _kept(path, time.time(), events)  # removes one that may not be served, so the read below misses
        operation = "load"
        try:
            entry = events.filesystem.read(path)
        except FileNotFoundError:
            return None  # Only an absent entry is an ordinary miss.
        # The age of the bytes read: the path was checked a moment earlier.
        return entry if time.time() - entry.confirmed_at < MAX_AGE_SECONDS else None
    except (OSError, ValueError, TypeError) as exc:
        outcome = "damaged" if isinstance(exc, (ValueError, TypeError)) else "store-error"
        events.fail(outcome, operation, "" if operation == "evict" else key, failure_cause(exc), exc)
        return None


def _atomic_write(path: Path, payload: bytes) -> None:
    import tempfile

    # Named as an entry: a sweep removes any other file at once, and this one is being written.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=_TEMPORARY, suffix=".json")
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def save(root: Path, key: str, etag: str, body: bytes, events: CacheEvents | None = None) -> None:
    """Atomically save a bounded entry, then evict the oldest ones when a sweep is due."""
    if not _ETAG.fullmatch(etag) or len(body) > MAX_ENTRY_BYTES:
        return
    import base64

    payload = json.dumps({"etag": etag, "body": base64.b64encode(body).decode(),
                          "sha256": _checksum(etag, body)}).encode()
    if len(payload) > min(MAX_ENTRY_BYTES, MAX_BYTES):
        return
    events = events or CacheEvents(root)
    operation = "save"
    try:
        _private_directory(root)
        events.filesystem.write(root / f"{key}.json", payload)
        operation = "evict"
        _sweep_when_due(root, events)
    except OSError as exc:
        events.fail("store-error", operation, "" if operation == "evict" else key, failure_cause(exc), exc)


class FileOperations:
    """Filesystem boundaries injectable per call; failure tests need no private-function replacement."""

    def __init__(self, read: Callable[[Path], StoredEntry] = _read,
                 write: Callable[[Path, bytes], None] = _atomic_write,
                 sweep: Callable[[Path, float, CacheEvents], None] = _sweep,
                 diagnostic: Callable[[Path, dict[str, object]], None] = _diagnostic) -> None:
        self.read, self.write, self.sweep, self.diagnostic = read, write, sweep, diagnostic
