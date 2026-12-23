#!/usr/bin/env python3
"""Bounded retry of one ``gh`` call GitHub throttled or that timed out: the ONE helper every gh reader shares
(hstack#6433, hstack#6502 item 3).

BEFORE: on 2026-12-14 the push hooks refused pushes for minutes on ``GraphQL: API rate limit already exceeded`` while
``gh api rate_limit`` read 3,891 of 5,000 points left: GitHub's SECONDARY limit, in the primary limit's words. On
2026-12-17 one ``gh issue view`` timed out in a GitHub slowdown and stopped a consumer sync; 10 min later it took 2.6 s.

NOW one decision table, shared by the push hooks, the writer lease, the REST readers and the merge gate. It reads
the answer's STDERR and, for a ``gh api --include`` answer, the HTTP header block at the head of its stdout; never the
payload, so a body that merely quotes these words (an issue about rate limits) is never read as a throttle.
``check_platform/gh_throttle.py`` (the ``deploy-evidence`` group, which can ship without this file) keeps its own
copy of :data:`SECONDARY_MARKERS` and :data:`TRANSIENT_MARKERS`; a test holds the two copies equal.

* ``secondary`` (``secondary rate limit``, HTTP 429, a 403 with ``Retry-After``, or the words ``API rate limit
  already exceeded`` while the primary bucket is NOT empty): retried after ``Retry-After`` when given, else
  :data:`SECONDARY_BACKOFF_SECONDS` (20 s, 60 s, 120 s), each default wait stretched by up to :data:`JITTER` and all
  the waits summing to at most :data:`MAX_TOTAL_WAIT_SECONDS`. Out of retries the answer is still a refusal, and its
  stderr ends with a line that says ``GitHub secondary rate limit; the account is busy; retry in a few minutes``.
* ``primary`` (those words with the GraphQL ``rateLimit`` bucket at 0, ``x-ratelimit-remaining: 0``, or the primary
  limit's own words ``API rate limit exceeded`` on stderr: a call without ``--include`` shows no header): NEVER
  retried. The refusal names the reset time (Paris) when known. ``gh api rate_limit`` is not read: it lied (#6502).
* ``transient`` (a timeout of the call itself, a transport failure before GitHub answered: TLS handshake timeout,
  connection reset or refused, EOF; or HTTP 502/503/504): retried after :data:`TRANSIENT_BACKOFF_SECONDS` (2 s, 5 s,
  15 s), then a loud failure naming the call and the attempts (hstack#6720). A GraphQL error (a ``GraphQL:`` line) or
  a 4xx is NEVER transient, whatever else its text says; a 5xx with ``Retry-After`` is never ``secondary``.
* anything else (404, auth, a GraphQL error, any other 5xx, success) is returned untouched, at once.

Every refused attempt is appended, with its time, to ``refusals.jsonl`` in ``$HSTACK_GH_BACKOFF_LOG_DIR`` (default
``~/.hstack/gh-backoff``) for the board; a failed log write is named on stderr and never changes the answer.
``$HSTACK_GH_BACKOFF_SCHEDULE`` (seconds, e.g. ``0,0,0``) replaces both schedules; a malformed value refuses.

CLI: ``python3 gh_backoff.py [--what TEXT] [--timeout S] -- gh <args>`` runs ``gh`` with that retry, passing its
stdout byte for byte, its stderr (plus this helper's own lines) and its exit status through (a signal death reads
``128 + signal``, as in a shell); stdin is not forwarded: a retry could not replay it. Kept Python 3.8
compatible: the pre-push hook runs whatever ``python3`` is first on PATH.
"""

# ruff: noqa: UP006, UP017, UP037, UP045 -- Python 3.8 compatible on purpose (the pre-push hook runs whatever python3 is
# first on PATH): typing aliases and timezone.utc, never their 3.9+/3.11 spellings.

from __future__ import annotations

import argparse
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, TextIO, Tuple  # noqa: UP035 -- Python 3.8

