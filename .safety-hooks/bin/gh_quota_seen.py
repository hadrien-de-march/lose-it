#!/usr/bin/env python3
"""The REST core quota GitHub really reported on a response, beside the ``rate_limit`` reading (2026-12-19).

On 2026-12-19 at 07:47 Paris, real reads by one user answered HTTP 403 with ``X-RateLimit-Resource: core``,
``X-RateLimit-Used: 5000``, ``X-RateLimit-Remaining: 0`` and a reset at 07:59:43, while ``gh api rate_limit`` in the
same minute said core used 265, remaining 4735, reset 08:39:44. The free endpoint misreported the bucket, so the quota
floor, which judged from it alone, kept sending reads into an empty bucket.

So every cached GET (gh_etag_cache.py) records its response's ``X-RateLimit-Remaining`` and ``X-RateLimit-Reset`` for
the core resource here, one small file per credential and host beside the floor's own reading, and the floor judges
with the LOWER of the two. A real reading counts only while it is fresh: seen under ``SEEN_FRESH_SECONDS`` ago and its
reset still ahead. So a stale low reading never blocks, and a real 0 blocks until it ages out or its reset passes; the
next read then sees the bucket again. The file holds three numbers, never a token, URL or body.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path

TYPE_CHECKING = False  # typing's own name for it costs an import on every gh call
if TYPE_CHECKING:
    from typing import TextIO

#: How long a response's real reading counts; older, it is ignored and ``rate_limit`` alone decides.
SEEN_FRESH_SECONDS = 60.0
_FIELDS = ("remaining", "reset", "seen_at")


def reading_digest(identity: str, host: str) -> str:
    """The name the floor gives one credential's reading on one host; the real reading sits beside it."""
    import hashlib

    return hashlib.sha256(f"{identity}|host:{host}".encode()).hexdigest()[:16]


def token_identity(token: str) -> str:
    """The credential digest gh_quota_argv.credential_identity gives a token gh selects."""
    import hashlib

    return hashlib.sha256(("token:" + token).encode()).hexdigest()


def load_reading(handle: TextIO) -> dict[str, float]:
    """Read locked quota state, naming damaged JSON before the floor refreshes it."""
    handle.seek(0)
    try:
        data = json.loads(handle.read() or "{}")
    except json.JSONDecodeError as exc:
        print(f"hstack/gh: quota reading at {handle.name} has invalid JSON ({exc}); refreshing", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def store_reading(handle: TextIO, data: Mapping[str, float]) -> None:
    """Replace the locked quota state; the inode other callers wait on stays."""
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps(data))
    handle.flush()


def invalidate_readings(paths: Mapping[str, Path]) -> None:
    """Expire completed reads without unlinking the inode other callers may already have locked."""
    for host, path in paths.items():
        try:
            with open(path, "a+", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                store_reading(handle, {})
        except OSError as exc:
            print(f"hstack/gh: quota cache invalidation failed for {host or 'the default host'} "
                  f"at {path} ({exc}); its cached balance may be stale until refresh", file=sys.stderr)


def seen_path(reading: Path) -> Path:
    """``<digest>.seen.json`` beside the floor's ``<digest>.json``."""
    return reading.with_name(reading.stem + ".seen.json")


def header_reading(headers: Mapping[bytes, bytes]) -> dict[str, int] | None:
    """``{remaining, reset}`` of a core-resource response's headers, else ``None`` (another resource, or absent)."""
    resource = headers.get(b"x-ratelimit-resource", b"core").strip().lower()
    remaining = headers.get(b"x-ratelimit-remaining", b"").strip()
    reset = headers.get(b"x-ratelimit-reset", b"").strip()
    if resource != b"core" or not remaining.isdigit() or not reset.isdigit():
        return None
    return {"remaining": int(remaining), "reset": int(reset)}


def record(path: Path, headers: Mapping[bytes, bytes], now: float) -> None:
    """Replace the real reading at ``path`` with this response's; a failure is said and never breaks the call."""
    reading = header_reading(headers)
    if reading is None:
        return
    import tempfile

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".seen-", suffix=".tmp")
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps({**reading, "seen_at": now}))
        os.replace(temporary, path)
    except OSError as exc:
        print(f"hstack/gh: could not record the response quota reading at {path} ({exc}); the floor judges "
              "from rate_limit alone", file=sys.stderr)


def fresh(path: Path, now: float, max_age: float = SEEN_FRESH_SECONDS) -> dict[str, float] | None:
    """The real reading at ``path`` while fresh (under ``max_age`` old, reset ahead), else ``None``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        print(f"hstack/gh: unreadable response quota reading at {path} ({exc}); ignored", file=sys.stderr)
        return None
    if not isinstance(data, dict) or not all(type(data.get(k)) in (int, float) for k in _FIELDS):
        return None
    if not 0 <= now - float(data["seen_at"]) < max_age or float(data["reset"]) <= now:
        return None
    return {key: float(data[key]) for key in _FIELDS}


def lowest(data: Mapping[str, float], reading: Path, now: float) -> tuple[dict[str, float], str]:
    """``data`` lowered to the fresh real reading beside ``reading`` when that is lower, and a note saying so."""
    seen = fresh(seen_path(reading), now)
    if seen is None or seen["remaining"] >= data["remaining"]:
        return dict(data), ""
    note = (f"\nhstack/gh: GitHub's own response headers said {int(seen['remaining'])} core calls left "
            f"{int(now - seen['seen_at'])} s ago while rate_limit said {int(data['remaining'])}; the floor "
            "judged the lower.")
    return {**data, "remaining": seen["remaining"], "reset": seen["reset"]}, note
