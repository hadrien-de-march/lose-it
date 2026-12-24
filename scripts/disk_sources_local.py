"""One census of a LOCAL volume for ``disk_sources.py``: every source that fills it, in PRIVATE bytes, under a budget.

The volume is partitioned by the catalogue's ``splits`` (``disk_sources_config``): each child directory of a split is
one source, the files directly in a split are its ``(top files)`` source, and a child on another device (a mount
point) is not this volume's. So the sources cover the whole volume once, and what they do not explain is the
reconciliation's residual, never a silent gap.

- A source is walked by ``disk_private_size.walk`` (private bytes, what no clone shares; a hard-linked file owns 0),
  bounded by its own deadline. A walk past its bound is recorded ``{gib: null, reason: "walk bound ..."}`` and its bound
  is multiplied by 4 at the next census, up to ``--max-walk-seconds``: a slow tree is reached in a few passes instead
  of starving the others. A source measured before keeps that reading (carried, its own ``as_of``) when a later walk
  fails, and its next bound is 4 times the seconds its last walk took.
- A split is entered only through its parent split, and only when ``lstat`` finds a directory on the sampled device:
  a split under a link, a mount point or an absent directory yields no source, so no tree is counted twice under an
  alias and no other volume's files count as this one's. Discovery and the top-files read check the deadline between
  entries and at the end of the listing: a split whose listing passed the census budget reads ``incomplete``, naming
  it (hstack#5768, hstack#5881). The sources the previous census had under a split whose listing was cut or failed
  stay sources of this one (:func:`_unlisted`), so their last readings and attempts are carried, never lost.
- The order is: never attempted, then failed, the oldest attempt first (``attempted_at``), then the oldest attempt
  of a measured one; within a tie, top files first (one directory read each), so a top-files retry that spent the
  last census never starves a tree never attempted (hstack#5881). The census stops walking at
  ``--budget-seconds``; a source not reached CARRIES its last reading (same ``as_of``) or reads ``null: not reached``.
- A walk that could not read some entries is a LOWER bound (``lower_bound``, its ``reason`` naming the paths): never
  stamped ``as_of``, so no rate is fitted to it, and a source measured exactly before carries that reading instead.
- The process lowers its own CPU and disk priority first (:func:`lower_priority`): the host's real work comes first.
"""

from __future__ import annotations

import ctypes
import math
import os
import plistlib
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from xml.parsers.expat import ExpatError

import disk_private_size as dps
import disk_sources_config as config
import disk_sources_history as history

GIB: Final = 1024**3
BOUND_GROWTH: Final = 4.0  # 20 s -> 80 s -> 320 s reaches a multi-million-file tree in three passes.
NOT_REACHED: Final = "not reached before the census budget"
NICE_STEP: Final = 10
IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE = 0, 0, 3  # sys/resource.h
Reading = dict[str, Any]
Clock = Callable[[], float]


@dataclass(frozen=True)
class Candidate:
    name: str  # The display path.
    real: str
    kind: str  # "walk", "top_files" or "unreadable" (note says why).
    note: str = ""


@dataclass(frozen=True)
class Budget:
    walk_s: float
    max_walk_s: float
    total_s: float


def lower_priority() -> dict[str, object]:
    """Lower this process's CPU (nice) and, on macOS, disk I/O (throttle) priority; say what took effect."""
    out: dict[str, object] = {"nice": os.nice(NICE_STEP)}
    libc = ctypes.CDLL(None, use_errno=True)
    if not hasattr(libc, "setiopolicy_np"):
        out["io_policy"] = f"unchanged: no setiopolicy_np on {sys.platform}"
        return out
    fn = libc.setiopolicy_np
    fn.argtypes, fn.restype = [ctypes.c_int, ctypes.c_int, ctypes.c_int], ctypes.c_int
    failed = fn(IOPOL_TYPE_DISK, IOPOL_SCOPE_PROCESS, IOPOL_THROTTLE) != 0
    out["io_policy"] = f"unchanged: setiopolicy_np failed: {os.strerror(ctypes.get_errno())}" if failed else "throttle"
    return out


