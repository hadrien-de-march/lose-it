"""Conditional GETs for the deploy-evidence reads: ``gh api --include`` output and an ETag cache.

The gate pages through the same run and job listings on every ``release-tag.sh``
run, every deploy proof and every hourly refresher tick, all against ONE shared
REST bucket. A conditional GET (``If-None-Match``) that GitHub answers ``304 Not
Modified`` costs no core quota, and it means the body is byte-identical to the
one cached. So the cache only ever replays what GitHub has just confirmed
unchanged, and has no TTL that could stand in for a read. One kind of path is answered by the cache alone
(:func:`immutable`): the recursive tree or the blob of a full Git SHA, and the compare of two full commit SHAs.
Git names those by their content, so asking again can only return the same bytes, and every pass of the gate used
to spend one request per ancestor on each.

Entries are keyed by the request path AND the token's identity (a SHA-256 of the
credential, never the credential), so two accounts never share an entry. An
entry that cannot be read back exactly as it was written (not JSON, another
version, another path, an invalid ETag, a body that is not JSON) is DROPPED and
named on stderr, and the read goes out unconditionally: a corrupt entry is never
trusted. A failed write is named too and costs only the next read its 304.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass
from pathlib import Path

CACHE_VERSION = 1
#: Housekeeping only: an entry older than this is deleted (a miss costs one normal GET).
MAX_AGE_SECONDS = 3 * 86400
_ETAG = re.compile(r'(?:W/)?"[^"\r\n]*"')
_BLANK_LINE = re.compile(r"\r?\n\r?\n")
_STATUS_LINE = re.compile(r"HTTP/\S+ (\d{3})(?: .*)?")
_SHA = "[0-9a-f]{40}"
_IMMUTABLE = re.compile(rf"repos/[^/?]+/[^/?]+/(?:git/trees/{_SHA}\?recursive=1|git/blobs/{_SHA}|"
                        rf"compare/{_SHA}\.\.\.{_SHA})")


@dataclass(frozen=True)
class Response:
    """What ``gh api --include`` printed: the status, the lower-cased headers, the body text."""

    status: int
    headers: dict[str, str]
    body: str


@dataclass(frozen=True)
class CachedResponse:
    """The last 200 GitHub returned for one path: its ETag and its body text."""

    etag: str
    body: str


def parse_response(output: str) -> Response | None:
    """The response in ``gh api --include`` stdout, or ``None`` when it carries no HTTP status line.

    ``None`` is a gh that failed before any response (no network, no credential): the caller
    judges the exit code and stderr.
    """

    if not output.startswith("HTTP/"):
        return None
    parts = _BLANK_LINE.split(output, maxsplit=1)
    lines = parts[0].splitlines()
    match = _STATUS_LINE.fullmatch(lines[0])
    if match is None:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, sep, value = line.partition(":")
        if sep:
            headers.setdefault(name.strip().lower(), value.strip())
    return Response(status=int(match[1]), headers=headers, body=parts[1] if len(parts) == 2 else "")


def valid_etag(value: str) -> bool:
    return _ETAG.fullmatch(value) is not None


def immutable(path: str) -> bool:
    """Whether ``path`` names Git content by full SHAs only: a branch, a tag or a short SHA may move."""
    return _IMMUTABLE.fullmatch(path) is not None


class EtagCache:
    """One directory of ``<sha256(identity, path)>.json`` entries, written atomically."""

    def __init__(self, root: Path, identity: str) -> None:
        self._root = root
        self._identity = identity

    def _file(self, path: str) -> Path:
        key = hashlib.sha256(f"{self._identity}\0{path}".encode()).hexdigest()
        return self._root / f"{key}.json"

    def lookup(self, path: str) -> CachedResponse | None:
        """The cached response for ``path``; ``None`` when absent, or corrupt (DROPPED and named)."""

        file = self._file(path)
        try:
            document = json.loads(file.read_text(encoding="utf-8"))
            return self._checked(document, path)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, KeyError, TypeError, EOFError, zlib.error) as exc:
            print(f"deploy-evidence: ETag cache entry {file} is corrupt ({type(exc).__name__}: {exc}); dropped, "
                  f"GET {path} goes out unconditionally", file=sys.stderr)
            self._drop(file)
            return None

    @staticmethod
    def _checked(document: object, path: str) -> CachedResponse:
        if not isinstance(document, dict) or document["version"] != CACHE_VERSION or document["path"] != path:
            raise ValueError("version or path does not match the request")
        etag = document["etag"]
        if not isinstance(etag, str) or not valid_etag(etag):
            raise ValueError(f"invalid ETag {etag!r}")
        body = gzip.decompress(base64.b64decode(document["body_gz_b64"], validate=True)).decode("utf-8")
        json.loads(body)
        return CachedResponse(etag=etag, body=body)

    @staticmethod
    def _drop(file: Path) -> None:
        try:
            file.unlink(missing_ok=True)
        except OSError as exc:
            print(f"deploy-evidence: cannot delete the corrupt ETag cache entry {file} ({exc}); it stays "
                  "untrusted and is overwritten by the next 200", file=sys.stderr)

    def store(self, path: str, etag: str, body: str) -> None:
        """Remember a 200's ETag and body; a failed write is named on stderr, never raised."""

        packed = base64.b64encode(gzip.compress(body.encode("utf-8"))).decode("ascii")
        payload = json.dumps({"version": CACHE_VERSION, "path": path, "etag": etag, "body_gz_b64": packed})
        try:
            self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile("w", dir=self._root, delete=False, encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(handle.name, self._file(path))
        except OSError as exc:
            print(f"deploy-evidence: ETag cache cannot store GET {path} under {self._root} "
                  f"({type(exc).__name__}: {exc}); the next read is a normal request", file=sys.stderr)

    def prune(self, *, now: float | None = None) -> int:
        """Delete entries older than :data:`MAX_AGE_SECONDS`; the number removed."""

        cutoff = (time.time() if now is None else now) - MAX_AGE_SECONDS
        removed = 0
        for entry in self._root.glob("*.json") if self._root.is_dir() else ():
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed
