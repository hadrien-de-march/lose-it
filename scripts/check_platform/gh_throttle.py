"""Bounded retries of a ``gh`` call GitHub throttled, one budget per board run (hstack#6443, hstack#6433).

GitHub's secondary rate limit comes in bursts: a call it refuses with ``You have exceeded a secondary rate limit`` or
HTTP 429 usually answers a few seconds later. Such a call is read again after a backoff (:data:`BACKOFF_SECONDS`), at
most once per wait of that list for one call and :data:`RETRIES_PER_RUN` times per board run, whichever door the call
takes: the board's own reader (:func:`throttled_runner`, wrapped once in ``cli.build_context``) and an owner's runner
(``owner_reader``) draw on the SAME :class:`ThrottleBudget`, registered against the run's reader (:func:`share`,
:func:`budget_of`). Past either bound the refused answer is returned as it is, so its row reads UNKNOWN naming it, and
one throttled account can never stretch a board past its interval. Every retry, and the first refusal past the run's
bound, is named on stderr. A retry is a second request of the same read: it is not counted as another board call. The
section deadline (``section_clock``) still bounds every wait: a backoff sleep is interrupted by it.

A read whose transport failed before GitHub answered in full (:data:`TRANSIENT_MARKERS`: a TLS handshake or dial
timeout, a reset connection, an unexpected EOF, a broken HTTP/2 stream; :data:`TRANSPORT_PATTERNS`: a refused or
timed-out connection, a bare EOF) is retried the same way, on the same bounds: on 2026-12-15 one ``net/http: TLS
handshake timeout`` turned all three rows of the reviews section UNKNOWN for an hour, on 2026-12-27 one ``stream error:
stream ID 1; CANCEL`` all five ``ci_pool_tier_wait_*`` rows, on 2026-12-28 one ``operation timed out`` the same five.
So is a read GitHub answered with a server error (HTTP 5xx), except the job pages of ``pool_tier_jobs``: it reads those
again itself, at a smaller page size, because a heavy page fails at the same size every time. Any other failure (a 404,
the REST quota floor's own refusal) is never retried here: a GraphQL error or a 4xx is GitHub's answer, whatever it
quotes.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from weakref import WeakKeyDictionary

#: What a throttled answer's stderr carries, matched case-insensitively.
THROTTLE_MARKERS = ("secondary rate limit", "http 429")
#: What a read whose transport failed before any GitHub answer carries (gh's Go HTTP client), matched the same way.
TRANSIENT_MARKERS = ("tls handshake timeout", "connection reset by peer", "i/o timeout", "unexpected eof",
                     "stream error: stream id")
#: Transport failures past these, as the ``scripts`` group's helper lists them; a 5xx is :data:`_SERVER_ERROR_RE`'s.
TRANSPORT_PATTERNS = (r"connection refused|operation timed out|context deadline exceeded", r":[ \t]*eof[ \t\r]*$")
#: A GraphQL error or a 4xx is GitHub's answer, never a transport failure: it vetoes every transient match.
NOT_TRANSPORT_RE = re.compile(r"^\s*(?:gh:\s*)?graphql:|\bhttp(?:/[\d.]+)? 4\d\d\b", re.M)
#: GitHub's own failure, in gh's words, and the pages ``pool_tier_jobs`` reads again itself.
_SERVER_ERROR_RE = re.compile(r"\bhttp(?:/[\d.]+)? 5\d\d\b")
_JOB_PAGES_RE = re.compile(r"/attempts/\d+/jobs\?per_page=\d+&page=")  # ``pool_tier_jobs.jobs_path``
#: The waits before each retry of one call; their count is the per-call bound.
BACKOFF_SECONDS = (5.0, 20.0)
RETRIES_PER_RUN = 6

Proc = subprocess.CompletedProcess[str]
Runner = Callable[[Sequence[str]], Proc]


@dataclass
class ThrottleBudget:
    """The throttle retries one board run may still spend, and whether running out was already named."""

    left: int = RETRIES_PER_RUN
    spent_named: bool = False


_BUDGETS: WeakKeyDictionary[object, ThrottleBudget] = WeakKeyDictionary()


def share(reader: object, budget: ThrottleBudget) -> None:
    """Register ``budget`` as the run's budget of ``reader`` (the board's ``GhReader``)."""
    _BUDGETS[reader] = budget


def budget_of(reader: object) -> ThrottleBudget:
    """The run's budget of ``reader``; a reader nobody registered gets its own, as bounded."""
    return _BUDGETS.setdefault(reader, ThrottleBudget())


def is_throttled(proc: Proc) -> bool:
    text = (proc.stderr or "").lower()
    return proc.returncode != 0 and any(marker in text for marker in THROTTLE_MARKERS)


def transient_cause(proc: Proc) -> str | None:
    """The transport failure a failed read names (a :data:`TRANSIENT_MARKERS` entry, or the text a
    :data:`TRANSPORT_PATTERNS` entry matched), else ``None``. A 5xx that quotes such words is GitHub's answer:
    :func:`server_error` decides it, and leaves the job pages to their own reader."""
    text = (proc.stderr or "").lower()
    if proc.returncode == 0 or NOT_TRANSPORT_RE.search(text) or _SERVER_ERROR_RE.search(text):
        return None
    matches = (re.search(pattern, text, re.M) for pattern in (*map(re.escape, TRANSIENT_MARKERS), *TRANSPORT_PATTERNS))
    return next((found.group(0).strip(": \t\r\n") for found in matches if found), None)


def server_error(proc: Proc, what: str) -> str | None:
    """The server error a failed read names (``http 502``), else ``None``; never for ``pool_tier_jobs``'s pages."""
    found = _SERVER_ERROR_RE.search((proc.stderr or "").lower()) if proc.returncode != 0 else None
    return found.group(0) if found and _JOB_PAGES_RE.search(what) is None else None


def _retry_cause(proc: Proc, what: str) -> str | None:
    """Why ``proc`` is read again (``GitHub throttled ...``, ``... failed before GitHub answered``, ``GitHub answered
    ... with a server error``), else ``None``."""
    if is_throttled(proc):
        return f"GitHub throttled {what}"
    transient, failed = transient_cause(proc), server_error(proc, what)
    if transient is None and failed is not None:
        return f"GitHub answered {what} with a server error ({failed})"
    return f"{what} failed before GitHub answered ({transient})" if transient else None


def retry_throttled(budget: ThrottleBudget, call: Callable[[], Proc], what: str) -> Proc:
    """``call()``, read again after each backoff while GitHub throttles it, its transport fails or GitHub answers a
    server error, within the call's and the run's bounds."""
    proc = call()
    for delay in BACKOFF_SECONDS:
        cause = _retry_cause(proc, what)
        if cause is None:
            return proc
        if budget.left <= 0:
            if not budget.spent_named:
                budget.spent_named = True
                print(f"check-platform: {cause}; the {RETRIES_PER_RUN} throttle retries of this board run are spent, "
                      "so it and every later throttled call read as they answered", file=sys.stderr)
            return proc
        budget.left -= 1
        print(f"check-platform: {cause}; read again in {delay:g}s ({budget.left} throttle retries left this board "
              "run)", file=sys.stderr)
        time.sleep(delay)
        proc = call()
    return proc


def throttled_runner(runner: Runner, budget: ThrottleBudget) -> Runner:
    """``runner`` with its throttled answers retried on ``budget``."""

    def run(argv: Sequence[str]) -> Proc:
        return retry_throttled(budget, lambda: runner(argv), f"gh {' '.join(argv[:2])}")

    return run
