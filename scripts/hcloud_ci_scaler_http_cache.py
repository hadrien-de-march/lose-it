"""Server-validated GitHub response cache shared by the scaler and history reader.

Every read reaches GitHub. Only a 304 reuses saved JSON; failures never become
saved success. The historical module name keeps the standalone scaler bundle.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

MAX_CACHE_ENTRIES = 1024
ETAG = re.compile(r'(?:W/)?"[^"\r\n]*"')
Transport = Callable[..., str]


@dataclass(frozen=True)
class ListingCost:
    """The conditional pages GitHub answered over some time; a 304 spends none of the login's hourly quota."""

    answered: int = 0
    not_modified: int = 0

    def text(self) -> str:
        return f"{self.answered} GitHub page(s) read, {self.not_modified} unchanged (304, no quota)"

    def as_json_dict(self) -> dict[str, int]:
        return {"answered": self.answered, "not_modified": self.not_modified}


class _Meter:
    """The :class:`ListingCost` since it was last taken: several threads read pages, the feeding loop's among them."""

    def __init__(self) -> None:
        self._lock, self._cost = threading.Lock(), ListingCost()

    def count(self, status: int) -> None:
        with self._lock:
            self._cost = ListingCost(self._cost.answered + 1, self._cost.not_modified + (status == 304))

    def take(self) -> ListingCost:
        with self._lock:
            cost, self._cost = self._cost, ListingCost()
        return cost


_METER = _Meter()


def take_listing_cost() -> ListingCost:
    """The pages this process read since the last call. A process runs several ticks, and its loop reads between them:
    each page is counted once, in the summary of the tick that ends next."""
    return _METER.take()


class CacheError(RuntimeError):
    """A named transport, cache or HTTP representation failure."""


def parsed(text: str, where: str) -> object:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise CacheError(f"{where}: output is not JSON ({exc}): {text[:200]!r}") from exc


class ConditionalCache:
    """An optimization only: no TTL or saved body can authorize a local-only read."""

    def __init__(self, root: Path, *, read_only: bool = False) -> None:
        self.root, self.read_only = root, read_only

    def path(self, endpoint: str, env: Mapping[str, str]) -> Path:
        identity = json.dumps([env.get("GH_HOST", ""), endpoint])
        return self.root / (hashlib.sha256(identity.encode()).hexdigest() + ".json")

    def read(self, path: Path) -> tuple[str, str] | None:
        try:
            document = json.loads(path.read_text())
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise CacheError(f"cannot read GitHub conditional cache {path}: {exc}") from exc
        if (not isinstance(document, dict) or document.get("version") != 1
                or not isinstance(document.get("body"), str) or not isinstance(document.get("etag"), str)
                or not ETAG.fullmatch(document["etag"])):
            raise CacheError(f"malformed GitHub conditional cache {path}")
        parsed(document["body"], f"GitHub conditional cache {path}")
        return document["etag"], document["body"]

    def _saved(self, path: Path, endpoint: str) -> tuple[str, str] | None:
        """The kept validator and body. A damaged entry is a miss named on stderr: the page is read in full instead."""
        try:
            return self.read(path)
        except CacheError as exc:
            print(f"WARN {exc}; reading {endpoint} in full instead", file=sys.stderr)
            return None

    def save(self, path: Path, etag: str | None, body: str) -> None:
        if self.read_only:
            return
        try:
            if etag is None:
                path.unlink(missing_ok=True)
                return
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor, temporary = tempfile.mkstemp(prefix=".response-", dir=self.root)
            try:
                with os.fdopen(descriptor, "w") as handle:
                    json.dump({"version": 1, "etag": etag, "body": body}, handle)
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)
            self._prune()
        except OSError as exc:
            raise CacheError(f"cannot save GitHub conditional cache {path}: {exc}") from exc

    def _prune(self) -> None:
        # Only this cache's SHA256 filenames; never unrelated state or in-flight writes.
        files = [p for p in self.root.glob("*.json") if re.fullmatch(r"[0-9a-f]{64}\.json", p.name)]
        if len(files) <= MAX_CACHE_ENTRIES:
            return
        dated = []
        for path in files:
            try:
                dated.append((path.stat().st_mtime_ns, path))
            except FileNotFoundError:  # another member's concurrent prune
                continue
        for _, path in sorted(dated)[:max(0, len(dated) - MAX_CACHE_ENTRIES)]:
            path.unlink(missing_ok=True)

    def get(self, argv: list[str], endpoint: str, run: Transport, env: Mapping[str, str]) -> str:
        path = self.path(endpoint, env)
        saved = self._saved(path, endpoint)
        request = [*argv, "--include"]
        if saved is not None:
            request.extend(["--header", f"If-None-Match: {saved[0]}"])
        output = run(request, env=env, stdin=None, allow_not_modified=True)
        status, etag, body = response(output, endpoint=endpoint)
        _METER.count(status)
        if status == 304:
            if saved is None:
                raise CacheError(f"GitHub returned 304 without a cached representation for {endpoint}")
            # If-None-Match uses weak comparison; GitHub drops W/ on its 304 ETag.
            if body.strip() or (etag is not None and etag.removeprefix("W/") != saved[0].removeprefix("W/")):
                raise CacheError(f"GitHub 304 changed its body or validator for {endpoint}")
            return saved[1]
        parsed(body, f"GitHub response for {endpoint}")
        self.save(path, etag, body)
        return body


def response(output: str, *, endpoint: str = "gh stdout") -> tuple[int, str | None, str]:
    """Parse gh --include output; JSON-only wrappers remain fresh, uncached reads."""
    if not output.startswith("HTTP/"):
        return 200, None, output
    parts = re.split(r"\r?\n\r?\n", output, maxsplit=1)
    if len(parts) != 2:
        raise CacheError(f"GitHub response for {endpoint} has no body separator; status={output.splitlines()[0]!r}")
    lines, body = parts[0].splitlines(), parts[1]
    match = re.fullmatch(r"HTTP/\S+ (200|304)(?: .*)?", lines[0])
    if match is None:
        raise CacheError(f"unexpected GitHub response status for {endpoint}: {lines[0]}")
    tags = [line.partition(":")[2].strip() for line in lines[1:] if line.lower().startswith("etag:")]
    if len(tags) > 1 or (tags and not ETAG.fullmatch(tags[0])):
        raise CacheError(f"GitHub response for {endpoint} has an invalid or repeated ETag: {tags!r}")
    return int(match[1]), tags[0] if tags else None, body


def response_status(output: str) -> int | None:
    """The HTTP status of gh ``--include`` output, from its status line; ``None`` when it carries none."""
    first_line = output.splitlines()[0] if output else ""
    match = re.fullmatch(r"HTTP/\S+ (\d{3})(?: .*)?", first_line)
    return None if match is None else int(match[1])


def not_modified_output(output: str) -> bool:
    """gh exits 1 for 304; accept the actual HTTP status, never an error message alone."""
    # Headers/body are validated by the cache reader, which can name the endpoint.
    return response_status(output) == 304
