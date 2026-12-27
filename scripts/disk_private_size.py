"""The disk space a folder really OWNS: the bytes its files share with no other file (plan row f19d).

Why (ported from a consumer repository's ``apfs_private_size.py``, its 2026-11-15 change): ``du`` counts an APFS
clone's blocks in full, so a store of clones read larger than the disk it sits on, and the disk-runway board named
folders growing by GiB an hour whose own bytes had barely moved. Removing a folder frees about its PRIVATE size.

- **macOS** (``sys.platform == "darwin"``): each directory is read with getattrlistbulk(2) (name, type, link count,
  allocated size and ``ATTR_CMNEXT_PRIVATESIZE``, the bytes no clone shares, in ONE call per buffer). A file whose
  private size the kernel does not return (a volume that is not APFS) is UNREADABLE, never counted as 0.
- **every other platform**: :func:`os.scandir` of a directory descriptor opened with ``O_NOFOLLOW``, and
  ``lstat``; a file's private size is its allocated size (``st_blocks * 512``). That is exact where files share
  no extent (ext4); on a file system with reflinks (btrfs, XFS) a reflinked extent is counted in full, so the
  figure is then an UPPER bound.

Everywhere, a file with more than one hard link owns 0 private bytes (another link may live outside the folder) and
is counted in ``multi_link_files``; blocks shared by two clones INSIDE the folder count as shared, so on APFS the
private size is a LOWER bound of what removing the folder frees. Symlinks are never followed, at any depth below the
root (:func:`open_dir`). A directory or file that cannot be read is counted in ``unreadable`` with its first paths
named. Each walk is bounded by a deadline (``time.monotonic()``), checked between ENTRIES as a directory is read,
not only between directories (hstack#5713: one wide, flat directory could spend the whole bound inside one listing):
past it, :class:`WalkBoundError` names the folder and how far the walk got, so a caller records the folder as
unmeasured, never as 0. Given a ``device`` (the ``st_dev`` of the volume whose free space is graded), a root on
another file system is unreadable and a directory mounted below the root is not entered (counted in
``other_filesystems``), nor is a regular file the portable reader sees on another device (a file bind mount):
removing its files frees nothing there. Given ``parts`` (:class:`Parts`), the same walk also adds up the private bytes
of each directory the rule names; the totals stay those of the whole folder.
"""

from __future__ import annotations

import ctypes
import errno
import os
import stat
import struct
import sys
import time
from collections.abc import Callable, Generator, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

ATTR_BIT_MAP_COUNT = 5
ATTR_CMN_NAME, ATTR_CMN_OBJTYPE, ATTR_CMN_ERROR = 0x00000001, 0x00000008, 0x20000000
ATTR_CMN_RETURNED_ATTRS = 0x80000000
ATTR_FILE_LINKCOUNT, ATTR_FILE_ALLOCSIZE = 0x00000001, 0x00000004
ATTR_CMNEXT_PRIVATESIZE = 0x00000008
FSOPT_ATTR_CMN_EXTENDED = 0x00000020  # forkattr carries the extended common attributes
VREG, VDIR = 1, 2  # sys/vnode.h fsobj_type_t; any other type (a symlink, a FIFO) is neither counted nor entered
BUFFER_BYTES = 64 * 1024
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW  # a directory, never a symlink to one
NAMED_UNREADABLE = 5  # how many unreadable paths a result names (the count is always complete)


class WalkBoundError(Exception):
    """The walk passed its deadline; the message names the folder and the files read so far."""


@dataclass(frozen=True)
class Entry:
    """One directory entry. ``private`` is ``None`` when the kernel did not return the attribute."""

    name: bytes
    objtype: int
    links: int
    apparent: int
    private: int | None
    error: int
    device: int | None = None  # the portable reader sets it from its one lstat; the bulk reader leaves None


@dataclass
class Usage:
    """The bytes one walk found: private and allocated, the files read, and what could not be read."""

    private_bytes: int = 0
    apparent_bytes: int = 0
    files: int = 0
    multi_link_files: int = 0
    unreadable: int = 0
    unreadable_paths: list[str] = field(default_factory=list)
    other_filesystems: int = 0


@dataclass
class Parts:
    """The parts of one walked folder: ``starts(directory, depth below the root)`` says which directories begin one.
    Everything below such a directory belongs to it, so a part never holds another part."""

    starts: Callable[[str, int], bool]
    private_bytes: dict[str, int] = field(default_factory=dict)

    def owner(self, path: str, depth: int, parent: str | None) -> str | None:
        """The part ``path`` belongs to: its parent's, else itself when it begins one, else none (the root never)."""
        if parent is None and depth and self.starts(path, depth):
            self.private_bytes[path] = 0
            return path
        return parent

    def add(self, owner: str | None, private_bytes: int) -> None:
        if owner is not None:
            self.private_bytes[owner] += private_bytes


