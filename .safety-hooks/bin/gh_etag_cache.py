#!/usr/bin/env python3
"""Conditional plain GETs for gh_quota_floor.py (hstack#4211).

Only piped, unformatted GETs with optional method, hostname, Accept headers and one
--jq/-q projection qualify (hstack#5395), plus -f/-F query fields on a GET and
--allow-escape-sequences, each part of the key (2026-12-08). All other flags/headers
bypass, including --paginate (one conditional header would reach every page),
--template, --silent, --include, user conditionals and auth; ``events.bypass`` names
why, for the call ledger. The jq expression is part of the
key, so two projections of one URL never share an entry; the entry holds the
FILTERED body gh printed. gh answers a 304 under --jq by failing to parse the empty
body (JQ_304_TRAILER); a matched 304 strips that line like gh's plain trailer.
The actual gh credential is hashed AND pinned for the child, so a concurrent
config switch cannot put another identity's response under this key. Request
URLs, queries, jq expressions, headers and credentials are never persisted in cache entries. gh_etag_store.py
holds only the validated ETag, response bytes and their checksum in a private
bounded directory. HSTACK_GH_ETAG_CACHE=0 disables the cache.
The poll floor (hstack#4872): an entry GitHub confirmed (a 200 or a 304) under HSTACK_GH_POLL_FLOOR_SECONDS ago
(default POLL_FLOOR_SECONDS, rendered from `.hstack.yaml` `gh_quota.poll_floor_seconds`; 0 turns it off) is served
without a request, so twin pollers of one GET cost one call per window. Only GETs reach the cache, so a write never
does; class `critical` (merge gate, CI capacity) always asks GitHub. The key carries the credential's digest, so two
accounts never share an entry. The response's X-RateLimit-Remaining is kept for the call ledger, and with its
reset for the quota floor (gh_quota_seen.py), which trusts it over a rate_limit reading that under-reports.
Child stdout uses a private, automatically removed temporary file; gh_etag_response.py
reads only a bounded prefix for caching and copies the remaining body in chunks.
Cache failures preserve gh stdout and exit code, adding one hstack/gh-cache:
stderr warning per failed operation after gh's own stderr.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path

from gh_etag_response import copy_remaining, read_response
from gh_etag_store import MAX_ENTRY_BYTES, CacheEvents, failure_cause, load, save
from gh_quota_argv import BYPASS_FLAGS, _normal_host, call_shape, destination_hosts
from gh_quota_credential import (
    auth_token,
    bucket_host,  # noqa: E402
)
from gh_quota_ledger import TOKEN_SHAPES
from gh_quota_pages import PagedRead, wants_count
from gh_quota_seen import reading_digest, record, seen_path, token_identity
from gh_quota_status import StatusRead, wants_status

TYPE_CHECKING = False  # what only a cacheable GET needs is imported there: this file loads with every gh call
if TYPE_CHECKING:
    from typing import BinaryIO

    from gh_porcelain_cache import PorcelainRequest

#: A GET's query fields: gh adds them to the URL (a field without ``-X GET`` makes gh send a POST, never cached).
_FIELD_FLAGS = {"-f": "-f", "--raw-field": "-f", "-F": "-F", "--field": "-F"}
_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "--hostname", "-q", "--jq", *_FIELD_FLAGS}
_JQ_FLAGS = ("-q", "--jq")
#: Switches that change only what gh prints, never the request; each joins the key, so an entry holds what gh
#: printed under exactly that switch. gh 2.104 answers a 304 under --allow-escape-sequences with the plain trailer
#: and exit 1, as without it (measured 2026-12-08). Not --silent or --include: a replay could not reproduce them.
_KEYED_SWITCHES = frozenset({"--allow-escape-sequences"})
#: gh 2.104 fills these from the checkout or GH_REPO in an endpoint and in a typed -F value (api.go
#: fillPlaceholders, Go's ASCII word boundary), so argv alone cannot key them: such a call bypasses.
_PLACEHOLDER = re.compile(r":(?:owner|repo|branch)\b|\{", re.ASCII)
#: gh's stderr for a plain 304, and for a 304 under --jq: gh runs the projection over the empty body and exits 1 with
#: Go's JSON error before it reaches its HTTP status line (measured with gh 2.87.3, 2026-11-29; hstack#5395).
PLAIN_304_TRAILER = b"gh: HTTP 304\n"
JQ_304_TRAILER = b"unexpected end of JSON input\n"
#: How long a GitHub-confirmed entry answers an identical GET without a request (hstack#4872).
POLL_FLOOR_SECONDS = 60.0


def poll_floor_seconds(env: Mapping[str, str]) -> float:
    """``HSTACK_GH_POLL_FLOOR_SECONDS``, else ``POLL_FLOOR_SECONDS``; an unusable value is named and ignored."""
    raw = env.get("HSTACK_GH_POLL_FLOOR_SECONDS", "").strip()
    if not raw:
        return POLL_FLOOR_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = -1.0
    if value != value or value < 0 or value == float("inf"):
        print(f"hstack/gh-cache: HSTACK_GH_POLL_FLOOR_SECONDS={raw!r} is not a number of seconds >= 0; "
              f"using {POLL_FLOOR_SECONDS:g}", file=sys.stderr)
        return POLL_FLOOR_SECONDS
    return value


def ratelimit_remaining(headers: Mapping[bytes, bytes]) -> int | None:
    """The response's ``X-RateLimit-Remaining`` as a count, else ``None``."""
    raw = headers.get(b"x-ratelimit-remaining", b"").strip()
    return int(raw) if raw.isdigit() else None


