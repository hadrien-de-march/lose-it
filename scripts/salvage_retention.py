#!/usr/bin/env python3
"""Age the worktree salvage stores: compress after 24 h, expire only what is provably redundant (hstack#6066).

Ported from the reference consumer's salvage retention (OPERATOR ORDER 2026-12-08: disk cleaning and archiving
are automated, after a hand gzip of 6.5 GiB of preserved patches). Run every tick by
scripts/host-disk-reclaim-tick.sh (its ``retention`` step); the operator's doc is .claude/commands/clean-disk.md
"Salvage stores".

    salvage_retention.py --incidents-pool <pool>/.incidents ... --salvage-root <root>
        --repo-root <checkout> [--apply] [--max-seconds 300] [--lock-file F]

The stores, their entries and what each records: scripts/salvage_retention_entries.py. For every entry:

1. COMPRESS (newest file older than ``--compress-after-hours``, 24): when its declared payload files (patches, the
   untracked tar and lists; never a record another tool reads, never an archive) hold at least ``--min-entry-mib``
   (50) uncompressed, each payload file of ``--min-file-mib`` (1) or more that shares no block with a clone is
   gzip'd in place, losslessly (scripts/salvage_retention_compress.py). A file a process holds open is skipped.
2. EXPIRE (newest file older than ``--expire-after-days``, 7): the entry is removed only when it is provably
   redundant (scripts/salvage_retention_expire.py: no uncommitted payload, and its head on origin/main or the head of
   a MERGED/CLOSED PR) and no process holds any of its files. It is renamed into its store's one trash in one step
   (salvage_retention_entries.trash_of: never inside an entry or a mirror, never through a symlink), then removed
   there, so a kill never leaves a half-removed entry at its path.
3. A whole-worktree ``mirror`` is reported, never touched (its owner is the incidents TTL reaper,
   scripts/gc-stale-incidents.sh), and an entry whose provenance cannot be read is KEPT and named.

A dry run (no ``--apply``) changes nothing and reports what it would do. The bytes are PRIVATE bytes (what no clone
shares, scripts/worktree_private_size.py), measured, never assumed: a size that cannot be read is never counted as
reclaimed. Output: one JSON line. Exit: 0 done (``complete`` false when ``--max-seconds`` stopped it: the rest waits
for the next tick); 2 bad arguments; 3 a failed look (a store or entry that cannot be read, an lsof that could not
answer, a failed compress or removal), named under ``problems``; 75 another ``--apply`` holds the lock.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import salvage_retention_compress as comp
import salvage_retention_entries as ent
import salvage_retention_expire as exp
import worktree_private_size as wps

MIB, GIB = 1 << 20, 1 << 30
# UNVALIDATED: gzip was assumed to manage 20 MiB/s; a file that would not finish before the bound is not started. The
# smallest candidate goes first, so a big file never starves its siblings; one no run could finish is a problem.
GZIP_BYTES_PER_SECOND = 20 * MIB
NAMED_MAX = 20  # entries named per list in the JSON


@dataclass
class Store:
    path: Path
    kind: str
    entries: int = 0
    absent: bool = False
    compressed_files: int = 0
    compressed_bytes_in: int = 0
    freed_by_compress: int = 0
    expired: int = 0
    expired_private_bytes: int = 0
    kept: dict[str, int] = field(default_factory=dict)
    kept_unprovable: list[dict[str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def keep(self, why: str) -> None:
        self.kept[why] = self.kept.get(why, 0) + 1

    def as_json(self) -> dict[str, object]:
        return {"store": str(self.path), "kind": self.kind, "absent": self.absent, "entries": self.entries,
                "compressed_files": self.compressed_files, "compressed_gib_in": _gib(self.compressed_bytes_in),
                "compressed_gib_freed": _gib(self.freed_by_compress), "expired": self.expired,
                "expired_gib": _gib(self.expired_private_bytes), "kept": dict(sorted(self.kept.items())),
                "kept_unprovable": self.kept_unprovable[:NAMED_MAX], "problems": self.problems[:NAMED_MAX]}


@dataclass
class Run:
    args: argparse.Namespace
    deadline: float
    prover: exp.Prover
    now: float = field(default_factory=time.time)
    not_reached: list[str] = field(default_factory=list)

    def left(self) -> float:
        return self.deadline - time.monotonic()


def _gib(n: int) -> float:
    return round(n / GIB, 3)


def _private_of(path: Path) -> tuple[int | None, int]:
    """(private bytes or None when unread, allocated bytes) of one payload file."""
    return wps.file_private_bytes(str(path)), path.lstat().st_blocks * 512


def _candidates(entry: ent.Entry, run: Run) -> list[ent.FileInfo]:
    files = [f for f in entry.files if f.name in ent.PAYLOAD.get(entry.kind, ()) and f.regular and f.nlink == 1]
    # the entry-size threshold gates only the first compression: once a tick has recorded one, a sibling that was
    # open then (so the eligible total fell under the threshold) still gets gzip'd on a later tick (hstack#6201)
    if not entry.has(ent.NOTE) and sum(f.size for f in files) < run.args.min_entry_mib * MIB:
        return []
    return [f for f in files if f.size >= run.args.min_file_mib * MIB]


def _private_if_allowed(src: Path, run: Run, store: Store) -> int | None:
    """The private bytes of ``src``; None, counted or named, for a file the step leaves alone whatever its size."""
    private, allocated = _private_of(src)
    if private is None:
        store.problems.append(f"{src}: its private size cannot be read; not compressed")
    elif private < allocated:
        store.keep("payload_shares_clone_blocks")
    elif comp.held_open(src, run.args.lsof, run.left):
        store.keep("payload_open")
    else:
        return private
    return None


def _compress_one(entry: ent.Entry, info: ent.FileInfo, run: Run, store: Store) -> None:
    """Gzip one payload; only one that may be touched can be "too large for any run", which fails every tick."""
    src = entry.path / info.name
    private = _private_if_allowed(src, run, store)
    if private is None or not _fits(entry, info, run, store):
        return
    if comp.verified_restore_pair(src, repair_note=run.args.apply, seconds_left=run.left):
        store.keep("restored_payload")
        return
    if run.args.apply:
        done = comp.compress(src, run.args.lsof, seconds_left=run.left)
        store.freed_by_compress += max(0, private - done.bytes_out)
    store.compressed_files += 1
    store.compressed_bytes_in += info.size


def _fits(entry: ent.Entry, info: ent.FileInfo, run: Run, store: Store) -> bool:
    """Whether this run has the time to gzip ``info``; a file no run could finish is a problem, named every tick."""
    need = info.size / GZIP_BYTES_PER_SECOND
    if need > run.args.budget_ceiling_seconds:
        store.problems.append(
            f"{entry.path / info.name}: deferred: too large for any run's budget ({info.size} bytes need ~{need:.0f}s "
            f"at the estimated {GZIP_BYTES_PER_SECOND // MIB} MiB/s, the budget is {run.args.budget_ceiling_seconds:g}s);"
            " gzip it by hand (`gzip -k`, check, then remove the original) or raise --budget-ceiling-seconds"
            " (in .hstack.yaml: host_disk.salvage_retention.max_seconds)")
        return False
    if run.left() < need:
        run.not_reached.append(f"{entry.path / info.name} (deferred: too large for this run's budget left)")
        return False
    return True


def compress_entry(entry: ent.Entry, run: Run, store: Store) -> None:
    for info in sorted(_candidates(entry, run), key=lambda f: (f.size, f.name)):
        try:
            _compress_one(entry, info, run, store)
        except comp.DeadlineReachedError as exc:  # not a failure: the file waits for the next tick, original kept
            run.not_reached.append(str(exc))
            return
        except (comp.LookFailedError, wps.SizeError) as exc:
            store.problems.append(str(exc))


def _private_bytes(entry: Path) -> int | str:
    """The entry's private bytes, or why they cannot be measured (never 0 for an unread entry)."""
    try:
        measured = wps.measure(str(entry))
    except wps.SizeError as exc:
        return f"its size cannot be measured: {exc}"
    if measured.unreadable or measured.first_failure:
        return f"its size is an upper bound, not private bytes: {measured.first_failure or measured.unreadable}"
    return measured.kib * 1024


