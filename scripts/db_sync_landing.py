"""Landing a file under a name an application reads: atomic, one at a time, and leaving no debris.

Split out of `db_sync_sqlite.py` at the 400-line cap (round 9 of hstack#1774),
along a seam the adapter already had: these primitives know nothing about a
dataset, only about putting a staged file where a reader expects the real one.

- `staged_file` reserves a UNIQUE staging name beside the target (round 8: a
  fixed name was shared by a push and a pull into one file) and REMOVES it on
  every path that does not rename it into place (round 9: a failed or killed
  landing left a full-size snapshot behind, every time).
- `landing_lock` lets one landing into a target run at a time, across processes,
  and reports when it was taken so `sweep_orphans` can clear what a killed
  landing left: while the lock is held no other landing into that target can be
  using a staging file older than it.
"""

from __future__ import annotations

import fcntl
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from db_sync_adapter import AdapterError

STAGING_SUFFIX = ".incoming"
# The EXACT name `staging_path` mints: `<name>.<8 mkstemp characters>.incoming`.
# Matching the bare suffix swept a real data file that merely ends in `.incoming`
# (review of hstack#1774, round 10); only a name this module could have made is debris.
_MKSTEMP_TAIL = r"\.[a-z0-9_]{8}" + re.escape(STAGING_SUFFIX)


@contextmanager
def staged_file(target: Path, suffix: str) -> Iterator[Path]:
    """A unique staging path beside ``target``, removed afterwards unless it was renamed into place."""
    staged = staging_path(target, suffix)
    try:
        yield staged
    finally:
        staged.unlink(missing_ok=True)


def sweep_orphans(target: Path, sidecar_dirs: list[Path], since: float) -> list[Path]:
    """Remove staging files for ``target`` and its sidecars that predate the held lock.

    Only called while `landing_lock` is held, so none of them can belong to a
    running landing: they are what a killed one left. Newer files are left
    alone. Returns what was removed.
    """
    own = re.compile(re.escape(target.name) + _MKSTEMP_TAIL)
    candidates = [p for p in target.parent.glob(f"*{STAGING_SUFFIX}") if own.fullmatch(p.name)]
    staged = re.compile(".+" + _MKSTEMP_TAIL)
    for directory in sidecar_dirs:
        if directory.is_dir():
            candidates += [p for p in directory.rglob(f"*{STAGING_SUFFIX}") if staged.fullmatch(p.name)]
    removed = []
    for orphan in candidates:
        try:
            if orphan.is_file() and orphan.stat().st_mtime < since:
                orphan.unlink()
                removed.append(orphan)
        except OSError as error:
            raise AdapterError(f"could not remove the orphaned staging file {orphan}: {error}",
                               stderr=str(error)) from error
    return removed


def atomic_place(staged: Path, target: Path) -> None:
    """Land ``staged`` at ``target`` by rename, never by copy.

    ``os.replace`` is atomic within a filesystem, so a reader sees the old file
    or the new one. The staging file is a SIBLING of the target for exactly that
    reason: a cross-device rename is a copy, and a copy has the torn window this
    exists to close.

    THE TARGET KEEPS ITS MODE: `os.replace` keeps the STAGED file's 0644, so a
    landing on a replica `demote` made 0444 made it writable again (round 5 of
    hstack#1774). Here, because every landing passes through this function.
    """
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            staged.chmod(stat.S_IMODE(target.stat().st_mode))
        os.replace(staged, target)
    except OSError as error:
        raise AdapterError(f"could not land {staged} at {target}: {error}", stderr=str(error)) from error


def staging_path(target: Path, suffix: str) -> Path:
    """A staging name no other landing can share, BESIDE ``target`` (same filesystem).

    The fixed `.incoming` name was shared by a push and a pull into the same
    file, so one run hashed and renamed the other's half-written snapshot onto
    the app's path (round 8 of hstack#1774). `mkstemp` reserves a unique name;
    it is emptied so `VACUUM INTO` may write it.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=f"{target.name}.", suffix=suffix)
    os.close(handle)
    Path(name).unlink()
    return Path(name)


@contextmanager
def landing_lock(target: Path) -> Iterator[float]:
    """One landing into ``target`` at a time, across processes: refused, not waited for.

    A second run arriving while one lands (a manual run overlapping a tick, or
    both hosts' ticks landing into one replica) is told so by name; the next
    tick lands (round 8 of hstack#1774).
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = target.parent / f".{target.name}.landing.lock"
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise AdapterError(f"another landing into {target} is in progress (lock {lock}); the next tick "
                               f"lands.", stderr=str(error)) from error
        try:
            yield time.time()
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


# Files SQLite REPLAYS into whatever database carries their name: a non-empty
# WAL (committed frames not yet checkpointed) and a hot rollback journal.
REPLAYED = ("-wal", "-journal")


def land_database(staged: Path, target: Path) -> None:
    """Rename ``staged`` over ``target`` -- refused while SQLite would replay into it.

    A rename swaps the file under the name but leaves the name's `-wal` /
    `-journal`, and SQLite replays a non-empty one into whatever file now
    carries the name: old frames over new pages (round 6 of hstack#1774). They
    cannot be deleted safely (a live reader of the old file relies on them) and
    cannot be swapped in the same atomic step, so a landing with one present is
    REFUSED, naming it; once whoever wrote it checkpoints or closes -- a replica
    should have no writer -- the next tick lands. The rename itself keeps its
    atomicity: a reader sees the old database or the new one.
    """
    live = [str(target) + suffix for suffix in REPLAYED
            if Path(str(target) + suffix).is_file() and Path(str(target) + suffix).stat().st_size > 0]
    if live:
        staged.unlink(missing_ok=True)
        raise AdapterError(
            f"refusing to land {target}: {live} hold frames SQLite would replay into the new file. "
            f"A writer has it open (a replica should have none) or crashed mid-write. Checkpoint it "
            f"(`sqlite3 {target} 'PRAGMA wal_checkpoint(TRUNCATE)'`) or close that writer; the next "
            f"tick lands."
        )
    atomic_place(staged, target)