class StreamingOutput:
    """Stream stderr during quota probes; stdout goes straight to CachedRequest's temporary file."""

    def __init__(self, child: subprocess.Popen[bytes], cache: CachedRequest | None,
                 events: CacheEvents | None) -> None:
        self.child, self.events = child, cache.events if cache else events
        self.marker = cache.trailer if cache and cache.cached is not None else b""
        self.stdout, self.pending = cache.stdout if cache else None, b""
        self.errors: list[OSError] = []
        self.threads = []
        if child.stderr is not None:
            thread = threading.Thread(target=self._pump, args=(child.stderr,), daemon=True)
            thread.start()
            self.threads.append(thread)

    def _pump(self, pipe: BinaryIO) -> None:
        try:
            while chunk := os.read(pipe.fileno(), 65536):
                self._stderr(chunk)
        except OSError as exc:
            self.errors.append(exc)
        finally:
            pipe.close()

    def _stderr(self, chunk: bytes) -> None:
        data = self.pending + chunk
        keep = next((size for size in range(len(self.marker), 0, -1)
                     if data.endswith(self.marker[:size])), 0)
        self.pending = data[len(data) - keep:] if keep else b""
        if self.events is not None:
            self.events.stream_stderr(data[:len(data) - keep])

    def communicate(self, timeout: float | None = None) -> tuple[BinaryIO | None, bytes]:
        """Wait without withholding progress, preserving buffered bytes across quota-check timeouts."""
        self.child.wait(timeout=timeout)
        for thread in self.threads:
            thread.join()
        if self.errors:
            raise self.errors[0]
        return self.stdout, self.pending


def _option(arg: str) -> tuple[str, str | None]:
    if arg.startswith("--"):
        flag, sep, value = arg.partition("=")
        return flag, value if sep else None
    if arg[:2] in ("-X", "-H", "-q", "-f", "-F"):
        return arg[:2], arg[2:].removeprefix("=") if len(arg) > 2 else None
    return arg, None