#: What a secondary-limit answer carries, matched case-insensitively against its stderr and HTTP headers.
SECONDARY_MARKERS = ("secondary rate limit", "http 429")
#: The words GitHub's GraphQL answers use for BOTH limits (the GraphQL bucket tells them apart), and the primary's own.
AMBIGUOUS_MARKERS = ("api rate limit already exceeded",)
PRIMARY_MARKERS = ("api rate limit exceeded",)
#: What a call that failed before GitHub answered carries (gh's Go HTTP client).
TRANSIENT_MARKERS = ("tls handshake timeout", "connection reset by peer", "i/o timeout", "unexpected eof")
#: Waits before each retry of a secondary-limited call (issue #6433), about four minutes in all.
SECONDARY_BACKOFF_SECONDS = (20.0, 60.0, 120.0)
#: Transport failures past :data:`TRANSIENT_MARKERS` (hstack#6720): a refused dial, a bare ``EOF`` closing gh's line,
#: and a 502/503/504 from GitHub's front end, in gh's stderr (``HTTP 502``) or an ``--include`` header (``HTTP/2 502``).
TRANSPORT_PATTERNS = (r"connection refused", r":[ \t]*eof[ \t\r]*$", r"\bhttp(?:/[\d.]+)? 50[234]\b")
#: A GraphQL error or a 4xx is GitHub's answer, never a transport failure: it vetoes every transient match.
_NOT_TRANSPORT_RE = re.compile(r"^\s*(?:gh:\s*)?graphql:|\bhttp(?:/[\d.]+)? 4\d\d\b", re.M)
#: Waits before each retry of a call that timed out or lost its transport (hstack#6720: three retries, 22 s in all).
TRANSIENT_BACKOFF_SECONDS = (2.0, 5.0, 15.0)
#: A default SECONDARY wait is stretched by a random share up to this, so twin waiters do not retry in step against
#: one throttled account. A transient wait is not: its 2/5/15 s schedule is its bound (hstack#6720 review).
JITTER = 0.2
#: ``gh <group> <verb>`` reads, gh's own groups only (an extension's ``list`` is a write): safe to replay.
_READ_GROUPS = frozenset({"issue", "pr", "run", "repo", "label", "release", "workflow"})
_READ_VERBS = frozenset({"view", "list", "status", "checks", "diff"})
#: ``gh api`` short flags taking a value; another cluster letter (``-i``) is a boolean: ``-ifbody=x`` is ``-f body=x``.
_VALUE_SHORTS = "XHfFpqt"
_FIELD_LONGS = ("--field", "--raw-field", "--input")
#: A GraphQL document's ``#`` comments, and the operations that write (a ``-f operationName`` may select either).
_GRAPHQL_COMMENT_RE = re.compile(r"#[^\n\r]*")
_GRAPHQL_WRITE_RE = re.compile(r"\b(?:mutation|subscription)\b")
#: No call waits longer than this in all, a ``Retry-After`` included.
MAX_TOTAL_WAIT_SECONDS = 240.0
#: Exit status of a call that timed out (the ``timeout(1)`` convention).
TIMEOUT_RC = 124
SCHEDULE_ENV = "HSTACK_GH_BACKOFF_SCHEDULE"
LOG_DIR_ENV = "HSTACK_GH_BACKOFF_LOG_DIR"
SECONDARY_SUMMARY = "GitHub secondary rate limit; the account is busy; retry in a few minutes"
_REFUSAL_PREFIXES = ("gh-backoff: GitHub secondary rate limit", "gh-backoff: GitHub primary rate limit")
_RATE_LIMIT_QUERY = "{rateLimit{remaining resetAt}}"
_STATUS_RE = re.compile(r"\AHTTP/\S+[ \t]+(\d{3})\b")
_RETRY_AFTER_RE = re.compile(r"^retry-after:\s*(\d+)", re.I | re.M)
_REMAINING_ZERO_RE = re.compile(r"^x-ratelimit-remaining:\s*0\s*$", re.I | re.M)
_RESET_EPOCH_RE = re.compile(r"^x-ratelimit-reset:\s*(\d+)", re.I | re.M)

Runner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]
Call = Callable[[], "subprocess.CompletedProcess[str]"]
Probe = Callable[[], Optional[Tuple[int, str]]]