class AttrList(ctypes.Structure):
    _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_uint16), ("commonattr", ctypes.c_uint32),
                ("volattr", ctypes.c_uint32), ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]


_REQUEST = AttrList(ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_RETURNED_ATTRS | ATTR_CMN_ERROR | ATTR_CMN_NAME | ATTR_CMN_OBJTYPE,
                    0, 0, ATTR_FILE_LINKCOUNT | ATTR_FILE_ALLOCSIZE, ATTR_CMNEXT_PRIVATESIZE)
BulkCall = Callable[[int, object, object, int, int], int]  # getattrlistbulk(dirfd, attrlist, buf, size, options)
_BOUND: list[BulkCall] = []


def _bulk() -> BulkCall:
    """getattrlistbulk(2), bound once; ``OSError`` naming the platform where libc has no such call."""
    if not _BOUND:
        libc = ctypes.CDLL(None, use_errno=True)
        if not hasattr(libc, "getattrlistbulk"):
            raise OSError(f"getattrlistbulk(2) is unavailable on {sys.platform}")
        fn = libc.getattrlistbulk
        fn.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint64]
        fn.restype = ctypes.c_int
        _BOUND.append(fn)
    return _BOUND[0]


def _take(raw: memoryview | bytes, pos: int, fmt: str, present: bool) -> tuple[int | None, int]:
    """The value at ``pos`` when the kernel returned it (``present``), and the next position."""
    if not present:
        return None, pos
    return int(struct.unpack_from(fmt, raw, pos)[0]), pos + struct.calcsize(fmt)


def parse_entry(raw: memoryview | bytes, off: int) -> tuple[Entry, int]:
    """One packed getattrlistbulk entry at ``off``: (the entry, the next entry's offset).

    Layout (the donor measured it on macOS, 2026-11-15): length, the returned-attribute set, ATTR_CMN_ERROR when
    returned, the name reference, the object type, the link count and allocated size (files only), then the private
    size (extended common attributes come last).
    """
    length, common, _vol, _dir, fileattr, ext = struct.unpack_from("=IIIIII", raw, off)
    error, pos = _take(raw, off + 24, "=I", bool(common & ATTR_CMN_ERROR))
    name_off, name_len = struct.unpack_from("=iI", raw, pos)
    name = bytes(raw[pos + name_off:pos + name_off + name_len - 1])
    objtype = int(struct.unpack_from("=I", raw, pos + 8)[0])
    links, pos = _take(raw, pos + 12, "=I", bool(fileattr & ATTR_FILE_LINKCOUNT))
    apparent, pos = _take(raw, pos, "=q", bool(fileattr & ATTR_FILE_ALLOCSIZE))
    private, pos = _take(raw, pos, "=q", bool(ext & ATTR_CMNEXT_PRIVATESIZE))
    return Entry(name, objtype, links or 0, apparent or 0, private, error or 0), off + length


def open_dir(path: str, root: str | None = None) -> int:
    """A descriptor of the directory ``path``, never through a symlink: without ``root`` (or at it) only the last
    component is refused as a link; below ``root`` the root is opened and EVERY component of the rest is opened
    relative to its parent's descriptor, so a directory anywhere below the root swapped for a symlink after its
    child was queued is ``OSError`` (``ELOOP``), never the link's tree (hstack#5718, #5754)."""
    if root is None or path == root:
        return os.open(path, _DIR_FLAGS)
    parts = os.path.relpath(path, root).split(os.sep)
    if parts[0] in (os.pardir, os.curdir, ""):
        raise OSError(errno.EINVAL, f"not below the walk root {root}", path)
    current = os.open(root, _DIR_FLAGS)
    try:
        for name in parts:
            child = os.open(name, _DIR_FLAGS, dir_fd=current)
            os.close(current)
            current = child
    except BaseException:
        os.close(current)
        raise
    return current


def read_dir_bulk(path: str, root: str | None = None) -> Iterator[Entry]:
    """Every entry of one directory with its sizes, by getattrlistbulk(2), yielded as each buffer is parsed;
    ``OSError`` when it cannot be read. The directory is opened by :func:`open_dir`; the descriptor closes when the
    iteration ends or is closed."""
    bulk = _bulk()
    buf = ctypes.create_string_buffer(BUFFER_BYTES)
    view = memoryview(buf).cast("B")
    fd = open_dir(path, root)
    try:
        while (count := int(bulk(fd, ctypes.byref(_REQUEST), buf, BUFFER_BYTES, FSOPT_ATTR_CMN_EXTENDED))) != 0:
            if count < 0:
                err = ctypes.get_errno()
                raise OSError(err, f"getattrlistbulk failed: {os.strerror(err)}", path)
            off = 0
            for _ in range(count):
                entry, off = parse_entry(view, off)
                yield entry
    finally:
        os.close(fd)


