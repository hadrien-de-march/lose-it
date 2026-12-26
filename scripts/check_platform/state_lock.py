"""One lock per state folder of the board, for a read followed by a write of a file in it.

Two boards of one host run at once (the hourly archive tick and one by hand). Without a lock, the second one to write
puts back what it read before the first one wrote. The lock is held on the folder itself, so it leaves no file behind.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Final

#: A holder only reads and writes one file. The slowest save measured took 20 s, on a loaded host.
LOCK_WAIT_SECONDS: Final = 60.0


@contextlib.contextmanager
def locked(folder: Path) -> Iterator[None]:
    """Hold ``folder`` (made when absent); one still held after :data:`LOCK_WAIT_SECONDS` raises ``TimeoutError``."""
    folder.mkdir(parents=True, exist_ok=True)
    handle = os.open(folder, os.O_RDONLY)
    try:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"{folder} is held by another board since {LOCK_WAIT_SECONDS:g} s") from exc
                time.sleep(0.2)
        yield
    finally:
        os.close(handle)  # closing it releases the lock
