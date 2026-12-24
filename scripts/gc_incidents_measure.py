#!/usr/bin/env python3
"""Size the entries of one ``.incidents`` pool for ``gc-stale-incidents.sh``.

Usage: gc_incidents_measure.py <pool> <cache_dir> <budget_seconds> <deadline>
       gc_incidents_measure.py --reap <tombstone>   (see ``reap_tombstone``)
       gc_incidents_measure.py --du-one <path> <budget_seconds> <deadline>   (see ``measure_one``)

``<deadline>`` is the caller's ``time.monotonic()`` instant (one clock for every process of the host): the caller
takes it ONCE, so all the sizing of its run shares ``<budget_seconds>``, which here only names the budget in messages.

stdin   ``<mtime>\\t<dev:ino>\\t<name>`` per entry (blank lines ignored).
stdout  ``<mtime>\\t<dev:ino>\\t<kb or ?>\\t<name>``: exactly one row per input
        row, in input order. ``?`` means NOT MEASURED; the reason is on stderr.

Each entry costs one ``du -sk`` bounded by what is left before the deadline shared
by the whole run. A size is cached in ``<cache_dir>/<name>`` keyed by inode +
mtime, because an incident tree is frozen once written.

Exit codes:
  0  every row was emitted
  7  every row was emitted, but the size cache could not be read or written
     (each failure is named on stderr); the sizes on stdout are still measured
  2  usage error
Any other status (a crash) means stdout is NOT a complete listing: the caller
must treat the pool as unmeasured, never as empty.
"""
from __future__ import annotations

import fcntl
import os
import signal
import subprocess
import sys
import time

CACHE_DEGRADED_EXIT = 7
REAP_BUSY_EXIT = 75


def _warn(pool: str, message: str) -> None:
    sys.stderr.write(f"gc-stale-incidents: pool {pool}: {message}\n")


def bounded_du(path: str, deadline: float, budget: float) -> tuple[int | None, str]:
    """``du -sk`` of *path* within the time left; ``(None, why)`` when unproven."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None, f"the measure budget of {budget:g}s was already spent"
    child = subprocess.Popen(["du", "-sk", path], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, start_new_session=True)
    try:
        out, err = child.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.communicate()
        return None, f"du -sk did not finish within the measure budget of {budget:g}s"
    fields = out.split()
    if child.returncode != 0 or not fields or not fields[0].isdigit():
        return None, f"du -sk exited {child.returncode}: {' '.join(err.split())[:300]}"
    return int(fields[0]), ""


def read_cache(cache_file: str, key: str) -> int | None:
    """The cached kb for *key*; ``None`` when absent or recorded for another key."""
    try:
        with open(cache_file, encoding="utf-8") as handle:
            cached_key, _, cached_kb = handle.read().strip().rpartition(" ")
    except FileNotFoundError:
        return None
    return int(cached_kb) if cached_key == key and cached_kb.isdigit() else None


def write_cache(cache_file: str, key: str, kb: int) -> None:
    """Record *kb* for *key* atomically."""
    os.makedirs(os.path.dirname(cache_file), exist_ok=True)
    tmp = f"{cache_file}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(f"{key} {kb}\n")
    os.replace(tmp, cache_file)


def sweep_stale(cache_dir: str, live: set[str]) -> None:
    """Drop cache files of entries that left the pool."""
    for stale in os.listdir(cache_dir):
        if stale not in live:
            os.unlink(os.path.join(cache_dir, stale))


def size_entry(pool: str, cache_dir: str, row: tuple[str, str, str], deadline: float,
               budget: float) -> tuple[int | None, bool]:
    """``(kb or None, cache_ok)`` for one entry; every shortfall is named on stderr."""
    mtime, ident, name = row
    key, cache_file, cache_ok = f"{ident} {mtime}", os.path.join(cache_dir, name), True
    try:
        cached = read_cache(cache_file, key)
    except OSError as exc:
        _warn(pool, f"entry {name}: size cache {cache_file} is unreadable ({exc}); measuring again")
        cached, cache_ok = None, False
    if cached is not None:
        return cached, True
    kb, why = bounded_du(os.path.join(pool, name), deadline, budget)
    if kb is None:
        _warn(pool, f"entry {name} NOT MEASURED: {why}")
        return None, cache_ok
    try:
        write_cache(cache_file, key, kb)
    except OSError as exc:
        _warn(pool, f"entry {name}: measured {kb} kB but the size cache {cache_file} was not written ({exc})")
        cache_ok = False
    return kb, cache_ok


def measure_one(path: str, budget: float, deadline: float) -> int:
    """Print the kb of *path* from one ``du -sk`` bounded by the run's shared *deadline*.

    1 when the size is not proven (timed out, ``du`` failed, budget spent), the
    reason and *path* on stderr: the caller never reads a timeout as a size.
    """
    kb, why = bounded_du(path, deadline, budget)
    if kb is None:
        sys.stderr.write(f"{path} NOT MEASURED: {why}\n")
        return 1
    sys.stdout.write(f"{kb}\n")
    return 0


def reap_tombstone(path: str) -> int:
    """``rm -rf`` *path* while holding an exclusive flock on it.

    0 = gone; ``REAP_BUSY_EXIT`` = a live process holds the flock (it is
    removing the tree); 1 = ``rm`` failed. The kernel releases the flock when
    its holder dies, so ownership never depends on a pid that can be recycled.
    """
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return 0
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return REAP_BUSY_EXIT
        done = subprocess.run(["rm", "-rf", "--", path], capture_output=True, text=True, check=False)
        if done.returncode != 0:
            sys.stderr.write(f"rm -rf exited {done.returncode}: {' '.join(done.stderr.split())[:300]}\n")
            return 1
        return 0
    finally:
        os.close(fd)


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[1] == "--reap":
        return reap_tombstone(argv[2])
    if len(argv) != 5:
        sys.stderr.write("usage: gc_incidents_measure.py <pool> <cache_dir> <budget_seconds> <deadline>"
                         " | --reap <tombstone> | --du-one <path> <budget_seconds> <deadline>\n")
        return 2
    budget, deadline = float(argv[3]), float(argv[4])
    if argv[1] == "--du-one":
        return measure_one(argv[2], budget, deadline)
    pool, cache_dir, cache_ok, live = argv[1], argv[2], True, set()
    for line in sys.stdin:
        if not line.strip():
            continue
        mtime, ident, name = line.rstrip("\n").split("\t", 2)
        live.add(name)
        kb, entry_cache_ok = size_entry(pool, cache_dir, (mtime, ident, name), deadline, budget)
        cache_ok = cache_ok and entry_cache_ok
        sys.stdout.write(f"{mtime}\t{ident}\t{'?' if kb is None else kb}\t{name}\n")
    sys.stdout.flush()
    try:
        if os.path.isdir(cache_dir):
            sweep_stale(cache_dir, live)
    except OSError as exc:
        _warn(pool, f"size cache {cache_dir} could not be swept ({exc})")
        cache_ok = False
    return 0 if cache_ok else CACHE_DEGRADED_EXIT


if __name__ == "__main__":
    sys.exit(main(sys.argv))
