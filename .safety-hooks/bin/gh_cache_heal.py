#!/usr/bin/env python3
"""Remove gh's cached GraphQL rate-limit answers once gh reports a rate limit.

``gh`` answers some GraphQL reads from its own HTTP cache: with ``--label`` or ``--search``, ``gh issue list`` first
sends a feature-detection query (the ``SearchType`` enum introspection) through a cached client. An answer cached while
the account's GraphQL bucket was empty is HTTP 200 carrying a GraphQL error whose ``type`` is ``RATE_LIMITED`` and
whose ``code`` is ``graphql_rate_limit``, and gh serves it again for every later call until the entry expires. On
2026-12-19 that answer, cached at 02:15 Paris, failed every labelled issue listing for five hours while the GraphQL
bucket read 4,935 of 5,000; the merge janitor's deferral dedup check failed on every tick and three PRs could neither
file their MEDIUM trackers nor merge. Moving the one entry aside healed it at once.

The safety wrapper (``gh``) and the daemons' quota shim (``gh-only/gh``) copy gh's stderr through a watcher when it is
not a terminal. When that stderr says an API rate limit was exceeded, ``purge_rate_limited_entries`` scans gh's cache
folder once and deletes ONLY the entries whose cached HTTP response parses to a JSON body with such an error object;
an entry that merely mentions the phrase inside a string value, an unparsable entry, a symlink and anything outside
the cache folder's ``xx/yy/<rest>`` key layout stay. A genuine exhaustion re-fails honestly at GitHub; the next call
after recovery heals. Each removal is said on stderr, naming the cache key, never the body. A folder or entry that
cannot be read is said too, after the readable rest was scanned: it may be the poisoned one.

The watcher sees gh's stderr, never its exit status. So only a diagnostic line of gh starts a scan, not the phrase
inside a JSON answer that ``GH_DEBUG=api`` prints there.

``HSTACK_GH_CACHE_HEAL=0`` turns the watcher off.
"""

from __future__ import annotations

import errno
import io
import os
import re
import signal
import stat
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from itertools import islice
from pathlib import Path

#: What gh prints when GitHub refused a call for the rate limit (``GraphQL: API rate limit already exceeded ...``),
#: alone or after what gh was doing (``failed to get runs: HTTP 403: ...``). A quote or brace before it: a JSON answer.
RATE_LIMIT_STDERR = re.compile(
    r"""^[^"{}\n]*\b(?:GraphQL|gh|HTTP [0-9]{3}):[ \t]+API rate limit (?:already )?exceeded\b""",
    re.IGNORECASE | re.MULTILINE)
#: The GraphQL error object fields that prove a cached answer is a rate-limit refusal.
RATE_LIMIT_TYPES = frozenset({"RATE_LIMITED"})
RATE_LIMIT_CODES = frozenset({"graphql_rate_limit"})
#: A rate-limit answer is about 1.4 KB with its headers; a larger entry is never read.
MAX_ENTRY_BYTES = 16 * 1024
#: The most cache entries one scan looks at.
MAX_ENTRIES = 50_000
#: How much of gh's stderr the watcher keeps to judge (the error is its last line).
STDERR_TAIL_BYTES = 64 * 1024
OFF_VAR = "HSTACK_GH_CACHE_HEAL"
_SHARD = re.compile(r"[0-9a-f]{2}")


def enabled(env: Mapping[str, str]) -> bool:
    """False when ``HSTACK_GH_CACHE_HEAL=0`` turns the self-heal off."""
    return env.get(OFF_VAR, "").strip() != "0"


def gh_cache_dir(env: Mapping[str, str]) -> Path | None:
    """gh's cache folder, by gh's own rule: ``$XDG_CACHE_HOME/gh``, else ``$HOME/.cache/gh``; None without either."""
    xdg = env.get("XDG_CACHE_HOME", "")
    if xdg:
        return Path(xdg) / "gh"
    home = env.get("HOME", "")
    return Path(home) / ".cache" / "gh" if home else None