def _is_source(entry: os.DirEntry[str], child: str, host: config.Host, device: int) -> bool:
    if child in host.splits or not entry.is_dir(follow_symlinks=False):
        return False
    return entry.stat(follow_symlinks=False).st_dev == device


def _refused(real: str, device: int) -> str | None:
    """None when ``real`` is a directory on the sampled device (``lstat``: never through a link); else why the split
    yields no source: "" when it is absent, a link, not a directory or on another device (its bytes are measured
    where they lie, or are another volume's), or the ``lstat`` error."""
    try:
        info = os.lstat(real)
    except FileNotFoundError:
        return ""
    except OSError as exc:
        return f"{exc.strerror or exc}"
    return None if stat.S_ISDIR(info.st_mode) and info.st_dev == device else ""


def _children(host: config.Host, split: str, device: int, deadline: float,
              clock: Clock) -> tuple[list[Candidate], Candidate | None]:
    """The child sources of one split, read entry by entry, by name; the second item names a split that could not
    be listed, or whose listing passed the census deadline (only the child directories are kept, never the listing)."""
    real, found, late = host.real(split), [], False
    if clock() >= deadline:  # No listing starts once the census budget is spent; the split is named, never dropped.
        return [], Candidate(host.display(split), real, "incomplete", "its listing did not start: the census budget "
                             "was spent")
    try:
        with os.scandir(real) as entries:
            for entry in entries:
                late = clock() >= deadline
                if late:
                    break
                child = f"{split.rstrip('/')}/{entry.name}"
                if _is_source(entry, child, host, device):
                    found.append(Candidate(host.display(child), entry.path, "walk"))
            late = late or clock() >= deadline  # Sampled at the END of the listing, never after the sort (#5881).
    except OSError as exc:
        return [], Candidate(host.display(split), real, "unreadable", note=f"{exc.strerror or exc}")
    found.sort(key=lambda candidate: candidate.name)
    if late:  # A listing that reached its end past the deadline is incomplete too (#5881).
        note = f"its listing passed the census budget after {len(found)} sources; the rest were not listed"
        return found, Candidate(host.display(split), real, "incomplete", note)
    return found, None


def candidates(host: config.Host, deadline: float = math.inf, clock: Clock = time.monotonic) -> list[Candidate]:
    """Every source of the host's volume, from its splits: the partition the census measures. A split is entered
    only when its parent split was (the catalogue lists every ancestor first) and :func:`_refused` admits it."""
    device = os.stat(host.real("/")).st_dev
    out: list[Candidate] = []
    admitted: set[str] = set()
    for split in host.splits:
        if split != "/" and (os.path.dirname(split) or "/") not in admitted:
            continue  # Under a link, a mount point or an absent split: not this volume's tree to enter.
        real, name = host.real(split), host.display(split)
        refused = _refused(real, device)
        if refused is not None:
            out.extend([Candidate(name, real, "unreadable", note=refused)] if refused else [])
            continue
        admitted.add(split)
        children, failed = _children(host, split, device, deadline, clock)
        if failed is None or failed.kind == "incomplete":
            out.append(Candidate(f"{name.rstrip('/')}/{config.TOP_FILES}", real, "top_files"))
        out.extend(children + ([failed] if failed else []))
    return out


def _unlisted(host: config.Host, found: list[Candidate], last: dict[str, Reading], device: int) -> list[Candidate]:
    """The previous census's sources under a split whose listing was cut or failed, and that it did not list. One that
    ``lstat`` finds gone, a link or on another device is dropped, as a whole listing would have dropped it."""
    failed, listed = {c.name for c in found if c.kind in ("unreadable", "incomplete")}, {c.name for c in found}
    out = []
    for name in last:
        child = config.expand(name, host.home)
        split, leaf = os.path.split(child)
        if name in listed or child in host.splits or host.display(split) not in failed:
            continue
        top = leaf == config.TOP_FILES
        real = host.real(split if top else child)
        if _refused(real, device) != "":
            out.append(Candidate(name, real, "top_files" if top else "walk"))
    return out