def _remove(entry: ent.Entry, store: Store) -> bool:
    """Rename the entry into its store's one trash (one step), then remove it there; False with a problem named."""
    again = ent.read_entry(entry.path, entry.kind)
    if (again.files, again.subdirs) != (entry.files, entry.subdirs):
        store.problems.append(f"{entry.path} changed while it was judged; kept")
        return False
    ent.remove_into_trash(entry.path, ent.trash_of(store.path, store.kind))
    return True


def expire_entry(entry: ent.Entry, run: Run, store: Store) -> None:
    if ent.keep_marker(entry):  # added while this tick judged the entry: the fresh snapshot decides
        store.keep("keep_marker")
        return
    if entry.subdirs:  # entries are flat: what a directory in one holds was never judged
        store.keep("unprovable")
        store.kept_unprovable.append({"entry": str(entry.path), "why": f"holds directories {list(entry.subdirs[:3])}"})
        return
    verdict = exp.judge(run.prover, ent.provenance(entry, run.args.repo_root))
    if verdict.state == exp.UNPROVABLE:
        store.keep("unprovable")
        store.kept_unprovable.append({"entry": str(entry.path), "why": verdict.why})
        return
    if verdict.state == exp.HELD:
        store.keep("work_held_only_here")
        return
    if comp.open_by([entry.path / f.name for f in entry.files], run.args.lsof, seconds=run.left()):
        store.keep("open")
        return
    size = _private_bytes(entry.path)
    if isinstance(size, str):
        store.problems.append(f"{entry.path}: {size}; kept")
        return
    if run.args.apply and not _remove(entry, store):
        return
    store.expired += 1
    store.expired_private_bytes += size


