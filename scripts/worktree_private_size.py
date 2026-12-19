#!/usr/bin/env python3
"""The disk space a worktree really OWNS, for the cleaners that report bytes freed (hstack#4316).

``du`` counts an APFS clone's blocks in full, so a tree cloned from another reads as large as the original while
removing it frees only the bytes it does not share. On macOS the kernel reports that figure per file as
``ATTR_CMNEXT_PRIVATESIZE`` through getattrlist(2); this tool sums it over the tree. Ported from the operator's own
``apfs_private_size.py`` (2026-11-14, where ``du`` read a 2 GiB worktree and a 24 GiB run folder at several times
what removing them returned). Everywhere else, and when the platform call is unavailable, it falls back to
``du -sk``, which is exact on a filesystem without clones.

    worktree_private_size.py PATH      # prints: <KiB> <method> unreadable=<N>      method: apfs-private | du

A file whose private size the kernel does not return is counted at its ALLOCATED size (an upper bound, never
zero), but the measurement is then DEGRADED: the figure is still printed, the first such file and the cause go to
stderr, and the tool exits 3, so a cleaner counts the tree as unmeasured instead of reporting an upper bound as
private bytes. The same holds when the macOS reader cannot start and ``du`` stands in. An error exits 1 with
the cause on stderr: a size that could not be measured is never printed as 0.
``HSTACK_SIZE_READER=du`` forces the fallback (``auto`` is the default).
"""
from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol

READER_ENV = "HSTACK_SIZE_READER"
ATTR_BIT_MAP_COUNT = 5
ATTR_CMN_RETURNED_ATTRS = 0x80000000
ATTR_CMNEXT_PRIVATESIZE = 0x00000008
FSOPT_NOFOLLOW = 0x00000001
FSOPT_ATTR_CMN_EXTENDED = 0x00000020
_BUFFER_BYTES = 64
_MIN_REPLY_BYTES = 32
_PRIVATE_SIZE_OFFSET = 24


class SizeError(Exception):
    """The size of a tree could not be measured; the message names the path and the cause."""


class PrivateSizeSource(Protocol):
    """What the tree walk needs from a reader: one file's private bytes, and why the last call had none."""

    last_failure: str

    def private_bytes(self, path: str) -> int | None: ...


Run = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Measured:
    kib: int
    method: str
    unreadable: int = 0
    first_failure: str = ""


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_uint16), ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32), ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


class _PrivateSizeReader:
    """getattrlist(2) with the private-size request, built once."""

    def __init__(self) -> None:
        # The symbol is resolved here, so a libc without it raises AttributeError at construction.
        self._getattrlist = ctypes.CDLL(None, use_errno=True).getattrlist
        self._request = _AttrList(ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_RETURNED_ATTRS, 0, 0, 0, ATTR_CMNEXT_PRIVATESIZE)
        self._buffer = ctypes.create_string_buffer(_BUFFER_BYTES)
        #: Why the last private_bytes call returned None (the errno, or the missing attribute).
        self.last_failure = ""

    def private_bytes(self, path: str) -> int | None:
        """The private size of one file, or None when the kernel does not return the attribute."""
        options = FSOPT_NOFOLLOW | FSOPT_ATTR_CMN_EXTENDED
        rc = self._getattrlist(os.fsencode(path), ctypes.byref(self._request), self._buffer, _BUFFER_BYTES, options)
        if rc != 0:
            code = ctypes.get_errno()
            self.last_failure = f"getattrlist failed: errno {code} ({os.strerror(code)})"
            return None
        length, _common, _vol, _dir, _file, fork = struct.unpack_from("=IIIIII", self._buffer.raw, 0)
        if length < _MIN_REPLY_BYTES or not fork & ATTR_CMNEXT_PRIVATESIZE:
            self.last_failure = "getattrlist returned no ATTR_CMNEXT_PRIVATESIZE for this file"
            return None
        return int(struct.unpack_from("=q", self._buffer.raw, _PRIVATE_SIZE_OFFSET)[0])


def _file_private_bytes(reader: PrivateSizeSource, entry: os.DirEntry[str]) -> tuple[int, bool]:
    """(bytes, read): the private size, or the allocated size and False when the kernel did not answer."""
    size = reader.private_bytes(entry.path)
    if size is not None:
        return size, True
    try:
        return entry.stat(follow_symlinks=False).st_blocks * 512, False
    except OSError as exc:
        raise SizeError(f"cannot stat {entry.path}: {exc}") from exc