def stderr_reports_rate_limit(text: str) -> bool:
    """True when gh's stderr says GitHub refused a call for the rate limit."""
    return RATE_LIMIT_STDERR.search(text) is not None


class _CachedBytes:
    """The socket ``http.client.HTTPResponse`` reads a cached response from."""

    def __init__(self, data: bytes) -> None:
        self._data = data

    def makefile(self, mode: str) -> io.BytesIO:
        return io.BytesIO(self._data)


def response_body(raw: bytes) -> bytes | None:
    """The decoded body of a cached HTTP response (gh stores ``http.Response.Write`` output); None if unparsable."""
    import gzip  # these four only when gh reported a rate limit: this file starts with every gh call
    import http.client
    import socket
    from typing import cast

    response = http.client.HTTPResponse(cast(socket.socket, _CachedBytes(raw)))
    try:
        response.begin()
        body = response.read()
        if (response.getheader("Content-Encoding") or "").strip().lower() == "gzip":
            body = gzip.decompress(body)
    except (http.client.HTTPException, OSError, ValueError, EOFError):
        return None
    return body


def is_rate_limit_body(body: bytes) -> bool:
    """True when a JSON body carries a GraphQL error object of type ``RATE_LIMITED`` or code ``graphql_rate_limit``."""
    if b"RATE_LIMITED" not in body and b"graphql_rate_limit" not in body:
        return False
    import json

    try:
        document = json.loads(body)
    except ValueError:
        return False
    errors = document.get("errors") if isinstance(document, dict) else None
    if not isinstance(errors, list):
        return False
    return any(isinstance(error, dict) and (error.get("type") in RATE_LIMIT_TYPES
                                            or error.get("code") in RATE_LIMIT_CODES) for error in errors)


class CacheUnreadable(OSError):
    """Part of gh's cache folder was not read or cleaned, so a poisoned entry may still be there."""