def _age_gate(entry: ent.Entry, run: Run, store: Store) -> float | None:
    """The entry's age in seconds, or None when it is kept now (named)."""
    marker = ent.keep_marker(entry)
    if marker:
        store.keep("keep_marker")
        return None
    newest = entry.newest_mtime()
    if newest is None and not any(entry.path.iterdir()):
        store.keep("empty_dir")  # holds nothing: no work to lose, no byte to free
        return None
    if newest is None:
        store.keep("unprovable")
        store.kept_unprovable.append({"entry": str(entry.path), "why": "the entry holds no file"})
        return None
    age = run.now - newest
    if age < run.args.compress_after_hours * 3600:
        store.keep("young")
        return None
    return age


def handle_entry(path: Path, kind: str, run: Run, store: Store) -> None:
    store.entries += 1
    if kind in (ent.MIRROR, ent.UNKNOWN):
        store.keep(kind)
        if kind == ent.UNKNOWN:
            store.kept_unprovable.append({"entry": str(path), "why": "neither a salvage, a preserve nor a mirror"})
        return
    entry = ent.read_entry(path, kind)
    if run.args.apply:
        comp.remove_dead_temps(path)
    age = _age_gate(entry, run, store)
    if age is None:
        return
    compress_entry(entry, run, store)
    if age < run.args.expire_after_days * 86400:
        store.keep("under_expire_age")
        return
    expire_entry(ent.read_entry(path, kind), run, store)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _walkable(store: Store) -> bool:
    """False for a missing store (absent) and for a wrong-type or unstat-able one (a problem, never empty)."""
    try:
        problem = ent.walk_problem(store.path)
    except FileNotFoundError:
        store.absent = True
        return False
    if problem:
        store.problems.append(problem)
    return problem is None


def run_store(store: Store, run: Run) -> None:
    if not _walkable(store):
        return
    if run.args.apply:
        try:  # the store's one trash only (salvage_retention_entries.trash_of), never searched for
            store.problems.extend(ent.empty_trash(ent.trash_of(store.path, store.kind), _alive))
        except OSError as exc:
            store.problems.append(str(exc))
    try:
        pairs = ent.entry_paths(store.path, store.kind)
    except OSError as exc:
        store.problems.append(f"{store.path} cannot be listed: {exc}")
        return
    for path, kind in pairs:
        if run.left() <= 0:
            run.not_reached.append(str(path))
            continue
        try:
            handle_entry(path, kind, run, store)
        except subprocess.TimeoutExpired as exc:
            store.problems.append(f"{path}: {exc}")
            if run.left() <= 0:
                run.not_reached.append(str(path))
        except (OSError, comp.LookFailedError) as exc:
            store.problems.append(f"{path}: {exc}")


