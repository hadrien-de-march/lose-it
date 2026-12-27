"""The lock and the state file of a watch of the hourly ``--archive-tick``, and what a watch that is off does with it.

A watch remembers its open episodes, so that each is told once. A watch that is off sees no episode end: an episode
left open in its file would silence the next one when the watch is on again. :func:`forget` removes the file, for
``programme_ping.py``, ``gate_starvation_watch.py`` and the three machine watches.
"""

from __future__ import annotations

import fcntl
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

EXIT_DEFERRED = 75


def under_lock(path: Path, lock_name: str, watch: str, work: Callable[[Path], int]) -> int:
    """``work`` on a watch's state file while this tick holds the watch's lock; 75 when another tick holds it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(lock_name).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"{watch} deferred: another tick holds its lock", file=sys.stderr)
            return EXIT_DEFERRED
        return work(path)


def _present(path: Path) -> bool:
    """Whether ``path`` is there. Raises when that cannot be told, which ``Path.exists`` hides since Python 3.14."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def remove(path: Path, watch: str) -> int:
    """Remove the state file, damaged or not, and say so; 0. The caller holds the watch's lock."""
    if _present(path):
        path.unlink()
        print(f"{watch} off: {path} removed, so an episode left open does not silence the next one", file=sys.stderr)
    return 0


def forget(path: Path, lock_name: str, watch: str) -> int:
    """Remove the state file of a watch that is off: 0, also with no file; 2, said on stderr, when it cannot be
    removed; 75 when another tick holds the watch's lock, also before that tick has written its first file. A watch
    that never ran leaves nothing behind. Each watch removes its own file only."""
    try:
        if not _present(path) and not _present(path.with_name(lock_name)):
            return 0
        return under_lock(path, lock_name, watch, partial(remove, watch=watch))
    except OSError as exc:
        print(f"{watch} FAILED: it is off, and its state {path} could not be removed: {exc}", file=sys.stderr)
        return 2