def _text(proc: "subprocess.CompletedProcess[str]") -> str:
    """What the classifier reads: stderr, plus the HTTP header block a ``gh api --include`` answer opens its stdout
    with (up to the first blank line). The body is never read: a payload quoting "rate limit" is not a throttle."""
    out = proc.stdout or ""
    headers = re.split(r"\r?\n\r?\n", out, maxsplit=1)[0] if out.startswith("HTTP/") else ""
    return f"{headers}\n{proc.stderr or ''}"


def retry_after_seconds(proc: "subprocess.CompletedProcess[str]") -> Optional[float]:
    """The ``Retry-After`` seconds of a ``gh api --include`` answer, else ``None``."""
    found = _RETRY_AFTER_RE.search(_text(proc))
    return float(found.group(1)) if found else None


def is_secondary_marked(proc: "subprocess.CompletedProcess[str]") -> bool:
    """A failed answer that says ``secondary rate limit`` / HTTP 429 in so many words (check-platform's test)."""
    text = _text(proc).lower()
    return proc.returncode != 0 and any(marker in text for marker in SECONDARY_MARKERS)


def transient_cause(proc: "subprocess.CompletedProcess[str]") -> Optional[str]:
    """The transport failure a failed answer names (a :data:`TRANSIENT_MARKERS` entry, or the text a
    :data:`TRANSPORT_PATTERNS` entry matched), else ``None``; a GraphQL error or a 4xx is never one."""
    text = _text(proc).lower()
    if proc.returncode == 0 or _NOT_TRANSPORT_RE.search(text):
        return None
    matches = (re.search(pattern, text, re.M) for pattern in (*map(re.escape, TRANSIENT_MARKERS), *TRANSPORT_PATTERNS))
    return next((m.group(0).strip(": \t\r\n") for m in matches if m), None)


def graphql_bucket(run: Optional[Runner] = None) -> Optional[Tuple[int, str]]:
    """``(remaining, resetAt)`` of the GraphQL bucket, from the ``rateLimit`` query; unread: ``None``, said on stderr."""
    argv = ["gh", "api", "graphql", "-f", f"query={_RATE_LIMIT_QUERY}"]
    try:
        done = run(argv) if run else subprocess.run(argv, capture_output=True, text=True, check=False, timeout=30)
        if done.returncode == 0:
            node = json.loads(done.stdout)["data"]["rateLimit"]
            return int(node["remaining"]), str(node["resetAt"])
        cause = f"exited {done.returncode}: {' '.join((done.stderr or '').split())[:200] or 'no stderr'}"
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as exc:
        cause = f"unreadable: {exc!r}"
    print(f"gh-backoff: GraphQL rateLimit probe {cause}; the refusal is read as a secondary limit", file=sys.stderr)
    return None


def _paris(moment: datetime) -> str:
    """*moment* in Paris time (the operator's), in UTC where ``zoneinfo`` (Python 3.8) or its tz data is missing."""
    try:
        from zoneinfo import ZoneInfo
        return moment.astimezone(ZoneInfo("Europe/Paris")).strftime("%H:%M:%S Paris")
    except (ImportError, KeyError):  # ZoneInfoNotFoundError is a KeyError: a host without tz data
        return moment.astimezone(timezone.utc).strftime("%H:%M:%S UTC")


def _bucket_reset(stamp: str) -> str:
    try:
        return _paris(datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc))
    except ValueError:
        return stamp


def classify(proc: "subprocess.CompletedProcess[str]", probe: Optional[Probe] = None) -> Tuple[str, str]:
    """``(kind, detail)`` of one answer: ``ok``, ``secondary``, ``primary`` (detail: when it resets), ``transient``
    (detail: why) or ``other``. *probe* reads the GraphQL bucket for an answer in the words both limits share; an
    unreadable bucket reads as secondary, which is bounded, never as an exhausted one."""
    if proc.returncode == 0:
        return "ok", ""
    text = _text(proc)
    reset = _RESET_EPOCH_RE.search(text)
    refills = _paris(datetime.fromtimestamp(int(reset.group(1)), timezone.utc)) if reset else "unknown"
    if _REMAINING_ZERO_RE.search(text):
        return "primary", refills
    code = next(iter(_STATUS_RE.findall(text)), None)
    if is_secondary_marked(proc) or code == "429" or (code in (None, "403") and retry_after_seconds(proc) is not None):
        return "secondary", ""
    if any(marker in text.lower() for marker in AMBIGUOUS_MARKERS):
        bucket = (probe or graphql_bucket)()
        return ("primary", _bucket_reset(bucket[1])) if bucket is not None and bucket[0] <= 0 else ("secondary", "")
    if any(marker in text.lower() for marker in PRIMARY_MARKERS):
        return "primary", refills
    cause = transient_cause(proc)
    return ("transient", cause) if cause else ("other", "")


