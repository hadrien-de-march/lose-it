"""The per-tree size cache of the disk measure (``actor_resources_disk.py``), so a loaded host still reads complete.

Under load the bounded walk reaches only a few of the host's trees before ``--disk-seconds`` (12 of about 260 on
2026-12-07), so every hourly reading was ``partial`` and the board graded a complete one hours old. The cache keeps,
per tree path, its private size, when it was measured (epoch seconds) and the tree's change marker: the
modification times of the tree's top directory, its ``.git`` entry, and the git ``index`` and ``HEAD`` that entry
leads to. A tree whose marker is unchanged and whose size is younger than ``max_age`` (``actor_resources.disk_cache``,
6 h by default) is reused without a walk. The other trees are walked never-measured first, then oldest measure
first, until the deadline, so successive measures rotate through the host. The time the deadline leaves after those
walks refreshes, oldest first, the valid sizes at least ``REFRESH_AGE_FRACTION`` of the max age old: an hour with time
to spare moves their expiry forward, so a run of overloaded hours that walk only a few trees still reads complete.
A cached size is judged when its answer is collected, never at the start of the run: it must still be younger than
the max age, and the change marker of its tree, read again, must still match.

A reading is complete when every tree has a size younger than ``max_age``, from this walk or the cache; it is
partial only when some tree has none, and the count says how many. A tree gone from disk leaves the cache. The file
holds only paths, sizes and times, and is replaced atomically (a temporary file in its directory, then a rename).

The tallies of those sizes live here too: ``DiskUsage`` (one actor's trees), ``off_volume`` (the trees on another
volume than the host's free space) and ``disk_used`` (the host's sum).
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from actor_resources_config import DiskCache

SCHEMA = 1
#: A valid cached size at least this fraction of the max age old is refreshed in the spare time of the deadline.
REFRESH_AGE_FRACTION = 0.5
#: The answer of a tree whose change marker moved after the start of the run and that no walk measured.
CHANGED_DURING_MEASURE = "null:the tree changed during the measure; its cached size is stale"
#: How a reused size reads in place of a walk's answer: ``cached:<bytes>:<age seconds>``.
CACHED = "cached:"
GIB = 1024 ** 3


@dataclass
class DiskUsage:
    trees: int = 0
    measured: int = 0
    private_bytes: int = 0
    reasons: list[str] = field(default_factory=list)
    #: Why the trees were never listed (the measure's total ran out first): the cell is UNMEASURED, never a 0.
    unlisted: str = ""
    #: Of ``measured``, the trees whose size came from the cache, and the age in seconds of the oldest one used.
    cached: int = 0
    oldest_cached_seconds: float = 0.0
    #: The part of this tally on another volume than the host's free space (``off_volume``); None when there is none.
    away: DiskUsage | None = None

    def cache_fields(self) -> dict[str, object]:
        """The cell's cache keys, present only when the cache stood for a tree (older lines keep their shape)."""
        if not self.cached:
            return {}
        return {"trees_cached": self.cached, "cache_oldest_age_seconds": round(self.oldest_cached_seconds)}

    def away_fields(self) -> dict[str, object]:
        """The cell's ``other_volumes`` key, present only when a tree sits on another volume than the free space."""
        if self.away is None or not self.away.trees:
            return {}
        return {"other_volumes": {"trees": self.away.trees, "trees_measured": self.away.measured,
                                  "private_bytes": self.away.private_bytes}}

    def status(self) -> str:
        if self.unlisted:
            return "unmeasured"
        if self.trees == 0:
            return "none"
        return "measured" if self.measured == self.trees else ("partial" if self.measured else "unmeasured")