class Eligible:
    """What a cacheable ``gh api`` GET adds to its key beyond the URL: Accept headers, one jq projection, query
    fields in argv order and keyed output switches. ``refusal`` names the first thing that keeps it out (a
    ``BYPASS_CAUSES`` word), empty while it qualifies."""

    def __init__(self) -> None:
        self.accepts: list[str] = []
        self.jq: list[str] = []
        self.fields: list[list[str]] = []
        self.switches: list[str] = []
        self.refusal = ""

    def extras(self) -> list[object]:
        """The key's tail. Fields and switches come in one dict, only when present, so every key an earlier
        release wrote for a plain or projected read is unchanged, and a dict never equals a jq string."""
        tail = {name: value for name, value in (("fields", self.fields), ("switches", self.switches)) if value}
        return [*self.jq[:1], *([tail] if tail else [])]

    def admit(self, flag: str, value: str) -> str:
        """The refusal one valued flag causes, else ``""`` after recording what it adds to the key."""
        if flag in _JQ_FLAGS:
            # gh keeps only the last of repeated --jq; one expression keeps the key exactly what gh ran. A newline in a
            # projection is not a header, so it cannot inject one; it only reaches the hashed key.
            self.jq.append(value)
            return "" if value and len(self.jq) == 1 else "jq"
        if not value or "\r" in value or "\n" in value:
            return "flag-value"
        if flag in _FIELD_FLAGS:
            return self._field(_FIELD_FLAGS[flag], value)
        if flag in ("-X", "--method"):
            return "" if value == "GET" else "method"
        if flag in ("-H", "--header"):
            name, sep, content = value.partition(":")
            if name.lower() != "accept" or not sep:
                return "header:if-none-match" if name.strip().lower() == "if-none-match" else "header"
            self.accepts.append(content.strip())
        return ""

    def _field(self, kind: str, value: str) -> str:
        """A GET's ``-f``/``-F`` is a query parameter gh adds to the URL, so the raw argument joins the key, in argv
        order (never re-sorted: the key never has to model how gh orders a query). gh reads a file or stdin for a
        typed ``@`` value and fills ``{owner}`` or ``:owner`` (repo, branch) from the checkout; neither is in argv, so
        those stay out, and an ``@`` raw value too."""
        name, sep, data = value.partition("=")
        if not name or not sep or data.startswith("@") or (kind == "-F" and _PLACEHOLDER.search(data)):
            return "field"
        self.fields.append([kind, value])
        return ""


def _accepts(argv: Sequence[str]) -> Eligible:
    """What a ``gh api`` argv adds to its cache key, its ``refusal`` naming why it cannot be cached."""
    eligible, endpoints, index = Eligible(), 0, 1
    while index < len(argv) and not eligible.refusal:
        arg = argv[index]
        flag, value = _option(arg)
        if flag in _VALUE_FLAGS:
            if value is None:
                index += 1
                value = argv[index] if index < len(argv) else ""
            eligible.refusal = eligible.admit(flag, value)
        elif arg in _KEYED_SWITCHES:
            eligible.switches.append(arg)
        elif arg.startswith("-"):
            eligible.refusal = f"flag:{BYPASS_FLAGS.get(flag, 'other')}"
        else:
            endpoints += 1
        index += 1
    if not eligible.refusal and endpoints != 1:
        eligible.refusal = "endpoint-count"
    return eligible


def _url(endpoint: str, host: str) -> str:
    if "://" in endpoint:
        return endpoint
    prefix = "https://api.github.com/" if host == "github.com" else (
        f"https://api.{host}/" if host.endswith(".ghe.com") else f"https://{host}/api/v3/")
    return prefix + endpoint.lstrip("/")


