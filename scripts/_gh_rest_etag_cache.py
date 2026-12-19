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
decides what to do with it (``own_pr_review_state`` falls back, loudly, to its GraphQL read).

Kept Python 3.8 compatible like the rest of the review-state reader (the review runner may run 3.8).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Dict, List  # noqa: UP035 -- the runtime aliases below must load on Python 3.8

from gh_backoff import refusal_line, run_with_backoff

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

Runner = Callable[[List[str]], "subprocess.CompletedProcess[str]"]  # noqa: UP006 -- runtime alias, Python 3.8
Record = Dict[str, object]  # noqa: UP006 -- runtime alias, Python 3.8


class RestUnavailable(Exception):
    """REST could not answer this read; the message names the endpoint and why."""


class RestRateLimited(RestUnavailable):
    """GitHub's rate limit refused this read even after :mod:`gh_backoff`'s bounded retries (secondary) or at once
    (primary). A caller must NOT fall back to another GitHub transport: the account is the thing that is limited."""


def run_gh(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """``gh`` with captured text output; a missing binary or a timeout is :class:`RestUnavailable`."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=GH_TIMEOUT_SECONDS)
    except FileNotFoundError as exc:
        raise RestUnavailable("gh CLI not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RestUnavailable(f"gh api timed out after {GH_TIMEOUT_SECONDS}s") from exc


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


def read_record(key: str) -> Record | None:
    """The stored record of *key*, or ``None``. A corrupt or foreign file is named on stderr and ignored."""
    path = entry_path(key)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        _warn(f"ignoring unreadable cache entry {path} for {key!r}: {exc}")
        return None
    try:
        record = json.loads(text)
    except ValueError as exc:
        _warn(f"ignoring corrupt cache entry {path} for {key!r} (not JSON: {exc}); refetching")
        return None
    if not isinstance(record, dict) or record.get("version") != ENTRY_VERSION or record.get("key") != key:
        _warn(f"ignoring corrupt cache entry {path} for {key!r} (wrong version or key); refetching")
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


def get_page(endpoint: str, run: Runner = run_gh) -> tuple[str, str]:
    """``(body, Link header)`` of one GET of *endpoint*, conditional on the cached ETag.

    On a 304 the body is the cached one, but the Link header is the answer's own when it carries one: an unchanged
    page says nothing about how many pages follow it (hstack#6499)."""
    key = _cache_key(endpoint)
    cached = read_record(key)
    etag = cached.get("etag") if cached is not None else None
    argv = ["gh", "api", "--include"]
    if isinstance(etag, str) and etag:
        argv += ["-H", f"If-None-Match: {etag}"]
    done = run_with_backoff(lambda: run([*argv, endpoint]), f"gh api {endpoint}")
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
        write_record(key, {"etag": headers["etag"], "link": link, "body": body})
    return body, link


def get_json(endpoint: str, run: Runner = run_gh) -> Record:
    """One GET of *endpoint* whose body must be a JSON object."""
    body, _link = get_page(endpoint, run)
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
