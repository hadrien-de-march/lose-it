#!/usr/bin/env python3
"""How many requests a ``gh api --paginate`` read really sent, for the call ledger.

GitHub charges one call per page, but the ledger wrote one line per read and nobody knew its page count: the readers
counted each such line as 2. On 2026-12-24 the user login's 5,000 calls ran out in an hour for which the ledger held
about 3,100, and nothing told how much of the difference was pages and how much a caller outside the ledger.

With ``GH_DEBUG=1`` gh logs each request it sends on stderr, no header and no body::

    * Request at 2026-12-24 23:15:28.522002 +0100 CET m=+0.642500001
    * Request to https://<API host>/repos/o/r/pulls?per_page=20
    * Request took 393.818ms

A request that got no answer has one more line there, ``* <the network error>``, which gh then says again in its own
words. ``gh_etag_cache.prepare`` hands such a read a :class:`PagedRead`; the floor runs it as the child it already was
(no process more), and :class:`PageLog` takes exactly those lines out of its stderr and counts them. Every other byte
passes in order, at once; stdout is the caller's own, untouched; the exit code is gh's.

Left alone (:func:`wants_count`): a ``critical`` read, which is exec'd and has no parent to count for it; a caller that
set ``GH_DEBUG`` or ``DEBUG`` itself and wants that log; ``--verbose``, which logs elsewhere; an endpoint with a
``{placeholder}``, for which gh runs git and logs that too. When gh's log does not read as above, the count is 0: the
ledger line says ``requests_unread`` and its readers keep the stated weight.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence

from gh_etag_store import CacheEvents
from gh_quota_argv import call_shape, is_core_read

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import BinaryIO

LOG_START = b"* Request "
REQUEST_AT = re.compile(rb"\* Request at \d{4}-\d\d-\d\d .+")
REQUEST_TO = re.compile(rb"\* Request to https?://\S+")
REQUEST_TOOK = re.compile(rb"\* Request took \S+")
#: A line that starts like the log and grows past this is not one: it is passed on instead of being held back.
MAX_LOG_LINE = 16384


def wants_count(argv: Sequence[str], env: Mapping[str, str]) -> bool:
    """Whether this read's pages can be counted without changing what its caller sees."""
    if argv[:1] != ["api"] or "--paginate" not in argv or "--verbose" in argv or not is_core_read(argv):
        return False
    if env.get("HSTACK_GH_CLASS", "").strip().lower() == "critical" or env.get("GH_DEBUG") or env.get("DEBUG"):
        return False
    return "{" not in call_shape(argv)["endpoint"]


class PageLog:
    """Takes gh's request log out of a stream of stderr chunks and counts the requests."""

    def __init__(self) -> None:
        self.held = b""  # the start of a line that may still turn out to be the log's
        self.passing = False  # inside a line that is the caller's: its rest passes too
        self.open = False  # between a request's first and last log line
        self.started = self.sent = 0

    def feed(self, chunk: bytes) -> bytes:
        """The caller's bytes of ``chunk``, in order; a line that may be the log's waits for its end."""
        data, self.held, out = self.held + chunk, b"", bytearray()
        while data:
            line, newline, rest = data.partition(b"\n")
            if self.passing:
                self.passing = not newline
            elif not newline and self._may_be_log(line):
                self.held = line
                break
            elif not newline:
                self.passing = True
            elif self._is_log(line):
                data = rest
                continue
            out += line + newline
            data = rest
        return bytes(out)

    def rest(self) -> bytes:
        """What is still held once the stream ended: an unfinished line, the caller's unless it is the log's."""
        line, self.held = self.held, b""
        return b"" if line and self._is_log(line) else line

    def requests(self) -> int:
        """The requests sent, or 0 when the log does not read as expected (each request has its two first lines)."""
        return self.sent if self.sent == self.started else 0

    def _may_be_log(self, line: bytes) -> bool:
        start = LOG_START[:2] if self.open else LOG_START
        return len(line) <= MAX_LOG_LINE and (line.startswith(start) or start.startswith(line))

    def _is_log(self, line: bytes) -> bool:
        if REQUEST_AT.fullmatch(line):
            self.started, self.open = self.started + 1, True
        elif REQUEST_TO.fullmatch(line):
            self.sent += 1
        elif REQUEST_TOOK.fullmatch(line):
            self.open = False
        else:
            return self.open and line.startswith(LOG_START[:2])  # the network error of the request being logged
        return True


class PagedRead:
    """A paginated read run as the floor's child, with the members the floor reads of a ``CachedRequest``."""

    cached = None  # nothing is replayed, so no 304 trailer is ever stripped from stderr
    trailer = b""

    def __init__(self, argv: Sequence[str], env: Mapping[str, str], events: CacheEvents) -> None:
        self.argv, self.env, self.events = list(argv), dict(env), events
        #: The child's own environment: the floor's quota probe runs in ``env`` and must not log.
        self.child_env = {**self.env, "GH_DEBUG": "1"}
        self.log = events.page_log = PageLog()
        self.stdout: BinaryIO = os.fdopen(os.dup(1), "wb")

    @property
    def outcome(self) -> str:
        return self.events.outcome

    def floor_hit(self, klass: str, env: Mapping[str, str], now: float | None = None) -> int | None:
        """Never: nothing is stored, so every read is sent."""
        return None

    def finish(self, code: int, stdout: object, stderr: bytes, *, refused: bool = False) -> int:
        """Emit what is left of gh's stderr, keep the count for the ledger, and give gh's own exit code back."""
        left = self.log.feed(stderr) + self.log.rest()
        self.events.page_log, self.events.requests = None, self.log.requests()
        self.events.write_stderr(left)
        return code if code >= 0 else 128 - code