def _portable_entry(directory_fd: int, name: str) -> Entry:
    """One entry by ``lstat`` relative to the open directory ``directory_fd``: its allocated size is its private
    size; an ``lstat`` failure is the entry's error."""
    try:
        st = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except OSError as exc:
        return Entry(os.fsencode(name), VREG, 0, 0, None, exc.errno or 1)
    objtype = VDIR if stat.S_ISDIR(st.st_mode) else VREG if stat.S_ISREG(st.st_mode) else 0
    allocated = st.st_blocks * 512
    return Entry(os.fsencode(name), objtype, st.st_nlink, allocated, allocated, 0, st.st_dev)


def read_dir_portable(path: str, root: str | None = None) -> Iterator[Entry]:
    """Every entry of one directory by :func:`os.scandir` and ``lstat``, yielded one at a time; ``OSError`` when it
    cannot be listed. The directory is opened by :func:`open_dir` and its entries are read relative to that one
    descriptor, so a directory swapped for a symlink after it was queued is unreadable, never the link's target
    (hstack#5718)."""
    fd = open_dir(path, root)
    try:
        with os.scandir(fd) as listing:
            for item in listing:
                yield _portable_entry(fd, item.name)
    finally:
        os.close(fd)


def read_dir(path: str, root: str | None = None) -> Iterator[Entry]:
    """The reader of this platform: getattrlistbulk(2) on macOS, ``scandir`` and ``lstat`` elsewhere."""
    return read_dir_bulk(path, root) if sys.platform == "darwin" else read_dir_portable(path, root)


def _unreadable(usage: Usage, what: str) -> None:
    usage.unreadable += 1
    if len(usage.unreadable_paths) < NAMED_UNREADABLE:
        usage.unreadable_paths.append(what)


def _count(usage: Usage, path: str, entry: Entry) -> None:
    """Add one regular file; one whose error or private size was not returned is unreadable, never 0."""
    if entry.error or entry.private is None:
        why = os.strerror(entry.error) if entry.error else "no private size returned (not an APFS volume?)"
        _unreadable(usage, f"{os.path.join(path, os.fsdecode(entry.name))}: {why}")
        return
    usage.files += 1
    usage.apparent_bytes += entry.apparent
    if entry.links > 1:
        usage.multi_link_files += 1
    else:
        usage.private_bytes += entry.private


def _bound(root: Path, usage: Usage, left: int, deadline: float, clock: Callable[[], float]) -> None:
    if clock() > deadline:
        raise WalkBoundError(f"the walk of {root} passed its bound ({usage.files} files read, {left} directories left)")


def device_of(path: str) -> int:
    """The ``st_dev`` of ``path`` itself (a symlink is not followed)."""
    return os.lstat(path).st_dev


def _entries(path: str, root: str) -> Generator[Entry, None, None]:
    """:func:`read_dir` as a generator, so a walk that stops early closes the reader (and its descriptor) at once."""
    yield from read_dir(path, root)


def _on_device(root: Path, path: str, device: int | None, usage: Usage) -> bool:
    """Whether ``path`` is on ``device`` (always, without one); a root elsewhere is unreadable, a mount skipped."""
    if device is None or device_of(path) == device:
        return True
    if path == str(root):
        _unreadable(usage, f"{root} is on a different file system from the sampled volume")
    else:
        usage.other_filesystems += 1
    return False


def _foreign(entry: Entry, device: int | None) -> bool:
    """A regular file on another device than the sampled volume (a Linux file bind mount): removing it frees
    nothing there, so it is not counted (hstack#5718)."""
    return (entry.objtype == VREG and not entry.error and device is not None and entry.device is not None
            and entry.device != device)


def walk(root: Path, deadline: float, clock: Callable[[], float] = time.monotonic,
         device: int | None = None, parts: Parts | None = None) -> Usage:
    """The private and allocated bytes under ``root``; :class:`WalkBoundError` once ``clock()`` passes ``deadline``,
    checked after every entry read, so a wide directory stops within its bound. ``device``, ``parts``: module text."""
    usage = Usage()
    stack: list[tuple[str, int, str | None]] = [(str(root), 0, None)]
    while stack:
        _bound(root, usage, len(stack), deadline, clock)
        path, depth, owner = stack.pop()
        before = usage.private_bytes
        try:
            if not _on_device(root, path, device, usage):
                continue
            owner = parts.owner(path, depth, owner) if parts else None
            with closing(_entries(path, str(root))) as entries:
                for entry in entries:
                    _bound(root, usage, len(stack) + 1, deadline, clock)
                    if entry.objtype == VDIR and not entry.error:
                        stack.append((os.path.join(path, os.fsdecode(entry.name)), depth + 1, owner))
                    elif _foreign(entry, device):
                        usage.other_filesystems += 1
                    elif entry.objtype == VREG or entry.error:
                        _count(usage, path, entry)
        except OSError as exc:
            _unreadable(usage, f"{path}: {exc.strerror or exc}")
        if parts:
            parts.add(owner, usage.private_bytes - before)
    _bound(root, usage, 0, deadline, clock)
    return usage