def _credential(real_gh: str, env: Mapping[str, str], host: str, events: CacheEvents) -> str:
    try:
        done = auth_token(real_gh, env, host, timeout=10)
        token = done.stdout.strip() if done.returncode == 0 else ""
        if token:
            return token
        cause = "exit-nonzero" if done.returncode else "empty-credential"
        events.fail("credential-unresolved", "resolve-credential", "", cause, host=host)
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        cause = failure_cause(exc) if isinstance(exc, OSError) else "execution"
        if isinstance(exc, subprocess.TimeoutExpired):
            cause = "timeout"
        events.fail("credential-unresolved", "resolve-credential", "", cause, exc, host)
    return ""  # No identity proof means bypass; never fall back to a shared config-directory key.


def _request(argv: Sequence[str], env: Mapping[str, str]) -> tuple[str, str, str, Eligible] | str:
    """``(floor host, host, url, what the key adds)`` of a cacheable GET, else the ``BYPASS_CAUSES`` word that keeps
    it out; the floor host is the host as the quota floor names it (``""`` for the default)."""
    if not argv or argv[0] != "api":
        return "not-api"
    if env.get("HSTACK_GH_ETAG_CACHE", "").strip() == "0":
        return "disabled"
    if sys.stdout.isatty() or env.get("GH_FORCE_TTY") or env.get("GH_DEBUG"):
        return "terminal"  # Capturing a terminal changes gh's pretty printing, colours and debug output.
    eligible, shape = _accepts(argv), call_shape(argv)
    if eligible.refusal or shape["method"] != "GET":
        return eligible.refusal or "method"  # call_shape reads a field without -X GET as a POST, as gh sends it
    if any(c in shape["endpoint"] for c in "{}\r\n") or _PLACEHOLDER.search(shape["endpoint"]):
        return "endpoint"
    hosts = destination_hosts(argv, env)
    if len(hosts) != 1:
        return "host"
    host = _normal_host(hosts[0] or "github.com")
    url = _url(shape["endpoint"], host)
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return "url"
    if parts.scheme != "https" or parts.username or parts.password or parts.fragment:
        return "url"
    if parts.path.rstrip("/") in ("/graphql", "/rate_limit", "/api/v3/graphql", "/api/v3/rate_limit"):
        return "free-endpoint"
    return hosts[0], host, url, eligible


def _porcelain(real_gh: str, argv: Sequence[str], env: Mapping[str, str], root: Path,
               events: CacheEvents) -> PorcelainRequest | None:
    """gh_porcelain_cache.py's request for a call this cache lets by. Loaded once a mode or its store exists, so a
    write drops what it makes stale; it imports this file, so it is imported here."""
    chosen = env.get("HSTACK_GH_PORCELAIN_CACHE", "").strip().lower()
    if chosen in ("", "off") and not (root / "porcelain-cache").is_dir():
        return None
    from gh_porcelain_cache import prepare as porcelain

    return porcelain(real_gh, argv, env, root, events, _credential)


def prepare(real_gh: str, argv: Sequence[str], env: Mapping[str, str], root: Path,
            events: CacheEvents | None = None) -> CachedRequest | StatusRead | PagedRead | PorcelainRequest | None:
    """Prepare an eligible GET; unknown identities preserve stdout/exit code and queue a cache warning.

    An ineligible call returns ``None`` with ``events.bypass`` naming why, for the call ledger, or, for a
    ``--include`` read, a ``StatusRead`` that relays its stdout unchanged and keeps its HTTP status (hstack#6796),
    or for a paginated one a ``PagedRead`` that counts its requests."""
    events = events or CacheEvents(root / "etag-cache")
    request = _request(argv, env)
    if isinstance(request, str):
        events.bypass = request
        if wants_count(argv, env):
            return PagedRead(argv, env, events)
        held = _porcelain(real_gh, argv, env, root, events)
        if held is not None:
            return held
        return StatusRead(argv, env, events) if wants_status(argv, request) else None
    floor_host, host, url, eligible = request
    token = _credential(real_gh, env, host, events)
    if not token:
        return None
    import hashlib

    identity = hashlib.sha256(token.encode()).hexdigest()
    # A projection, query fields and keyed switches extend the key, so a plain read keeps the key it had before
    # each was admitted (hstack#5395).
    shape: list[object] = [identity, "GET", url, eligible.accepts, *eligible.extras()]
    key = hashlib.sha256(json.dumps(shape).encode()).hexdigest()
    pinned = dict(env)
    pinned["GH_TOKEN" if host == "github.com" or host.endswith(".ghe.com") else "GH_ENTERPRISE_TOKEN"] = token
    # The response's real quota lands beside the floor's reading of this credential and host (2026-12-19).
    seen = seen_path(root / f"{reading_digest(token_identity(token), bucket_host(floor_host, env))}.json")
    return CachedRequest(argv, pinned, root / "etag-cache", key, token, events, filtered=bool(eligible.jq), seen=seen)


