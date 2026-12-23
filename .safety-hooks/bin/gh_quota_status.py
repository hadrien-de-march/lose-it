#!/usr/bin/env python3
"""The HTTP status of a ``gh api --include`` read, for the call ledger (hstack#6796 step 2a).

A caller that sends its own conditional request (``gh api --include -H 'If-None-Match: ...'``, as
``scripts/_gh_rest_etag_cache.py`` does for ``own_pr_review_state``) gets a ``304 Not Modified`` for an unchanged
resource, which GitHub does not count against the REST bucket. The ETag cache (``gh_etag_cache.py``) cannot hold such a
read (``--include`` prints the headers, which a replay could not reproduce), so before this module its ledger line said
``"cache": "bypass", "bypass_cause": "flag:--include"`` and nothing else: every one of those reads was counted as
charged (2026-12-21: 1,691 calls/h for ``own_pr_review_state.py``, with no way to tell how many were free).

``gh_etag_cache.prepare`` hands such a read a :class:`StatusRead`, and the floor runs it the way it runs a cached GET
(its child, stderr streamed as it comes). Its stdout is NOT buffered: a thread copies every byte gh writes to this
process's stdout as it arrives, in order and unchanged, and reads only the status line ``--include`` prints first
(``HTTP/2.0 304 Not Modified``). The exit code is gh's own. The ledger line then carries ``http_status``.

Only a read whose status line is the first thing on stdout qualifies (``wants_status``): a REST core read with
``--include`` (or ``-i``), never paginated (one status per page), never ``--slurp``, ``--silent`` or ``--verbose``,
and never on a terminal or with the cache turned off (the cache's own ``terminal`` and ``disabled`` causes).
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Iterator, Mapping, Sequence

from gh_etag_store import CacheEvents
from gh_quota_argv import _API_VALUE_FLAGS, is_core_read

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import BinaryIO

#: The ETag cache's bypass causes under which stdout is a terminal, the cache is off, or the call is no ``gh api``.
UNTOUCHED_CAUSES = frozenset({"not-api", "disabled", "terminal"})
#: Flags under which the first line on stdout is not the one response's status line.
NO_STATUS_FLAGS = frozenset({"--paginate", "--slurp", "--silent", "--verbose"})
INCLUDE_FLAGS = frozenset({"-i", "--include"})
#: ``gh api --include`` starts its output with the status line, as ``gh_etag_response.read_response`` reads it.
STATUS_LINE = re.compile(rb"HTTP/\S+ ([1-5][0-9]{2})[ \r\n]")
HEAD_BYTES = 64
CHUNK_BYTES = 65536
#: The values that set a boolean flag false (``--include=false``, ``-i=0``), as gh's flag parser reads them.
OFF = frozenset({"=false", "=0", "=f"})
#: The signal a writer whose reader went away gets; a process killed by it exits 128 + it in a shell.
SIGPIPE = 13


def _flags(args: Sequence[str]) -> Iterator[str]:
    """Each flag of ``gh api ARGS`` (a short cluster's booleans one by one), a value flag's value skipped; a boolean
    set false (``--include=false``) is not given."""
    index = 0
    while index < len(args):
        arg, index = args[index], index + 1
        if arg == "--":
            return
        if arg.startswith("--"):
            flag, sep, value = arg.partition("=")
            index += 1 if flag in _API_VALUE_FLAGS and not sep else 0
            if f"={value.lower()}" not in OFF:
                yield flag
        elif arg.startswith("-") and len(arg) > 1:
            for position, short in enumerate(arg[1:], start=1):
                if short == "=" or (f"-{short}" not in _API_VALUE_FLAGS and arg[position + 1:].lower() in OFF):
                    break
                yield f"-{short}"
                if f"-{short}" in _API_VALUE_FLAGS:
                    index += 1 if position == len(arg) - 1 else 0
                    break


def wants_status(argv: Sequence[str], bypass_cause: str) -> bool:
    """Whether a read the ETag cache let by (``bypass_cause``) prints its one status line first on a piped stdout."""
    if bypass_cause in UNTOUCHED_CAUSES or argv[:1] != ["api"] or not is_core_read(argv):
        return False
    flags = set(_flags(argv[1:]))
    return bool(flags & INCLUDE_FLAGS) and not flags & NO_STATUS_FLAGS


def parse_status(head: bytes) -> int | None:
    """The status code of the line ``head`` starts with, else ``None``."""
    match = STATUS_LINE.match(head)
    return int(match[1]) if match else None


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


class StatusRead:
    """A ``--include`` read run as the floor's child, with the members the floor reads of a ``CachedRequest``: its
    stdout is a pipe a thread relays to ``out_fd`` byte for byte while it reads the status line."""

    cached = None  # nothing is replayed, so no 304 trailer is ever stripped from stderr
    trailer = b""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str], events: CacheEvents, out_fd: int = 1) -> None:
        self.argv, self.env, self.events = list(argv), dict(env), events
        self.status: int | None = None
        self.error: OSError | None = None
        self.reader_gone = False
        read_fd, write_fd = os.pipe()
        self.stdout: BinaryIO = os.fdopen(write_fd, "wb")
        self._relay = threading.Thread(target=self._copy, args=(read_fd, out_fd), daemon=True)
        self._relay.start()

    @property
    def outcome(self) -> str:
        return self.events.outcome

    def floor_hit(self, klass: str, env: Mapping[str, str], now: float | None = None) -> int | None:
        """Never: nothing is stored, so every read is sent."""
        return None

    def _copy(self, read_fd: int, out_fd: int) -> None:
        """Relay until gh closes stdout. Once our own reader is gone, stop and close the pipe, so gh meets the
        broken pipe it would have met writing there itself."""
        head = b""
        try:
            while chunk := os.read(read_fd, CHUNK_BYTES):
                if self.status is None and len(head) < HEAD_BYTES:
                    head += chunk[:HEAD_BYTES]
                    self.status = parse_status(head)
                _write_all(out_fd, chunk)
        except BrokenPipeError:
            self.reader_gone = True  # closing the pipe hands gh the same broken pipe, unless gh already wrote it all
        except OSError as exc:
            self.error = exc
        finally:
            os.close(read_fd)

    def finish(self, code: int, stdout: object, stderr: bytes, *, refused: bool = False) -> int:
        """Wait for the last relayed byte, keep the status for the ledger, then emit gh's remaining stderr. A relay
        that failed (not a reader that went away) left stdout short, so it is said and never exits 0. A reader that
        went away exits 141 (128 + SIGPIPE) even when gh had already written everything and exited 0, as gh writing
        to that reader itself would have."""
        self.stdout.close()
        self._relay.join()
        self.events.http_status = self.status
        self.events.write_stderr(stderr)
        if self.error is not None:
            message = f"hstack/gh: stdout relay of this --include read failed ({self.error}); output incomplete\n"
            self.events.stream_stderr(message.encode())
            code = code or 1
        if self.reader_gone and code == 0:
            code = 128 + SIGPIPE
        return code if code >= 0 else 128 - code
