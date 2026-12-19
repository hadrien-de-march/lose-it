"""Fingerprint one claim generation: the lock directory and EVERY entry in it.

The unlocked prune/reclaim survey records this value; the locked step removes a
slot only when it reads the same value again (hstack#2981). The directory is
listed rather than matched against a fixed list of metadata names, so a file a
later claim format adds (or one a quarantine writes: ``failed_at``,
``blocked_by_path``) invalidates the survey without this file changing.
"""
from __future__ import annotations

import hashlib
import json
import stat
import sys
from pathlib import Path


def _entry(item: Path) -> tuple[object, ...]:
    """Identity, size and mtime of one entry, plus the bytes of a regular file."""
    meta = item.lstat()
    content = item.read_bytes().hex() if stat.S_ISREG(meta.st_mode) else ''
    return (item.name, meta.st_dev, meta.st_ino, meta.st_mode, meta.st_size, meta.st_mtime_ns, content)


def snapshot(path: Path) -> str:
    """A replaced directory, any metadata write and any heartbeat touch change the value."""
    directory = path.stat()
    parts: list[object] = [(directory.st_dev, directory.st_ino, directory.st_mtime_ns)]
    parts.extend(_entry(item) for item in sorted(path.iterdir()))
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def main(argv: list[str]) -> int:
    """Print the survey credential, or name the lock directory that could not be read."""
    if len(argv) != 1:
        print('usage: worktree_claim_snapshot.py LOCK_DIRECTORY', file=sys.stderr)
        return 2
    try:
        print(snapshot(Path(argv[0])))
    except OSError as exc:
        print(f'worktree claim snapshot: {argv[0]}: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