class CachedRequest:
    """A pinned request and its response; the floor still supervises the actual gh child."""

    def __init__(self, argv: Sequence[str], env: dict[str, str], root: Path, key: str, token: str,
                 events: CacheEvents, *, filtered: bool = False, seen: Path | None = None) -> None:
        self.env, self.root, self.key, self.token, self.seen = env, root, key, token, seen
        #: What gh writes to stderr on the 304 this request may get; a matched 304 strips it.
        self.trailer = JQ_304_TRAILER if filtered else PLAIN_304_TRAILER
        self.events = events
        self.events.outcome = "miss"
        self.cached = load(root, key, events)
        conditional = ["-H", f"If-None-Match: {self.cached.etag}"] if self.cached else []
        self.argv = [*argv, "--include", *conditional]
        import tempfile

        self.stdout = tempfile.TemporaryFile(mode="w+b")

    @property
    def outcome(self) -> str:
        return self.events.outcome

    def floor_hit(self, klass: str, env: Mapping[str, str], now: float | None = None) -> int | None:
        """Exit 0 after writing the stored body when GitHub confirmed it inside the poll floor, else ``None``."""
        window = poll_floor_seconds(env)
        if klass == "critical" or window <= 0 or self.cached is None or self.events.cause:
            return None
        # The age of the bytes served, from the same read (hstack#4989), never a later stat of the path: a
        # concurrent poller's atomic replace can make the path name a newer entry than the one held here.
        age = (time.time() if now is None else now) - self.cached.confirmed_at
        if not 0 <= age < window:
            return None
        self.events.outcome = "hit-floor"
        sys.stdout.buffer.write(self.cached.body)
        sys.stdout.buffer.flush()
        return 0

    def finish(self, code: int, stdout: BinaryIO, stderr: bytes, *, refused: bool = False) -> int:
        """Remove our internal headers; only a matched 304 becomes the saved 200 body and exit zero."""
        if refused:
            self.events.write_stderr(stderr)
            return code
        status, headers, body = read_response(stdout)
        self.events.remaining = ratelimit_remaining(headers)
        if self.seen is not None:
            record(self.seen, headers, time.time())
        if status == 304 and code in (0, 1) and self.cached is not None:
            etag, body = self.cached.etag, self.cached.body
            self.events.revalidated_304 = True
            if not self.events.cause:
                self.events.outcome = "hit-304"
            code = 0
            stderr = stderr.removesuffix(self.trailer)
            save(self.root, self.key, etag, body, self.events)
            stdout.seek(0, os.SEEK_END)
        elif (status == 200 and code == 0 and len(body) <= MAX_ENTRY_BYTES
              and b"no-store" not in headers.get(b"cache-control", b"").lower()):
            etag = headers.get(b"etag", b"").decode("ascii", "replace")
            data = etag.encode() + body
            if self.token.encode() not in data and not TOKEN_SHAPES.search(data.decode("utf-8", "replace")):
                save(self.root, self.key, etag, body, self.events)
        sys.stdout.buffer.write(body)
        copy_remaining(stdout, sys.stdout.buffer)
        self.events.write_stderr(stderr)
        return code if code >= 0 else 128 - code