def _from_usage(usage: dps.Usage, method: str, seconds: float) -> Reading:
    reason = f"unreadable ({usage.unreadable}): {'; '.join(usage.unreadable_paths[:2])}"
    if usage.files == 0 and usage.unreadable:
        return {"gib": None, "reason": reason}
    reading: Reading = {"gib": round(usage.private_bytes / GIB, 4),
                        "apparent_gib": round(usage.apparent_bytes / GIB, 4), "files": usage.files,
                        "method": method, "walk_s": round(seconds, 1)}
    if usage.unreadable:  # A LOWER bound, short by that many entries: never fresh, never fitted (hstack#5768).
        reading.update(unreadable=usage.unreadable, lower_bound=True, reason=reason,
                       gib=usage.private_bytes * 10_000 // GIB / 10_000,  # rounded DOWN: a bound never overstates
                       private_bytes=usage.private_bytes)
    return reading


exact = history.exact


def measure_walk(candidate: Candidate, bound_s: float, device: int | None, clock: Clock = time.monotonic) -> Reading:
    started = clock()
    try:
        usage = dps.walk(Path(candidate.real), started + bound_s, clock, device)
    except dps.WalkBoundError as exc:
        return {"gib": None, "reason": f"walk bound {bound_s:.0f} s: {exc}", "bound_s": bound_s}
    return _from_usage(usage, "private_walk", clock() - started)


def _top_files_timeout(bound_s: float) -> Reading:
    return {"gib": None, "reason": f"top files bound {bound_s:.0f} s: the listing passed it", "bound_s": bound_s}


def measure_top_files(candidate: Candidate, bound_s: float, clock: Clock = time.monotonic, *,
                      device: int | None = None) -> Reading:
    """The regular files directly in a split, by ONE directory read (no descent), entry by entry: past ``bound_s``
    it stops and reads ``null`` (its bound grows like a walk's), never a partial total; a read that ENDS past it
    (its last file, or the end of the listing) is a timeout too, never a fresh reading. A regular file the reader
    sees on another ``device`` than the sampled one (a Linux file bind mount) is not this volume's, as in the walk."""
    started, usage = clock(), dps.Usage()
    entries = dps.read_dir(candidate.real)
    try:
        for entry in entries:
            if clock() >= started + bound_s:
                return _top_files_timeout(bound_s)
            if dps._foreign(entry, device):
                continue  # Its bytes are another volume's (#5881); an entry with no device ID is counted.
            if entry.objtype == dps.VREG:
                dps._count(usage, candidate.real, entry)  # The walker's own per-file rule (hard links own 0).
    except OSError as exc:
        return {"gib": None, "reason": f"unreadable: {exc.strerror or exc}"}
    finally:
        close = getattr(entries, "close", None)
        if close is not None:
            close()  # The directory descriptor is released at once, even when the bound stopped the read.
    elapsed = clock() - started
    return _top_files_timeout(bound_s) if elapsed >= bound_s else _from_usage(usage, "top_files", elapsed)


def _order(todo: list[Candidate], last: dict[str, Reading]) -> list[Candidate]:
    def key(candidate: Candidate) -> tuple[int, float, int]:
        reading = last.get(candidate.name) or {}
        when = reading.get("attempted_at") or reading.get("as_of")
        why = reading.get("attempt_reason", reading.get("reason"))  # the LAST ATTEMPT's, not a skipped census's
        failed = not exact(reading) or why not in (None, "", NOT_REACHED)  # a size is no proof it succeeded
        rank = 0 if not when else 1 if failed else 2  # Never attempted, then failed, then measured (hstack#5768).
        # Top files only break a tie: a top-files retry never goes before a tree never attempted (#5881).
        return (rank, history.epoch(when) if when else 0.0, 0 if candidate.kind == "top_files" else 1)

    return sorted(todo, key=key)


def _bound(candidate: Candidate, last: dict[str, Reading], budget: Budget) -> float:
    """Its bound grown 4x when it hit it last time, else 4x its last walk seconds, within the budget limits."""
    reading = last.get(candidate.name) or {}
    grown = float(reading.get("bound_s") or reading.get("walk_s") or 0.0) * BOUND_GROWTH
    return min(budget.max_walk_s, max(budget.walk_s, grown))


