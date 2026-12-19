"""Read immutable remote claim objects in bulk, without per-file REST calls."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO
from urllib.parse import urlsplit

OID = re.compile(r"^[0-9a-f]{40}$")
FRAGMENTS = "coordination/current_actions.d/"


class RemoteListFailure(Exception):
    def __init__(self, message: str, stderr: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.stderr = stderr


def _git(args: list[str], *, data: bytes | None = None) -> bytes:
    context = re.sub(r"(https?://)[^/\s]+@", r"\1<redacted>@", repr(args))
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", *args], input=data, capture_output=True, timeout=120,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = re.sub(r"(https?://)[^/\s]+@", r"\1<redacted>@", str(exc))
        captured = exc.stderr if isinstance(exc, subprocess.TimeoutExpired) else None
        stderr = captured.decode("utf-8", errors="replace") if isinstance(captured, bytes) else captured or ""
        stderr = re.sub(r"(https?://)[^/\s]+@", r"\1<redacted>@", stderr)
        raise RemoteListFailure(
            f"coordination_fragments: Git object command {context} could not complete: {detail}.", stderr) from exc
    if result.returncode or result.stderr:
        stderr = result.stderr.decode("utf-8", errors="replace")
        stderr = re.sub(r"(https?://)[^/\s]+@", r"\1<redacted>@", stderr)
        raise RemoteListFailure(
            f"coordination_fragments: git object read failed (exit {result.returncode}); command {context}.", stderr)
    return result.stdout


def validate_url(repo: str, url: object) -> str:
    if not isinstance(url, str):
        raise RemoteListFailure(f"coordination_fragments: repository URL is missing for {repo}.")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path.rstrip("/") != f"/{repo}"):
        raise RemoteListFailure(f"coordination_fragments: repository URL does not identify {repo} over HTTPS.")
    return url.rstrip("/") + ".git"


def _cache_dir(remote: str) -> Path:
    root = Path(os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache"))
    if not root.is_absolute():
        raise RemoteListFailure("coordination_fragments: XDG_CACHE_HOME must be an absolute directory.")
    identity = hashlib.sha256(remote.encode()).hexdigest()
    return root / "coordination-fragments" / identity


def _try_cache_lock(stream: BinaryIO) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError as exc:
        if exc.errno in (errno.EAGAIN, errno.EACCES):
            return False
        raise RemoteListFailure(f"coordination_fragments: cannot lock shared Git cache: {exc}.") from exc


@contextmanager
def _cache_lock(cache: Path) -> Iterator[None]:
    cache.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (cache.parent / f"{cache.name}.lock").open("a+b") as stream:
        if os.fstat(stream.fileno()).st_size == 0:
            stream.write(b"\0")
            stream.flush()
        deadline = time.monotonic() + 45
        while not _try_cache_lock(stream):
            if time.monotonic() >= deadline:
                raise RemoteListFailure("coordination_fragments: shared Git cache remained busy for 45 seconds.")
            time.sleep(0.1)
        yield


def _probe_is_cached(raw: bytes, cache: Path, head: str) -> bool:
    if raw == f"{head}^{{commit}} missing\n".encode():
        return False
    fields = raw.split()
    if (len(fields) != 3 or fields[:2] != [head.encode(), b"commit"] or not fields[2].isdigit()
            or not raw.endswith(b"\n") or len(raw.splitlines()) != 1):
        raise RemoteListFailure(
            f"coordination_fragments: invalid commit probe for cache {cache} head {head}: {raw[:200]!r}.")
    return True


def _cached_commit(cache: Path, head: str) -> bool:
    try:
        result = subprocess.run(
            ["git", "--no-replace-objects", "--git-dir", str(cache), "cat-file", "--batch-check"],
            input=f"{head}^{{commit}}\n".encode(), capture_output=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RemoteListFailure(
            f"coordination_fragments: cached commit probe failed for cache {cache} head {head}: {exc}.") from exc
    if result.returncode or result.stderr:
        raise RemoteListFailure(
            f"coordination_fragments: cached commit probe refused cache {cache} head {head} "
            f"(exit {result.returncode}).", result.stderr.decode("utf-8", errors="replace")
        )
    return _probe_is_cached(result.stdout, cache, head)


def _fetch_credentials(remote: str) -> list[str]:
    parsed = urlsplit(remote)
    if parsed.scheme not in {"http", "https"}:
        return []
    if not parsed.netloc:
        raise RemoteListFailure("coordination_fragments: authenticated Git remote has no host.")
    # Reuse gh's active environment/session without persisting a credential or a helper in the cache.
    return ["-c", "credential.helper=", "-c",
            f"credential.{parsed.scheme}://{parsed.netloc}.helper=!gh auth git-credential"]


def prepare_cache(remote: str, heads: list[str]) -> Path:
    cache = _cache_dir(remote)
    with _cache_lock(cache):
        if not cache.exists():
            _git(["init", "--quiet", "--bare", str(cache)])
        missing = [head for head in sorted(set(heads)) if not _cached_commit(cache, head)]
        if missing:
            _git(["--git-dir", str(cache), *_fetch_credentials(remote), "-c", "fetch.fsckObjects=true",
                  "fetch", "--quiet", "--no-tags",
                  "--no-write-fetch-head", "--no-recurse-submodules", "--depth=1", "--", remote, *missing])
    return cache


def _fragment_entry(raw: bytes) -> tuple[str, str] | None:
    try:
        header, path_bytes = raw.split(b"\t", 1)
        mode, kind, oid = header.decode("ascii").split()
        path = path_bytes.decode("utf-8")
    except (UnicodeError, ValueError) as exc:
        raise RemoteListFailure(f"coordination_fragments: malformed git tree entry: {exc}.") from exc
    if not path.startswith(FRAGMENTS):
        raise RemoteListFailure("coordination_fragments: git returned an out-of-scope claim path.")
    name = path.removeprefix(FRAGMENTS)
    if "/" in name or not name.endswith(".md") or name.lower() == "readme.md":
        return None
    if kind != "blob" or mode not in ("100644", "100755") or OID.fullmatch(oid) is None:
        raise RemoteListFailure(f"coordination_fragments: claim {path} is not a regular Git blob.")
    return path, oid


def _claim_root_is_tree(cache: Path, head: str) -> bool:
    path = FRAGMENTS.rstrip("/")
    raw = _git(["--git-dir", str(cache), "ls-tree", "-z", head, "--", path])
    if not raw:
        return False
    fields = raw.rstrip(b"\0").split(b"\t")
    if len(fields) != 2 or fields[1] != path.encode() or not raw.endswith(b"\0"):
        raise RemoteListFailure(f"coordination_fragments: malformed claim-directory root at {head}.")
    metadata = fields[0].split()
    if len(metadata) != 3 or metadata[:2] != [b"040000", b"tree"]:
        raise RemoteListFailure(f"coordination_fragments: {path} is not a Git tree at {head}.")
    if OID.fullmatch(metadata[2].decode("ascii", errors="replace")) is None:
        raise RemoteListFailure(f"coordination_fragments: invalid claim-directory identity at {head}.")
    return True


def fragment_tree(cache: Path, head: str) -> dict[str, str]:
    if not _claim_root_is_tree(cache, head):
        return {}
    raw = _git(["--git-dir", str(cache), "ls-tree", "-r", "-z", "--full-tree", head, "--", FRAGMENTS])
    if raw and not raw.endswith(b"\0"):
        raise RemoteListFailure(f"coordination_fragments: incomplete Git tree response at {head}.")
    result = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        entry = _fragment_entry(row)
        if entry is None:
            continue
        path, oid = entry
        if path in result:
            raise RemoteListFailure(f"coordination_fragments: duplicate claim path {path} at {head}.")
        result[path] = oid
    return result


def _read_blob(raw: bytes, offset: int, expected: str) -> tuple[bytes, int]:
    newline = raw.find(b"\n", offset)
    header = raw[offset:newline].split() if newline >= 0 else []
    if len(header) != 3 or header[:2] != [expected.encode(), b"blob"]:
        raise RemoteListFailure(f"coordination_fragments: unreadable Git blob {expected}.")
    try:
        size = int(header[2])
    except ValueError as exc:
        raise RemoteListFailure(f"coordination_fragments: invalid size for Git blob {expected}.") from exc
    start = newline + 1
    end = start + size
    if size < 0 or raw[end:end + 1] != b"\n" or end >= len(raw):
        raise RemoteListFailure(f"coordination_fragments: truncated Git blob {expected}.")
    body = raw[start:end]
    actual = hashlib.sha1(f"blob {len(body)}\0".encode() + body, usedforsecurity=False).hexdigest()
    if actual != expected:
        raise RemoteListFailure(f"coordination_fragments: Git blob {expected} failed content identity verification.")
    return body, end + 1


def read_blobs(cache: Path, oids: list[str]) -> dict[str, bytes]:
    unique = sorted(set(oids))
    if not unique:
        return {}
    request = ("\n".join(unique) + "\n").encode()
    raw = _git(["--git-dir", str(cache), "cat-file", "--batch"], data=request)
    bodies = {}
    offset = 0
    for oid in unique:
        bodies[oid], offset = _read_blob(raw, offset, oid)
    if offset != len(raw):
        raise RemoteListFailure("coordination_fragments: unexpected trailing Git blob response.")
    return bodies


def write_receipt(cache: Path, receipt: dict[str, object]) -> Path:
    encoded = json.dumps(receipt, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    identity = hashlib.sha256(encoded.encode()).hexdigest()
    directory = cache / "receipts"
    directory.mkdir(exist_ok=True)
    target = directory / f"{identity}.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as stream:
        stream.write(encoded)
        temporary = Path(stream.name)
    os.replace(temporary, target)
    return target
