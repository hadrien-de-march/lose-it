"""The Agent gate's transcript cache stays bounded: entries unseen for days are dropped, at most once an hour.

The gate runs before every launch, and a prune reads the time of every entry (MEASURED 2026-12-23 on one Mac: 2,322
files, 0.5 s at load 196). An entry lives for days, so a prune an hour late changes nothing. The time of the last
prune is the mtime of ``STAMP`` in the cache directory. A stamp that is absent, cannot be read, is not a regular file
or is dated in the future is no proof of a prune: the launch prunes. Two launches that prune at once are harmless
(each entry is deleted once). Nothing here refuses a launch.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

STAMP = ".pruned"  # neither ``.json`` nor ``.tmp``: never itself an entry
EVERY_S = 3600.0
Note = Callable[[str], None]


def prune(directory: Path, now: float, keep_s: float, note: Note) -> None:
    """Drop every entry (and left-over temporary file) of ``directory`` unseen for ``keep_s``."""
    try:
        listed = list(os.scandir(directory))
    except FileNotFoundError:
        return
    except OSError as error:
        note(f"{directory} could not be listed for pruning ({type(error).__name__}: {error})")
        return
    for item in listed:
        try:
            if item.name.endswith((".json", ".tmp")) and item.stat().st_mtime < now - keep_s:
                os.unlink(item.path)
        except FileNotFoundError:
            continue  # a concurrent prune took it
        except OSError as error:
            note(f"{item.path} could not be pruned ({type(error).__name__}: {error})")


def pruned_lately(directory: Path, now: float, note: Note) -> bool:
    """Whether the stamp proves a prune less than ``EVERY_S`` before ``now``; anything unclear is False, and a stamp
    that is there but cannot be read is named."""
    try:
        info = (directory / STAMP).lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        note(f"the prune stamp {directory / STAMP} could not be read ({type(error).__name__}: {error}), so this "
             "launch prunes")
        return False
    return stat.S_ISREG(info.st_mode) and 0 <= now - info.st_mtime < EVERY_S


def _stamp(directory: Path, now: float, note: Note) -> None:
    """Date the stamp ``now``. One that cannot be written is named: every launch then prunes, as before the stamp."""
    try:
        descriptor = os.open(directory / STAMP, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
        try:
            os.utime(descriptor, (now, now))
        finally:
            os.close(descriptor)
    except FileNotFoundError:
        return  # no cache directory yet: nothing to prune either
    except OSError as error:
        note(f"the prune stamp {directory / STAMP} could not be written ({type(error).__name__}: {error}), so every "
             "launch prunes")


def prune_hourly(directory: Path, now: float, keep_s: float, note: Note) -> None:
    """``prune`` unless the last one is under an hour old. The stamp is dated first, so launches that arrive while a
    slow prune runs do not each start their own."""
    if pruned_lately(directory, now, note):
        return
    _stamp(directory, now, note)
    prune(directory, now, keep_s, note)