def _carried(candidate: Candidate, last: dict[str, Reading]) -> Reading:
    """A source this census did not attempt: ``reason`` says so, ``attempt_reason`` keeps how the last attempt went."""
    reading = last.get(candidate.name)
    if reading is None or reading.get("gib") is None:
        kept = {key: reading[key] for key in ("bound_s", "attempted_at", "attempt_reason")
                if reading and key in reading}
        return {"gib": None, "reason": NOT_REACHED, **kept}
    return {**reading, "carried": True, "reason": NOT_REACHED,
            "attempt_reason": reading.get("attempt_reason", reading.get("reason"))}


def _measured(candidate: Candidate, last: dict[str, Reading], bound: float, device: int, clock: Clock) -> Reading:
    """One source's reading; a failed re-walk keeps the previous reading (carried) and remembers the bound it hit."""
    if candidate.kind == "top_files":
        reading = measure_top_files(candidate, bound, clock, device=device)
    else:
        reading = measure_walk(candidate, bound, device, clock)
    previous = last.get(candidate.name) or {}
    if not exact(reading) and exact(previous):  # The exact reading stays, dated, with why this attempt failed.
        return {**previous, "carried": True, **{key: reading[key] for key in ("bound_s", "reason") if key in reading}}
    return reading


def census(host: config.Host, last: dict[str, Reading], budget: Budget, now: str,
           clock: Clock = time.monotonic) -> dict[str, Reading]:
    """One census of the host: {display path: reading}. ``last`` is the previous census's sources."""
    started, out, walks = clock(), {}, []
    device = os.stat(host.real("/")).st_dev
    found = candidates(host, started + budget.total_s, clock)
    for candidate in found + _unlisted(host, found, last, device):
        if candidate.kind in ("unreadable", "incomplete"):
            out[candidate.name] = {"gib": None, "reason": f"{candidate.kind}: {candidate.note}"}
        else:
            walks.append(candidate)
    for candidate in _order(walks, last):
        remaining = started + budget.total_s - clock()
        if remaining <= 0:
            out[candidate.name] = _carried(candidate, last)
            continue
        bound = min(_bound(candidate, last, budget), remaining)  # Never past the census deadline (hstack#5768).
        reading = _measured(candidate, last, bound, device, clock)
        fresh = exact(reading) and not reading.get("carried")
        out[candidate.name] = {**reading, **({"as_of": now} if fresh else {}), "attempted_at": now,
                               "attempt_reason": reading.get("reason")}
    return out