def schedule(default: Sequence[float]) -> Tuple[float, ...]:
    """The waits to use: ``$HSTACK_GH_BACKOFF_SCHEDULE`` when set (it replaces *default*), else *default*."""
    raw = os.environ.get(SCHEDULE_ENV)
    if raw is None:
        return tuple(default)
    try:
        waits = tuple(float(part) for part in raw.split(",") if part.strip())
    except ValueError as exc:
        raise SystemExit(f"gh-backoff: {SCHEDULE_ENV}={raw!r} is not comma-separated seconds ({exc})")
    if not waits or any(wait < 0 for wait in waits):
        raise SystemExit(f"gh-backoff: {SCHEDULE_ENV}={raw!r} must hold one or more non-negative seconds")
    return waits


def _log_refusal(record: Dict[str, object]) -> None:
    directory = Path(os.environ.get(LOG_DIR_ENV) or Path.home() / ".hstack" / "gh-backoff")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with open(str(directory / "refusals.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError as exc:
        print(f"gh-backoff: could not log the refusal to {directory}: {exc}", file=sys.stderr)


def _invoke(call: Call, what: str, attempt: int) -> "subprocess.CompletedProcess[str]":
    """``call()``, a timeout read as an answer of its own: exit 124 and a stderr line naming the call."""
    try:
        return call()
    except subprocess.TimeoutExpired as exc:
        message = f"gh-backoff: {what} timed out after {exc.timeout}s (attempt {attempt}); i/o timeout"
        return subprocess.CompletedProcess(exc.cmd, TIMEOUT_RC, "", message)


def _next_wait(kind: str, proc: "subprocess.CompletedProcess[str]", attempt: int, waited: float,
               jitter: Callable[[], float]) -> Optional[float]:
    """Seconds to wait before attempt ``attempt + 1``, or ``None`` when the retries or the total wait are spent."""
    waits = schedule(SECONDARY_BACKOFF_SECONDS if kind == "secondary" else TRANSIENT_BACKOFF_SECONDS)
    if attempt > len(waits):
        return None
    explicit = retry_after_seconds(proc) if kind == "secondary" else None
    stretch = 1 + JITTER * jitter() if kind == "secondary" else 1.0
    wait = explicit if explicit is not None else waits[attempt - 1] * stretch
    return wait if waited + wait <= MAX_TOTAL_WAIT_SECONDS else None


def _describe(kind: str, detail: str) -> str:
    return "GitHub secondary rate limit" if kind == "secondary" else f"call failed before GitHub answered ({detail})"


def _giving_up(kind: str, detail: str, what: str, attempt: int, waited: float) -> str:
    head = SECONDARY_SUMMARY if kind == "secondary" else f"{what} failed ({_describe(kind, detail)})"
    return f"gh-backoff: {head} (gave up on {what} after {attempt} attempts and {waited:.0f}s of waiting)"


def _closing(proc: "subprocess.CompletedProcess[str]", line: str) -> "subprocess.CompletedProcess[str]":
    stderr = (proc.stderr or "").rstrip("\n")
    return subprocess.CompletedProcess(proc.args, proc.returncode, proc.stdout, f"{stderr}\n{line}\n".lstrip("\n"))


def gave_up_line(proc: "subprocess.CompletedProcess[str]") -> Optional[str]:
    """The closing line :func:`run_with_backoff` put on an answer it stopped retrying (it names the attempts)."""
    return next((line for line in (proc.stderr or "").splitlines()
                 if line.startswith("gh-backoff: ") and "(gave up on " in line), None)


def refusal_line(proc: "subprocess.CompletedProcess[str]") -> Optional[str]:
    """The closing line :func:`run_with_backoff` put on a rate-limit refusal's stderr, else ``None``."""
    return next((line for line in (proc.stderr or "").splitlines() if line.startswith(_REFUSAL_PREFIXES)), None)


def run_with_backoff(call: Call, what: str, *, sleep: Optional[Callable[[float], None]] = None,
                     probe: Optional[Probe] = None, jitter: Callable[[], float] = random.random,
                     transient: bool = True, timeouts: bool = True) -> "subprocess.CompletedProcess[str]":
    """``call()``, read again after a backoff while GitHub throttles it as ``secondary`` or it ``transient``ly fails.

    Returns the last answer (so every caller keeps its own failure path) with a closing line on its stderr naming the
    cause when retries ran out; a ``primary`` refusal returns at once. Never raises on a timeout: it is an answer.
    ``transient=False`` leaves timeouts and transport failures to a caller that retries them itself: a timeout then
    propagates as :class:`subprocess.TimeoutExpired`, and only the throttle is handled here. ``timeouts=False`` keeps
    the transport retry but lets a whole-call timeout propagate (a caller that must not wait on a hung call twice).
    """
    waited, attempt = 0.0, 1
    while True:
        proc = _invoke(call, what, attempt) if transient and timeouts else call()
        kind, detail = classify(proc, probe)
        if kind in ("ok", "other") or (kind == "transient" and not transient):
            return proc
        _log_refusal({"time": datetime.now(timezone.utc).isoformat(), "kind": kind, "what": what, "attempt": attempt})
        if kind == "primary":
            return _closing(proc, f"gh-backoff: GitHub primary rate limit exhausted (bucket resets {detail}); "
                                  f"{what} is not retried")
        wait = _next_wait(kind, proc, attempt, waited, jitter)
        if wait is None:
            return _closing(proc, _giving_up(kind, detail, what, attempt, waited))
        print(f"gh-backoff: {what}: {_describe(kind, detail)}; attempt {attempt}, read again in {wait:.0f}s",
              file=sys.stderr)
        (sleep or time.sleep)(wait)
        waited, attempt = waited + wait, attempt + 1


def _short_flag(arg: str) -> Optional[Tuple[str, str]]:
    """``(letter, attached value)`` of the value flag a short cluster holds (``-ifbody=x`` -> ``("f", "body=x")``)."""
    if arg.startswith("--") or not arg.startswith("-"):
        return None
    return next(((c, arg[i + 2:]) for i, c in enumerate(arg[1:]) if c in _VALUE_SHORTS), None)


def _flag_values(args: Sequence[str], shorts: str, longs: Tuple[str, ...]) -> List[str]:
    """Every value *args* pass a flag of *shorts* or *longs*, in order, attached (``-fx``, ``--field=x``) or not."""
    values: List[str] = []
    for index, arg in enumerate(args):
        short = _short_flag(arg)
        value = short[1] if short is not None and short[0] in shorts else None
        value = next((arg[len(flag) + 1:] for flag in longs if arg.startswith(f"{flag}=")), value)
        if arg in longs or value == "":
            values.append(args[index + 1] if index + 1 < len(args) else "")
        elif value is not None:
            values.append(value)
    return values


def _graphql_is_query(fields: Sequence[str]) -> bool:
    """Whether the fields send a query document: past ``#`` comments it opens with ``query`` or ``{`` and holds no
    mutation or subscription at all (an ``@file`` document, or none, is not)."""
    document = _GRAPHQL_COMMENT_RE.sub("", next((f[6:] for f in fields if f.startswith("query=")), ""))
    opens = document.lstrip().startswith("{") or re.match(r"query\b", document.lstrip()) is not None
    return opens and _GRAPHQL_WRITE_RE.search(document) is None


def is_read_call(argv: Sequence[str]) -> bool:
    """Whether a ``gh`` argv only reads, so a transport failure may replay it (hstack#6720 review): a ``view``-style
    subcommand of gh's own groups, ``gh search``, a GraphQL query, a ``gh api`` GET (no field: a field POSTs). Any
    other shape is a write GitHub may have committed before its answer was lost: never replayed."""
    args = list(argv[1:])
    if args[:1] == ["search"]:
        return True
    if args[:1] != ["api"]:
        return len(args) >= 2 and args[0] in _READ_GROUPS and args[1] in _READ_VERBS
    fields = _flag_values(args, "fF", _FIELD_LONGS)
    if args[1:2] == ["graphql"]:
        return _graphql_is_query(fields)
    methods = _flag_values(args, "X", ("--method",))  # gh honours the LAST one
    return methods[-1].upper() == "GET" if methods else not fields


def run_gh(argv: Sequence[str], *, timeout: Optional[float], cwd: Optional[str] = None,
           what: Optional[str] = None) -> "subprocess.CompletedProcess[str]":
    """One ``gh`` call in text mode under :func:`run_with_backoff`: the shared runner of the defer and merge path
    (hstack#6720). A transport failure is retried only for a read (:func:`is_read_call`); a write is retried only on a
    throttle, which GitHub answers before doing anything. A whole-call timeout is NOT retried: it propagates as
    :class:`subprocess.TimeoutExpired`, the caller's own refusal (hstack#6659: a deferral holds the theme lock while
    it reads). Returns the last answer."""
    command = list(argv)

    def call() -> "subprocess.CompletedProcess[str]":
        return subprocess.run(command, capture_output=True, text=True, check=False, cwd=cwd, timeout=timeout)

    label = what or " ".join(["gh", *command[1:4]])
    return run_with_backoff(call, label, transient=is_read_call(command), timeouts=False)


def failure_text(proc: "subprocess.CompletedProcess[str]", limit: int = 500) -> str:
    """A refused answer's stderr, at most *limit* characters in all, led by :func:`gave_up_line` when retries ran
    out, so a truncation never cuts the attempt count off."""
    gave_up = gave_up_line(proc)
    stderr = (proc.stderr or "").strip()
    if gave_up is None:
        return stderr[:limit]
    return f"{gave_up} | {stderr.replace(gave_up, '').strip()}"[:limit]


def _decode(raw: Optional[bytes]) -> str:
    """*raw* as text that encodes back to the very same bytes (``surrogateescape``): no locale, no newline rewrite."""
    return (raw or b"").decode("utf-8", "surrogateescape")


def bytes_call(command: List[str], timeout: Optional[float]) -> Call:
    """One attempt of *command*, decoded by :func:`_decode` (``text=True`` turns CRLF and a bare CR into line ends)."""
    def call() -> "subprocess.CompletedProcess[str]":
        done = subprocess.run(command, capture_output=True, check=False, stdin=subprocess.DEVNULL, timeout=timeout)
        return subprocess.CompletedProcess(done.args, done.returncode, _decode(done.stdout), _decode(done.stderr))
    return call


def _write_raw(stream: TextIO, text: str) -> None:
    stream.buffer.write(text.encode("utf-8", "surrogateescape"))
    stream.buffer.flush()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run one gh call with bounded retry on a throttle or a timeout.")
    parser.add_argument("--what", default=None, help="name of the call in messages (default: its first words)")
    parser.add_argument("--timeout", type=float, default=None, help="seconds one attempt may run")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command: List[str] = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command: pass it after --")
    try:
        done = run_with_backoff(bytes_call(command, args.timeout), args.what or " ".join(command[:3]))
    except FileNotFoundError as exc:
        print(f"gh-backoff: {command[0]} not found on PATH: {exc}", file=sys.stderr)
        return 127
    sys.stdout.flush()
    sys.stderr.flush()  # the retry lines printed so far go before gh's own stderr
    # stderr first: a caller merging both streams (2>&1) still reads gh's answer last.
    _write_raw(sys.stderr, done.stderr or "")
    _write_raw(sys.stdout, done.stdout or "")
    return done.returncode if done.returncode >= 0 else 128 - done.returncode


if __name__ == "__main__":
    raise SystemExit(main())