def parse(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--incidents-pool", action="append", default=[], type=Path, help="a worktree pool's .incidents")
    p.add_argument("--salvage-root", type=Path, help="the SALVAGE-REMOVE salvage root (gc_worktree_salvage.sh)")
    p.add_argument("--repo-root", type=Path, help="the checkout the salvage-remove sweep ran for")
    p.add_argument("--apply", action="store_true", help="act; without it nothing changes")
    p.add_argument("--max-seconds", type=float, default=300.0, help="this run's bound")
    p.add_argument("--budget-ceiling-seconds", type=float, help="the most any run is given (default --max-seconds): "
                   "a file that could not be gzip'd within it is named as a problem every tick")
    p.add_argument("--compress-after-hours", type=float, default=24.0)
    p.add_argument("--expire-after-days", type=float, default=7.0)
    p.add_argument("--min-entry-mib", type=float, default=50.0)
    p.add_argument("--min-file-mib", type=float, default=1.0)
    p.add_argument("--lock-file", type=Path, help="default: .salvage-retention.lock beside the salvage root")
    p.add_argument("--gh", default="gh")
    p.add_argument("--git", default="git")
    p.add_argument("--lsof", default="lsof")
    args = p.parse_args(argv)
    if not args.incidents_pool and args.salvage_root is None:
        p.error("name at least one store: --incidents-pool or --salvage-root")
    if args.max_seconds <= 0 or args.expire_after_days * 24 < args.compress_after_hours:
        p.error("--max-seconds must be > 0 and --expire-after-days must not come before --compress-after-hours")
    if args.budget_ceiling_seconds is None:
        args.budget_ceiling_seconds = args.max_seconds
    return args


def _lock(args: argparse.Namespace) -> int | None:
    """The exclusive apply lock's descriptor; None when another --apply holds it."""
    anchor = args.salvage_root or args.incidents_pool[0]
    path = args.lock_file or anchor.parent / ".salvage-retention.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        print(f"salvage_retention: another --apply holds {path}; nothing was changed", file=sys.stderr)
        return None
    return fd


def _unique(stores: list[Store]) -> list[Store]:
    """One Store per directory: two spellings of one folder (a case-insensitive volume, a symlinked root) are one."""
    seen: set[tuple[int, int]] = set()
    out = []
    for store in stores:
        try:
            st = store.path.stat()
        except OSError:
            out.append(store)  # absent: reported as such
            continue
        if (st.st_dev, st.st_ino) not in seen:
            seen.add((st.st_dev, st.st_ino))
            out.append(store)
    return out


def main(argv: list[str] | None = None) -> int:
    args = parse(sys.argv[1:] if argv is None else argv)
    lock = _lock(args) if args.apply else None
    if args.apply and lock is None:
        return 75
    try:
        return _run(args)
    finally:
        if lock is not None:
            os.close(lock)  # releases the flock


def _run(args: argparse.Namespace) -> int:
    prover = exp.Prover(gh=args.gh, git=args.git)
    run = Run(args, time.monotonic() + args.max_seconds, prover)
    prover.seconds_left = run.left
    stores = _unique([Store(pool, ent.INCIDENTS_STORE) for pool in args.incidents_pool]
                     + ([Store(args.salvage_root, ent.SALVAGE)] if args.salvage_root else []))
    for store in stores:
        run_store(store, run)
    for store in stores:
        for problem in store.problems:
            print(f"salvage_retention: {problem}", file=sys.stderr)
    problems = sum(len(s.problems) for s in stores)
    print(json.dumps({"applied": args.apply, "complete": not run.not_reached, "max_seconds": args.max_seconds,
                      "not_reached": run.not_reached[:NAMED_MAX], "problems": problems,
                      "stores": [s.as_json() for s in stores]}, separators=(",", ":")))
    return 3 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