def apfs_used(real_root: str, platform: str = sys.platform) -> dict[str, float] | None:
    """The APFS container of ``real_root`` by ``diskutil apfs list -plist``: its size and free bytes, this volume's own
    used bytes and the other volumes'; None off macOS or when no container holds the volume (the caller uses statvfs).
    A diskutil that fails raises OSError naming the root, the command and its stderr: the host is then unread, never
    a statvfs reading with 0 GiB on the other volumes (hstack#5768)."""
    if platform != "darwin":
        return None
    command = "diskutil apfs list -plist"
    try:
        raw = subprocess.run(["/usr/sbin/diskutil", "apfs", "list", "-plist"], capture_output=True, timeout=30,
                             check=True).stdout
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode(errors="replace").strip()
        raise OSError(f"{real_root}: {command}: {exc}: {detail}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OSError(f"{real_root}: {command}: {exc}") from exc
    containers = _containers(raw, f"{real_root}: {command}")
    device = os.stat(real_root).st_dev
    for container in containers:
        volumes = container.get("Volumes", [])
        mine = [v for v in volumes if _device_of(str(v.get("DeviceIdentifier", ""))) == device]
        if mine:
            used = float(mine[0]["CapacityInUse"])
            others = sum(float(v.get("CapacityInUse", 0)) for v in volumes) - used
            return {"size_gib": container["CapacityCeiling"] / GIB, "used_gib": used / GIB,
                    "other_volumes_gib": others / GIB}
    return None


def _containers(raw: bytes, where: str) -> list[Any]:
    """The ``Containers`` list of a ``diskutil apfs list -plist`` output; output that is not a plist, or has no
    ``Containers`` list, raises OSError naming ``where`` (root and command): never read as an empty list (#5881)."""
    try:
        parsed = plistlib.loads(raw)
    except (ValueError, ExpatError, AttributeError) as exc:  # InvalidFileException is a ValueError; a bad <date>
        # raises AttributeError from inside the parser.
        raise OSError(f"{where}: invalid plist: {exc}") from exc
    containers = parsed.get("Containers") if isinstance(parsed, dict) else None
    if not isinstance(containers, list):
        raise OSError(f"{where}: expected a Containers list, got {containers!r}")
    for index, container in enumerate(containers):
        _check_container(container, f"Containers[{index}]", where)
    return containers


def _check_container(container: object, field: str, where: str) -> None:
    """A container record is a dictionary whose ``Volumes`` is a list of dictionaries, each with a numeric
    ``CapacityInUse`` and a non-empty ``DeviceIdentifier`` (and the container a numeric ``CapacityCeiling`` when it has
    volumes); else OSError naming the field. A missing capacity is never read as 0 (#5881), and every capacity is finite
    and non-negative (#5917)."""
    if not isinstance(container, dict):
        raise OSError(f"{where}: expected {field} to be a dictionary, got {type(container).__name__}")
    volumes = container.get("Volumes")
    if not isinstance(volumes, list):
        raise OSError(f"{where}: expected {field}.Volumes to be a list, got {type(volumes).__name__}")
    if volumes:
        _check_capacity(container.get("CapacityCeiling"), f"{field}.CapacityCeiling", where)
    for index, volume in enumerate(volumes):
        if not isinstance(volume, dict):
            raise OSError(f"{where}: expected {field}.Volumes[{index}] to be a dictionary, got {type(volume).__name__}")
        _check_capacity(volume.get("CapacityInUse"), f"{field}.Volumes[{index}].CapacityInUse", where)
        identifier = volume.get("DeviceIdentifier")
        if not isinstance(identifier, str) or not identifier.strip():  # never read as an unmounted volume (#5917)
            # Only a string or None is shown by repr: a huge plist integer raises ValueError in repr() (#5927).
            actual = repr(identifier) if isinstance(identifier, str | None) else type(identifier).__name__
            raise OSError(f"{where}: expected {field}.Volumes[{index}].DeviceIdentifier to be a non-empty string, "
                          f"got {actual}")


def _check_capacity(value: object, field: str, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):  # a bool is no capacity
        raise OSError(f"{where}: expected {field} to be a number, got {value!r}")
    # Compared, never converted: a plist integer past the float range would raise OverflowError in float() (#5917).
    if value < 0 or value > sys.float_info.max or (isinstance(value, float) and math.isnan(value)):
        # Named by its size: repr() of an integer past 4300 digits raises ValueError (#5917).
        oversized = isinstance(value, int) and value.bit_length() > sys.float_info.max_exp
        detail = f"an integer with {value.bit_length()} bits" if isinstance(value, int) and oversized else repr(value)
        raise OSError(f"{where}: expected {field} to be finite and non-negative, got {detail}")


def _device_of(identifier: str) -> int | None:
    """The device number of ``/dev/<identifier>``; None for no identifier or a volume with no device node (not
    mounted); any other lookup failure raises OSError naming the node."""
    try:
        return os.stat(f"/dev/{identifier}").st_rdev if identifier else None
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OSError(f"/dev/{identifier}: the APFS volume device could not be read: {exc}") from exc


def volume(host: config.Host) -> dict[str, Any]:
    """The volume's size, used and free GiB: APFS container facts on macOS (``method: diskutil``), else statvfs."""
    stats = os.statvfs(host.real("/"))
    size, free = stats.f_blocks * stats.f_frsize / GIB, stats.f_bavail * stats.f_frsize / GIB
    apfs = apfs_used(host.real("/"))
    inodes = {"inodes_used": stats.f_files - stats.f_ffree}  # Every file costs metadata no source owns.
    if apfs is None:
        used = size - stats.f_bfree * stats.f_frsize / GIB
        return {"size_gib": round(size, 3), "free_gib": round(free, 3), "used_gib": round(used, 3),
                "other_volumes_gib": 0.0, "method": "statvfs", **inodes}
    return {**{key: round(value, 3) for key, value in apfs.items()}, "free_gib": round(free, 3), "method": "diskutil",
            **inodes}
