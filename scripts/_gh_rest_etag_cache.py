"""Conditional ``gh api`` REST reads behind an on-disk ETag cache (hstack#6502).

The account's GraphQL bucket (5,000 points/h, shared by every token of the user) ran dry four times on
2026-12-15, blocking every push, merge and gate; the merge janitors' ``own_pr_review_state`` sweep was the top
spender. Its reads move to REST here: each GET carries ``If-None-Match`` with the ETag of the body cached from the
previous read, and GitHub answers an unchanged resource with ``304 Not Modified``, which costs no quota at all.

Why a cached body is never wrong: it is served ONLY on a 304, i.e. when GitHub itself says the ETag stored WITH that
body is still the resource's current one. The cache key only decides which ETag is offered; a collision or a stale
entry costs a full 200 read, never a wrong answer. A corrupt entry is named on stderr and ignored (the read goes out
unconditional); a write is atomic (temp file in the same directory, then ``os.replace``), so concurrent janitor ticks
never read half a file. The directory is ``$HSTACK_GH_ETAG_CACHE_DIR``, else ``~/.hstack/gh-etag-cache``.

Every way REST cannot answer (``gh`` missing or timing out, an HTTP status other than 200/304, an answer that is not
``gh api --include`` output, a body that is not the JSON shape asked for) raises :class:`RestUnavailable`; the caller
decides what to do with it (``own_pr_review_state`` falls back, loudly, to its GraphQL read). A PRIMARY rate-limit
refusal whose own ``x-ratelimit-reset`` is at most 15 min ahead is waited out and read once more before it becomes
:class:`RestRateLimited` (:func:`primary_reset_wait`, hstack#6943).

Kept Python 3.8 compatible like the rest of the review-state reader (the review runner may run 3.8).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, List  # noqa: UP035 -- the runtime aliases below must load on Python 3.8

from gh_backoff import TIMEOUT_RC, refusal_line, run_with_backoff

#: Overrides the cache directory (tests, or a host that keeps state elsewhere).
CACHE_DIR_ENV = "HSTACK_GH_ETAG_CACHE_DIR"

#: Entry format version; an entry of another version is treated as corrupt (named, ignored, refetched).
ENTRY_VERSION = 1

#: Seconds one ``gh api`` call may take, as the ``gh pr view`` / ``gh issue view`` reads it replaces.
GH_TIMEOUT_SECONDS = 60

#: Pagination ceiling: 100 pages of 100 rows. Past it the read refuses instead of returning a truncated list.
MAX_PAGES = 100

#: Rows per page asked of every list endpoint; a page this full may have a successor even without a ``next`` link.
PER_PAGE = 100

#: A primary rate-limit refusal whose own ``x-ratelimit-reset`` is at most this many seconds ahead is waited out and
#: read once more (hstack#6943); ``$RESET_WAIT_ENV`` overrides it and 0 turns the wait off. A reset more than
#: :data:`RESET_STALE_SECONDS` in the past is no clock to wait on: that refusal stands.
RESET_WAIT_MAX_SECONDS = 900.0
RESET_WAIT_ENV = "HSTACK_GH_RESET_WAIT_MAX_SECONDS"
RESET_MARGIN_SECONDS = 5.0
RESET_STALE_SECONDS = 60.0

#: How the gh wrapper words a read it refused to keep its reserve (``.safety-hooks/bin/gh_quota_argv.py``).
FLOOR_REFUSAL = "hstack/gh: QUOTA FLOOR - "
#: Longest a refusal is repeated without a call: the bucket may refill sooner than the refusal said.
FLOOR_SECONDS = 60
#: ``0`` turns that memory off.
FLOOR_ENV = "HSTACK_GH_FLOOR_MEMORY"
#: In a refusal of the wrapper itself: the seconds to the reset.
_FLOOR_RESET_RE = re.compile(r"\(in (\d+) s\)")
#: What the wrapper picks the login and the floor from, beside the program and the endpoint (``gh_app_token.py``).
_LOGIN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_CONFIG_DIR", "HOME", "HSTACK_GH_CALLER", "XPC_SERVICE_NAME",
              "HSTACK_GH_CLASS")
_RESET_RE = re.compile(r"^x-ratelimit-reset:\s*(\d+)", re.I | re.M)

Runner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]  # noqa: UP006 -- runtime alias, Python 3.8
Record = Dict[str, object]  # noqa: UP006 -- runtime alias, Python 3.8


class RestUnavailable(Exception):
    """REST could not answer this read; the message names the endpoint and why."""


class RestRateLimited(RestUnavailable):
    """GitHub's rate limit refused this read even after :mod:`gh_backoff`'s bounded retries (secondary) or at once
    (primary). A caller must NOT fall back to another GitHub transport: the account is the thing that is limited."""


def run_gh(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """``gh`` with captured text output; a missing binary is :class:`RestUnavailable`. A timeout is an ANSWER (exit
    :data:`gh_backoff.TIMEOUT_RC`), so :func:`gh_backoff.run_with_backoff` reads the call again: raised as
    ``RestUnavailable`` here, it skipped every retry (hstack#6676 review)."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise RestUnavailable("gh CLI not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(argv, TIMEOUT_RC, "", f"gh api timed out after {exc.timeout}s; i/o timeout")


def cache_dir() -> Path:
    """The cache directory: ``$HSTACK_GH_ETAG_CACHE_DIR``, else ``~/.hstack/gh-etag-cache``."""
    override = os.environ.get(CACHE_DIR_ENV)
    if override:
        return Path(override)
    return Path.home() / ".hstack" / "gh-etag-cache"


def entry_path(key: str) -> Path:
    """The file of *key*: a digest, so any endpoint text is a safe file name."""
    return cache_dir() / (hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json")


def _warn(message: str) -> None:
    print(f"gh-etag-cache: {message}", file=sys.stderr)


def _silent(_message: str) -> None:
    return None


def read_record(key: str, *, quiet: bool = False) -> Record | None:
    """The stored record of *key*, or ``None``. A corrupt or foreign file is named on stderr and ignored; *quiet*
    skips that line, for a caller whose next :func:`get_page` of the same key names it (one line per read)."""
    path = entry_path(key)
    warn = _silent if quiet else _warn
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        warn(f"ignoring unreadable cache entry {path} for {key!r}: {exc}")
        return None
    try:
        record = json.loads(text)
    except ValueError as exc:
        warn(f"ignoring corrupt cache entry {path} for {key!r} (not JSON: {exc}); refetching")
        return None
    if not isinstance(record, dict) or record.get("version") != ENTRY_VERSION or record.get("key") != key:
        warn(f"ignoring corrupt cache entry {path} for {key!r} (wrong version or key); refetching")
        return None
    return record


def write_record(key: str, record: Record) -> None:
    """Store *record* under *key* atomically; a failed write is named on stderr and costs only the next hit."""
    path = entry_path(key)
    payload = json.dumps({**record, "version": ENTRY_VERSION, "key": key})
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp, path)
        except BaseException:
            os.unlink(tmp)
            raise
    except OSError as exc:
        _warn(f"could not write cache entry {path} for {key!r}: {exc}")


def parse_include(stdout: str, endpoint: str) -> tuple[int, dict[str, str], str]:
    """``(status, headers with lower-case names, body)`` of ``gh api --include`` output."""
    head, sep, body = stdout.replace("\r\n", "\n").partition("\n\n")
    lines = head.split("\n")
    status_line = lines[0].split(" ") if lines else []
    if not sep or len(status_line) < 2 or not status_line[0].startswith("HTTP/") or not status_line[1].isdigit():
        raise RestUnavailable(f"gh api {endpoint}: answer is not 'gh api --include' output: {stdout[:120]!r}")
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return int(status_line[1]), headers, body


def _cache_key(endpoint: str) -> str:
    # ``{owner}/{repo}`` placeholders are filled by gh from the current checkout, so the key carries it.
    return f"rest|{os.getcwd()}|{endpoint}" if "{" in endpoint else f"rest|{endpoint}"


def parse_answer(done: subprocess.CompletedProcess[str], endpoint: str) -> tuple[int, dict[str, str], str]:
    """:func:`parse_include` of one ``gh api`` run, keeping its exit status and stderr in every failure.

    ``gh api`` exits non-zero on a 304 too, so a non-zero exit alone is no failure; but an answer that does not
    parse after a non-zero exit (a DNS or auth failure prints nothing on stdout) names the exit and stderr, never
    just "not --include output", and a non-zero exit that still claims HTTP 200 is refused (hstack#6499)."""
    stderr = (done.stderr or "").strip()[:200]
    try:
        answer = parse_include(done.stdout or "", endpoint)
    except RestUnavailable as exc:
        if done.returncode:
            raise RestUnavailable(f"gh api {endpoint} exited {done.returncode}: {stderr} ({exc})") from exc
        raise
    if done.returncode and answer[0] == 200:
        raise RestUnavailable(f"gh api {endpoint} exited {done.returncode} despite HTTP 200: {stderr}")
    return answer


def cache_key(endpoint: str) -> str:
    """The record key of *endpoint*'s cached body, for a caller that reads the record beside :func:`get_page`."""
    return _cache_key(endpoint)


def _floor_key(endpoint: str) -> str:
    """The record of the last floor refusal that also holds for *endpoint*: same class, same login.

    The user and the App have separate allowances, and the wrapper picks between them for every call: from the calling
    program, the environment, the repository and the permission its kind of endpoint needs. Any difference in those is
    another record. A digest, because a token is one of them."""
    path = endpoint.split("?", 1)[0].strip("/").split("/")
    kind = [*path[:4], *{"actions": path[4:5], "commits": path[5:6]}.get("".join(path[3:4]), [])]
    env = [(name, value) for name, value in sorted(os.environ.items())
           if name in _LOGIN_ENV or name.startswith("HSTACK_GH_APP")]
    where = os.getcwd() if "{" in endpoint else ""
    login = json.dumps([os.path.basename(sys.argv[0]), where, kind, env])
    return f"floor|{hashlib.sha256(login.encode('utf-8')).hexdigest()}"


def _note_floor(key: str, said: str) -> None:
    """Remember a refusal the wrapper itself just gave: at most :data:`FLOOR_SECONDS`, and never past its reset."""
    if FLOOR_REFUSAL in said and os.environ.get(FLOOR_ENV) != "0":
        reset = _FLOOR_RESET_RE.search(said)
        write_record(key, {"until": time.time() + min(FLOOR_SECONDS, int(reset.group(1)) if reset else FLOOR_SECONDS)})


def _refuse_as_before(key: str, endpoint: str) -> None:
    """Raise what this read would raise again, without the call. It writes nothing, so no repeat makes it last."""
    until = (read_record(key) or {}).get("until") if os.environ.get(FLOOR_ENV) != "0" else None
    if isinstance(until, float) and 0 < until - time.time() <= FLOOR_SECONDS:
        raise RestUnavailable(f"gh api {endpoint}: not asked: {FLOOR_REFUSAL}the same login was refused less than "
                              f"{FLOOR_SECONDS} s ago")


def _conditional_argv(cached: Record | None, since: str | None) -> list[str]:
    """``gh api --include`` plus the one validator offered: *since* as ``If-Modified-Since`` when a body is cached,
    else the cached ETag as ``If-None-Match``, else none."""
    argv = ["gh", "api", "--include"]
    etag = cached.get("etag") if cached is not None else None
    if since and cached is not None:
        argv += ["-H", f"If-Modified-Since: {since}"]
    elif isinstance(etag, str) and etag:
        argv += ["-H", f"If-None-Match: {etag}"]
    return argv


def primary_reset_wait(done: subprocess.CompletedProcess[str]) -> float | None:
    """Seconds to wait before reading a PRIMARY rate-limit refusal once more: until the answer's OWN
    ``x-ratelimit-reset`` plus :data:`RESET_MARGIN_SECONDS`, when that reset is at most ``$RESET_WAIT_ENV`` (default
    :data:`RESET_WAIT_MAX_SECONDS`) ahead and not stale; else ``None``, the refusal as before.

    ``gh api rate_limit`` is never read to decide there is room: on 2026-12-21 it showed core 4,479 left while every
    REST read got a 403 from another bucket with another reset (hstack#6943)."""
    line = refusal_line(done) or ""
    reset = _RESET_RE.search((done.stdout or "").replace("\r\n", "\n").partition("\n\n")[0])
    raw = os.environ.get(RESET_WAIT_ENV) or str(RESET_WAIT_MAX_SECONDS)
    try:
        limit = float(raw)
    except ValueError as exc:
        raise SystemExit(f"gh-etag-cache: {RESET_WAIT_ENV}={raw!r} is not a number of seconds") from exc
    until = int(reset.group(1)) - time.time() if reset is not None else None
    if "primary rate limit" not in line or until is None or limit <= 0 or not -RESET_STALE_SECONDS <= until <= limit:
        return None
    return max(until + RESET_MARGIN_SECONDS, 0.0)


def _read_through_reset(read: Callable[[bool], subprocess.CompletedProcess[str]],
                        endpoint: str) -> subprocess.CompletedProcess[str]:
    """``read(False)``, and ``read(True)`` once after waiting out a near primary reset (:func:`primary_reset_wait`,
    hstack#6943): the pre-push classifier exited 2 on three such refusals on 2026-12-21, each minutes before its
    bucket reset. ``True`` tells the read it is a retry: whatever a caller vouched for before the wait (a date
    validator, hstack#6897) may no longer hold after it."""
    done = read(False)
    wait = primary_reset_wait(done)
    if wait is None:
        return done
    _warn(f"gh api {endpoint}: GitHub primary rate limit exhausted; waiting {wait:.0f}s for the bucket's own reset "
          f"(x-ratelimit-reset), then reading it once more")
    time.sleep(wait)
    return read(True)


def get_page(endpoint: str, run: Runner = run_gh, *, since: str | None = None,
             extra: Record | None = None) -> tuple[str, str]:
    """``(body, Link header)`` of one GET of *endpoint*, conditional on the cached ETag.

    On a 304 the body is the cached one, but the Link header is the answer's own when it carries one: an unchanged
    page says nothing about how many pages follow it (hstack#6499).

    *since* (an HTTP date, the cached answer's ``Last-Modified``) is offered as ``If-Modified-Since`` INSTEAD of the
    ETag: only for a resource whose ETag also moves on fields the caller does not read, and whose every field it does
    read moves ``Last-Modified`` (the caller vouches for it; hstack#6943). A fresh body is stored with its
    ``Last-Modified``, ``Date`` and local fetch time, plus *extra*."""
    refused = _floor_key(endpoint)
    _refuse_as_before(refused, endpoint)
    key = _cache_key(endpoint)
    cached = read_record(key)

    def read(retrying: bool) -> subprocess.CompletedProcess[str]:
        # The date validator is offered on the FIRST attempt only: after a rate-limit wait, a backoff or a timeout the
        # base the caller checked may have moved (hstack#6897), so every later attempt is the plain ETag read.
        dates = [] if retrying else [since]

        def attempt() -> subprocess.CompletedProcess[str]:
            return run([*_conditional_argv(cached, dates.pop() if dates else None), endpoint])

        return run_with_backoff(attempt, f"gh api {endpoint}")

    done = _read_through_reset(read, endpoint)
    _note_floor(refused, done.stderr or "")
    limited = refusal_line(done)
    if limited is not None:
        raise RestRateLimited(f"gh api {endpoint}: {limited}")
    status, headers, body = parse_answer(done, endpoint)
    if status == 304 and cached is not None:
        return str(cached.get("body") or ""), headers.get("link") or str(cached.get("link") or "")
    if status != 200:
        # The HTTP body and gh's own stderr are kept apart, beside the exit code: a 403 body says "rate limit" or
        # "bad credentials" while stderr may name the token or host (hstack#6509 review).
        exited = f" (gh exited {done.returncode})" if done.returncode else ""
        raise RestUnavailable(f"gh api {endpoint}: HTTP {status}{exited}: {body.strip()[:200]}; "
                              f"stderr: {(done.stderr or '').strip()[:200]}")
    link = headers.get("link", "")
    if headers.get("etag"):
        write_record(key, {**(extra or {}), "etag": headers["etag"], "link": link, "body": body,
                           "last_modified": headers.get("last-modified", ""), "date": headers.get("date", ""),
                           "fetched_at": time.time()})
    return body, link


def get_json(endpoint: str, run: Runner = run_gh, *, since: str | None = None,
             extra: Record | None = None) -> Record:
    """One GET of *endpoint* whose body must be a JSON object (*since*, *extra*: as :func:`get_page`)."""
    body, _link = get_page(endpoint, run, since=since, extra=extra)
    decoded = _decode(body, endpoint, dict)
    return decoded if isinstance(decoded, dict) else {}


def get_all(endpoint: str, item_key: str | None = None, run: Runner = run_gh) -> list[object]:
    """Every row of a paginated list *endpoint*, 100 per page, each page conditional.

    *item_key* names the list inside an object page (``check_runs``, ``statuses``); without it a page is the list.
    A FULL page without a ``next`` link is followed by one probe of the next page: a page served from the cache on a
    304 keeps the Link it was stored with, so a list that grew from 100 to 101 rows would otherwise stop at page one
    (hstack#6499). The probe is itself conditional, so while the list stays at 100 it costs no quota. A list of
    exactly ``MAX_PAGES`` full pages is read whole: page ``MAX_PAGES + 1`` is only ever that probe, and a row on it
    refuses the read instead of truncating it.
    """
    rows: list[object] = []
    sep = "&" if "?" in endpoint else "?"
    for page in range(1, MAX_PAGES + 2):
        page_endpoint = f"{endpoint}{sep}per_page={PER_PAGE}&page={page}"
        body, link = get_page(page_endpoint, run)
        decoded = _decode(body, page_endpoint, dict if item_key else list)
        items = decoded.get(item_key) if item_key is not None and isinstance(decoded, dict) else decoded
        if not isinstance(items, list):
            raise RestUnavailable(f"gh api {page_endpoint}: {item_key!r} is not a list")
        if page > MAX_PAGES and items:
            break
        rows.extend(items)
        if 'rel="next"' not in link and len(items) < PER_PAGE:
            return rows
    raise RestUnavailable(f"gh api {endpoint}: more than {MAX_PAGES} pages; refusing a truncated list")


def _decode(body: str, endpoint: str, shape: type) -> object:
    try:
        decoded = json.loads(body)
    except ValueError as exc:
        raise RestUnavailable(f"gh api {endpoint}: body is not JSON: {exc}") from exc
    if not isinstance(decoded, shape):
        raise RestUnavailable(f"gh api {endpoint}: answered {type(decoded).__name__}, not {shape.__name__}")
    result: object = decoded
    return result