def _read_entry(path: Path, expected: os.stat_result) -> bytes | None:
    """The entry's bytes, read without following a symlink; None if it changed since ``expected``."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ELOOP):  # removed, or replaced by a symlink, since ``expected``
            return None
        raise
    with os.fdopen(fd, "rb") as handle:
        if not _same_file(os.fstat(handle.fileno()), expected):
            return None
        return handle.read(MAX_ENTRY_BYTES + 1)


def _same_file(seen: os.stat_result, expected: os.stat_result) -> bool:
    return (seen.st_ino, seen.st_dev, seen.st_size, seen.st_mtime_ns) == (
        expected.st_ino, expected.st_dev, expected.st_size, expected.st_mtime_ns)


def _collect(exc: OSError, path: Path, unread: list[OSError]) -> None:
    """Keep an error for the end of the scan, with the path it is about: a read through a descriptor names none."""
    if exc.filename is None:
        exc.filename = str(path)
    unread.append(exc)


def _is_shard(entry: os.DirEntry[str], unread: list[OSError]) -> bool:
    try:
        return _SHARD.fullmatch(entry.name) is not None and entry.is_dir(follow_symlinks=False)
    except OSError as exc:
        _collect(exc, Path(entry.path), unread)
        return False


def _subdirs(folder: Path, unread: list[OSError]) -> Iterator[Path]:
    """The two-hex-digit shard folders gh's cache keys live under; never a symlinked one. A folder that is gone holds
    none; one that cannot be read is added to ``unread`` and never hides its siblings."""
    names: list[str] = []
    try:
        with os.scandir(folder) as listing:
            names.extend(entry.name for entry in listing if _is_shard(entry, unread))
    except FileNotFoundError:
        pass
    except OSError as exc:
        _collect(exc, folder, unread)
    yield from (folder / name for name in sorted(names))


def _shard_entries(shard: Path, most: int, unread: list[OSError]) -> list[Path]:
    """At most ``most`` entries of one shard folder, as listed: nothing is known of them yet."""
    found: list[Path] = []
    try:
        with os.scandir(shard) as listing:
            found.extend(Path(entry.path) for entry in islice(listing, most))
    except FileNotFoundError:
        pass  # the whole shard is gone
    except OSError as exc:
        _collect(exc, shard, unread)
    return found


def cache_entries(cache_dir: Path, most: int, unread: list[OSError]) -> Iterator[Path]:
    """At most ``most`` entries at ``<cache_dir>/xx/yy/<rest>`` (gh's key layout), whatever they are, so that the bound
    covers every entry listed, one that is gone since included; a folder that cannot be read is added to ``unread``."""
    for first in _subdirs(cache_dir, unread):
        for second in _subdirs(first, unread):
            found = _shard_entries(second, most, unread)
            yield from found
            most -= len(found)
            if most <= 0:
                return


def cache_key(cache_dir: Path, path: Path) -> str:
    """The cache key gh derived the entry's path from: its three path parts joined."""
    return "".join(path.relative_to(cache_dir).parts)


def _say(message: str) -> None:
    print(message, file=sys.stderr)


def _remove_if_poisoned(path: Path) -> bool:
    """Delete one entry when it holds a cached rate-limit error; one that changes or goes meanwhile is left alone."""
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_ENTRY_BYTES:
            return False
        raw = _read_entry(path, info)
        body = response_body(raw) if raw is not None and len(raw) <= MAX_ENTRY_BYTES else None
        if body is None or not is_rate_limit_body(body) or not _same_file(os.lstat(path), info):
            return False
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def purge_rate_limited_entries(cache_dir: Path, log: Callable[[str], None] = _say) -> int:
    """Delete the entries of gh's cache folder that hold a cached GraphQL rate-limit error; the count removed.

    A missing folder removes nothing. An entry that changed between its check and its deletion stays.
    A folder or entry that cannot be read or removed never stops the scan: ``CacheUnreadable`` is raised at its end,
    naming each one, and also when the scan stopped at its bound with entries left.
    """
    removed, missed = 0, list[str]()
    unread: list[OSError] = []
    for scanned, path in enumerate(cache_entries(cache_dir, MAX_ENTRIES + 1, unread)):
        if scanned >= MAX_ENTRIES:
            missed.append(f"the scan stopped after {MAX_ENTRIES} entries of {cache_dir}, the rest was not examined")
            break
        try:
            if not _remove_if_poisoned(path):
                continue
        except OSError as exc:
            _collect(exc, path, unread)
            continue
        removed += 1
        log(f"hstack/gh: removed gh's cached GraphQL rate-limit answer {cache_key(cache_dir, path)} from {cache_dir}; "
            "the next call asks GitHub again")
    if unread:
        causes = "; ".join(f"{type(exc).__name__}: {exc}" for exc in unread)
        missed.append(f"{len(unread)} place(s) could not be read or cleaned: {causes}")
    if missed:
        raise CacheUnreadable(f"{'; '.join(missed)}; {removed} entries removed elsewhere")
    return removed


def heal_after_stderr(text: str, env: Mapping[str, str]) -> int:
    """After gh wrote ``text`` on stderr: purge gh's cache when it reports a rate limit; the count removed."""
    if not enabled(env) or not stderr_reports_rate_limit(text):
        return 0
    cache_dir = gh_cache_dir(env)
    if cache_dir is None:
        _say("hstack/gh: gh reported a rate limit, but neither XDG_CACHE_HOME nor HOME names gh's cache folder; "
             "a cached rate-limit answer is not purged")
        return 0
    try:
        return purge_rate_limited_entries(cache_dir)
    except OSError as exc:
        _say(f"hstack/gh: gh cache purge failed at {cache_dir} ({type(exc).__name__}: {exc})")
        return 0


def _write_all(fd: int, data: bytes) -> bool:
    """Write every byte to ``fd``; False once it is broken (the watcher then only drains)."""
    view = memoryview(data)
    while view:
        try:
            view = view[os.write(fd, view):]
        except OSError:
            return False
    return True


def relay(read_fd: int, out_fd: int, env: Mapping[str, str]) -> int:
    """Copy ``read_fd`` to ``out_fd`` until EOF, keeping the tail; then heal on a rate-limit report."""
    tail, writable = b"", True
    while chunk := os.read(read_fd, 65536):
        writable = writable and _write_all(out_fd, chunk)
        tail = (tail + chunk)[-STDERR_TAIL_BYTES:]
    return heal_after_stderr(tail.decode("utf-8", "replace"), env)


def _watcher(read_fd: int, write_fd: int, env: Mapping[str, str]) -> None:
    """The forked watcher: it ignores the signals sent to gh's process group (it ends with the pipe), holds no
    stdin or stdout of the caller, and always exits through ``os._exit``, draining the pipe even on its own bug."""
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, signal.SIG_IGN)
        for fd in (write_fd, 0, 1):
            try:
                os.close(fd)
            except OSError:
                pass  # already closed by the caller: nothing is held
        relay(read_fd, 2, env)
    except BaseException as exc:  # noqa: BLE001 - a watcher bug must never block gh on a full stderr pipe
        _say(f"hstack/gh: gh cache watcher failed ({type(exc).__name__}: {exc}); draining gh's stderr")
        while os.read(read_fd, 65536):
            pass
    finally:
        sys.stderr.flush()
        os._exit(0)


