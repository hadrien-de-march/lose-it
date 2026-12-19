"""Local mutual exclusion for one lease file, family-standard ``flock``.

Its own module because it is INFRASTRUCTURE rather than lease semantics — it knows
nothing about holders, epochs or tokens — and because `db_lease_state.py` crossed
the 400-line cap once it took on the authorization predicate both command modules
share. Nothing in `db_lease_state` uses this, so importing the other way creates
no cycle.

Local is all it can be: a lock shared between hosts would need the link, and the
whole design assumes there may not be one. What this prevents is two processes on
ONE machine — a backend, a CLI and a sync agent — racing each other, which is the
only race a single machine can actually lose.
"""

from __future__ import annotations

import errno
import fcntl
import os
import time
from pathlib import Path

from db_lease_state import EXIT_CONFLICT, LOCK_TIMEOUT_SECONDS, die, sidecar


class Lock:
    """Local mutual exclusion, family-standard ``flock`` on a sidecar file.

    Local is all it can be: a lock shared between hosts would need the link. What
    this prevents is two processes on ONE machine — a backend, a CLI and a sync
    agent — racing each other, which is the only race a single machine can lose.
    """

    def __init__(self, target: Path) -> None:
        self.path = sidecar(target, ".lock")
        self._fd: int | None = None

    def __enter__(self) -> Lock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + LOCK_TIMEOUT_SECONDS
        while True:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    die(f"timed out waiting for lock {self.path}", EXIT_CONFLICT)
                time.sleep(0.05)
                continue
            self._fd = fd
            return self

    def __exit__(self, _t: object, _e: object, _tb: object) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