def off_volume(paths: Iterable[str], home: Path) -> frozenset[str]:
    """The ``paths`` on another volume than ``home``, the one whose free space the host totals read. A path
    that is gone is left out: its walk says so too. One that is there and whose volume cannot be read raises, naming
    it and the cause: counted at home or nowhere, it would make the room look known. Two APFS volumes of one
    container share their free space and still count as two: the room is then a little low."""
    volume, found = os.stat(home).st_dev, set()
    for path in paths:
        try:
            if os.stat(path).st_dev != volume:
                found.add(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise OSError(f"cannot read the volume of the tree {path}: {exc}") from exc
    return frozenset(found)


def disk_used(rows: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """The private GiB of every measured tree on the volume whose ``free`` the totals give, with the completeness of
    that sum: ``measured`` (every tree found there was measured), ``partial`` (a lower bound) or ``unmeasured``
    (``used`` is null: none was). The trees on other volumes are summed apart, under ``other_volumes``: deleting one
    adds nothing to that free space, so a disk room must not count it."""
    cells = [cell for row in rows if isinstance(cell := row["disk"], dict)]
    away = [part for cell in cells if isinstance(part := cell.get("other_volumes"), dict)]
    others = {key: sum(int(str(part[key])) for part in away) for key in ("trees", "trees_measured", "private_bytes")}
    sized = [cell for cell in cells if cell["private_bytes"] is not None]
    found = sum(int(str(cell["trees"])) for cell in cells) - others["trees"]
    measured = sum(int(str(cell["trees_measured"])) for cell in sized) - others["trees_measured"]
    status = "measured" if measured >= found else ("partial" if measured else "unmeasured")
    total = sum(int(str(cell["private_bytes"])) for cell in sized) - others["private_bytes"]  # bytes, not rounded GiB
    used = {"measured": round(total / GIB, 1), "partial": (total * 10 // GIB) / 10}.get(status)  # a bound: floored
    return {"used": used, "used_bytes": None if used is None else total, "status": status, "trees": found,
            "trees_measured": measured, **({"other_volumes": others} if away else {})}


@dataclass(frozen=True)
class Entry:
    private_bytes: int
    measured_at: float
    marker: str


def _mtime(path: Path) -> str:
    try:
        return str(path.lstat().st_mtime_ns)
    except FileNotFoundError:
        return "-"


def _gitdir(top: Path) -> Path | None:
    """The git directory of ``top``: its ``.git`` directory, or the one a worktree's ``.git`` file points to."""
    git = top / ".git"
    if git.is_dir():
        return git
    if not git.is_file():
        return None
    first = git.read_text(encoding="utf-8", errors="replace")[:4096].splitlines()[:1]
    if not first or not first[0].startswith("gitdir:"):
        return None
    target = Path(first[0].removeprefix("gitdir:").strip())
    return target if target.is_absolute() else top / target


def change_marker(path: str) -> str | None:
    """The tree's change marker, or None when it cannot be read (such a tree is always walked)."""
    top = Path(path)
    try:
        gitdir = _gitdir(top)
        parts = [_mtime(top), _mtime(top / ".git")]
        if gitdir is not None:
            parts += [_mtime(gitdir / "index"), _mtime(gitdir / "HEAD")]
    except OSError:
        return None
    return ":".join(parts)


def _entry(raw: object) -> Entry | None:
    if not isinstance(raw, dict):
        return None
    size, when, marker = raw.get("private_bytes"), raw.get("measured_at"), raw.get("marker")
    if type(size) is not int or size < 0 or not isinstance(when, int | float) or isinstance(when, bool):
        return None
    return Entry(size, float(when), marker) if isinstance(marker, str) else None


def load(path: Path) -> dict[str, Entry]:
    """The cached entries; a missing file is an empty cache. An unreadable or malformed one is discarded LOUDLY
    (stderr, which the hourly recorder logs) and rebuilt by this measure: it costs walks, never a wrong size."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        print(f"actor_resources: disk cache {path} unreadable ({exc}); it is rebuilt, every tree walked",
              file=sys.stderr)
        return {}
    trees = document.get("trees") if isinstance(document, dict) and document.get("schema") == SCHEMA else None
    if not isinstance(trees, dict):
        print(f"actor_resources: disk cache {path} has no schema {SCHEMA} `trees` map; it is rebuilt",
              file=sys.stderr)
        return {}
    entries: dict[str, Entry] = {}
    for tree, raw in trees.items():
        entry = _entry(raw)
        if entry is None:  # one bad entry discards the whole file: a subset is never kept silently (#5927)
            print(f"actor_resources: disk cache {path} has an invalid entry for {tree!r}: {raw!r:.200}; it is rebuilt",
                  file=sys.stderr)
            return {}
        entries[str(tree)] = entry
    return entries


def save(path: Path, entries: dict[str, Entry]) -> None:
    """Write ``entries`` atomically, dropping every tree no longer on disk."""
    kept = {tree: {"private_bytes": entry.private_bytes, "measured_at": entry.measured_at, "marker": entry.marker}
            for tree, entry in sorted(entries.items()) if os.path.lexists(tree)}
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"schema": SCHEMA, "trees": kept}, stream, indent=0)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


class TreeCache:
    """One measure's view of the cache: which trees to walk, in what order, and the answers that stand for the
    rest. ``wall`` is the epoch clock (``time.time``), injected by tests."""

    def __init__(self, config: DiskCache, wall: Callable[[], float] = time.time) -> None:
        self.config = config
        self.wall = wall
        self.now = wall()
        self.entries = load(config.path)
        self.markers: dict[str, str | None] = {}

    def valid(self, path: str, at: float | None = None) -> Entry | None:
        """The cached entry of ``path`` when its marker is unchanged and it is younger than ``max_age`` at ``at``
        (the start of the run by default)."""
        entry, marker = self.entries.get(path), self.markers.get(path)
        if entry is None or marker is None or entry.marker != marker:
            return None
        age = (self.now if at is None else at) - entry.measured_at
        return entry if 0 <= age < self.config.max_age_seconds else None

    def to_walk(self, paths: Sequence[str]) -> list[str]:
        """The trees with no valid cached size, never-measured first, then oldest measure first; equal ones keep
        the given (round-robin) order. Every tree's marker is read here, before any walk."""
        self.markers = {path: change_marker(path) for path in paths}
        stale = [path for path in paths if self.valid(path) is None]
        return sorted(stale, key=lambda path: self.entries[path].measured_at if path in self.entries else -1.0)

    def to_refresh(self, paths: Sequence[str]) -> list[str]:
        """The trees with a valid cached size at least ``REFRESH_AGE_FRACTION`` of the max age old, oldest first.
        They are walked only in the time the deadline leaves, and their valid size stands when no walk answers.
        Call it after ``to_walk``, which reads the markers."""
        due = self.now - REFRESH_AGE_FRACTION * self.config.max_age_seconds
        aged = [path for path in paths if (entry := self.valid(path)) is not None and entry.measured_at <= due]
        return sorted(aged, key=lambda path: self.entries[path].measured_at)

    def answer(self, path: str, walked: str | None) -> str:
        """The answer that stands for ``path``: a walk's size (cached for next time), else a valid cached size as
        ``cached:<bytes>:<age>``, else the walk's own failure. A tree found gone leaves the cache."""
        if walked is not None and walked.isdigit():
            marker = self.markers.get(path)
            if marker is not None:
                self.entries[path] = Entry(int(walked), self.now, marker)
            return walked
        if walked == "absent":
            self.entries.pop(path, None)
            return walked
        now = self.wall()  # judged now, not at the start of the run: the walks before this answer took time (#5927)
        entry = self.valid(path, now)
        if entry is None:
            if walked is not None and walked.startswith("null:") and self.valid(path) is not None:  # #5970
                print(f"actor_resources: disk cache {self.config.path}: refresh failed for {path!r}: {walked}; "
                      "the cached size is no longer valid at collection time", file=sys.stderr)
            return walked if walked is not None else f"null:no cached size younger than the {self._hours()} max age"
        if (marker := change_marker(path)) != entry.marker:  # it changed while the other trees were walked (#5927)
            print(f"actor_resources: disk cache {self.config.path}: {path!r} changed during the measure (marker "
                  f"{entry.marker} -> {marker}); its cached size is not used", file=sys.stderr)
            return walked if walked is not None else CHANGED_DURING_MEASURE
        age = now - entry.measured_at
        if walked is not None:  # a spare-time refresh failed: the valid size stands, and the failure is said (#5969)
            print(f"actor_resources: disk cache {self.config.path}: refresh failed for {path!r}: {walked}; "
                  f"retaining the cached size ({age:.0f} seconds old)", file=sys.stderr)
        return f"{CACHED}{entry.private_bytes}:{age:.0f}"

    def _hours(self) -> str:
        return f"{self.config.max_age_seconds / 3600:g} h"

    def save(self) -> None:
        save(self.config.path, self.entries)