def _apfs_private(reader: PrivateSizeSource, root: str) -> Measured:
    total = unreadable = 0
    first_failure = ""
    stack = [root]
    while stack:
        directory = stack.pop()
        try:
            entries = list(os.scandir(directory))
        except OSError as exc:
            raise SizeError(f"cannot read directory {directory}: {exc}") from exc
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                size, read = _file_private_bytes(reader, entry)
                total += size
                unreadable += 0 if read else 1
                if not read and not first_failure:
                    first_failure = f"{entry.path}: {reader.last_failure}"
    return Measured((total + 1023) // 1024, "apfs-private", unreadable, first_failure)


def _du_kib(root: str, run: Run) -> Measured:
    done = run(["du", "-sk", root], capture_output=True, text=True, check=False)
    fields = done.stdout.split()
    if done.returncode != 0 or not fields or not fields[0].isdigit():
        raise SizeError(f"du -sk {root} failed (rc={done.returncode}): {done.stderr.strip() or done.stdout.strip()}")
    return Measured(int(fields[0]), "du")


def measure(
    root: str,
    *,
    platform: str = sys.platform,
    force_du: bool = False,
    make_reader: Callable[[], PrivateSizeSource] = _PrivateSizeReader,
    run: Run = subprocess.run,
) -> Measured:
    """The private size of the tree at ``root`` in KiB, by the best reader this platform has.

    Everything the choice depends on is a parameter (platform, the du override, the reader factory, the du runner)
    so a caller states the situation instead of patching this module. On macOS a reader that cannot start falls
    back to ``du``, and the result is then DEGRADED (``first_failure`` names the cause): ``du`` may count shared
    APFS blocks, so it must not be reported as private bytes without saying so.
    """
    if not os.path.isdir(root):
        raise SizeError(f"{root} is not a directory")
    if platform != "darwin" or force_du:
        return _du_kib(root, run)
    try:
        reader = make_reader()
    except (OSError, AttributeError) as exc:
        cause = f"the macOS private-size reader could not start ({type(exc).__name__}: {exc}); sized with du instead"
        return replace(_du_kib(root, run), first_failure=cause)
    return _apfs_private(reader, root)


def file_private_bytes(
    path: str, *, platform: str = sys.platform, make_reader: Callable[[], PrivateSizeSource] = _PrivateSizeReader
) -> int | None:
    """One file's private bytes (scripts/salvage_retention.py).

    Off macOS it is the file's allocated size, the same no-clone premise :func:`measure`'s ``du`` fallback makes.
    On macOS a reader that cannot start, or a file the kernel will not size, raises :class:`SizeError` naming
    the path and the cause. The caller must not substitute allocated bytes for that unknown private size.
    """
    if platform != "darwin":
        return os.lstat(path).st_blocks * 512
    try:
        reader = make_reader()
    except (OSError, AttributeError) as exc:
        raise SizeError(f"cannot initialize private-size reader for {path}: {exc}") from exc
    size = reader.private_bytes(path)
    if size is None:
        raise SizeError(f"cannot measure private bytes for {path}: {reader.last_failure}")
    return size


def main(argv: list[str], *, measurer: Callable[..., Measured] = measure) -> int:
    if len(argv) != 1 or argv[0].startswith("-"):
        print("usage: worktree_private_size.py PATH", file=sys.stderr)
        return 2
    choice = os.environ.get(READER_ENV, "auto")
    if choice not in ("auto", "du"):
        print(f"worktree_private_size: {READER_ENV} must be auto or du, got {choice!r}", file=sys.stderr)
        return 2
    try:
        result = measurer(argv[0], force_du=choice == "du")
    except SizeError as exc:
        print(f"worktree_private_size: {exc}", file=sys.stderr)
        return 1
    print(f"{result.kib} {result.method} unreadable={result.unreadable}")
    if result.first_failure:
        print(
            f"worktree_private_size: DEGRADED under {argv[0]}: {result.kib} KiB ({result.method}, "
            f"{result.unreadable} file(s) without a private size) is an upper bound, not the bytes the tree owns; "
            f"first cause: {result.first_failure}",
            file=sys.stderr,
        )
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