def watch_stderr(env: Mapping[str, str]) -> bool:
    """Route this process's stderr through a forked watcher (``relay``); False when stderr is a terminal, absent
    or the self-heal is off. The watcher closes stdin and stdout and outlives no one: it ends when every writer of
    the pipe, the gh this process becomes included, has exited."""
    try:
        if not enabled(env) or os.isatty(2):
            return False
        os.fstat(2)
    except OSError:
        return False
    read_fd, write_fd = os.pipe()
    if os.fork() == 0:
        _watcher(read_fd, write_fd, env)
    os.close(read_fd)
    os.dup2(write_fd, 2)
    os.close(write_fd)
    return True


def _tail(path: Path) -> str:
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - STDERR_TAIL_BYTES))
        return handle.read().decode("utf-8", "replace")


def _run_floor(real_gh: str, gh_args: Sequence[str]) -> int:
    """The wrapper's metered call: this process watches its own stderr, then runs the quota floor on ``gh_args``."""
    watch_stderr(os.environ)
    from gh_quota_floor import main as run_floor

    return run_floor(["run", "--gh", real_gh, "--", *gh_args])


def main(argv: Sequence[str]) -> int:
    """``run-floor REAL_GH GH_ARGS...`` and ``after-stderr FILE`` (the wrapper), or ``purge [CACHE_DIR]`` (by hand)."""
    if len(argv) >= 2 and argv[0] == "run-floor":
        return _run_floor(argv[1], argv[2:])
    if len(argv) == 2 and argv[0] == "after-stderr":
        heal_after_stderr(_tail(Path(argv[1])), os.environ)
        return 0
    if argv[:1] == ["purge"] and len(argv) <= 2:
        cache_dir = Path(argv[1]) if len(argv) == 2 else gh_cache_dir(os.environ)
        if cache_dir is None:
            _say("hstack/gh: neither XDG_CACHE_HOME nor HOME is set; pass gh's cache folder")
            return 2
        try:
            print(f"removed {purge_rate_limited_entries(cache_dir)}")
        except OSError as exc:
            _say(f"hstack/gh: gh cache purge failed at {cache_dir} ({type(exc).__name__}: {exc})")
            return 1
        return 0
    _say("usage: gh_cache_heal.py run-floor REAL_GH GH_ARGS... | after-stderr FILE | purge [CACHE_DIR]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
