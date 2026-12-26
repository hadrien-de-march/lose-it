#!/usr/bin/env python3
"""When a process started, read without starting another one.

A pid alone does not name a process: the system gives a dead one's number to a new process. A pid AND its start time
do. The usual reader (``ps -o lstart=``) forks a process per look, which a poll repeated every few seconds by dozens of
waiting requests cannot afford on a loaded machine (``agent_pytest_line``), so this one asks the kernel:
``proc_pidinfo`` on macOS, ``/proc/<pid>/stat`` on Linux. The value is only ever compared with another one this
function read on the same machine: its unit differs between the two systems.

Guard tests: tests/test_agent_pytest_line.py
"""

from __future__ import annotations

import ctypes
import errno
import functools
import os
import platform
import struct
from pathlib import Path

LIBPROC = "/usr/lib/libproc.dylib"
#: <sys/proc_info.h>: the PROC_PIDTBSDINFO flavor, the size of ``struct proc_bsdinfo``, and the offset in it of
#: ``pbi_start_tvsec`` and ``pbi_start_tvusec`` (two uint64).
PROC_PIDTBSDINFO = 3
BSDINFO_BYTES = 136
START_OFFSET = 120
#: ``/proc/<pid>/stat`` after the ``(command)``: field 3 is the state, field 22 the start time in ticks since boot.
STATE_INDEX = 0
START_INDEX = 19
ENDED_STATES = frozenset({"Z", "X", "x"})


def process_start(pid: int) -> str | None:
    """The start time of the live process ``pid``; None when there is none (a zombie has ended), or when it belongs to
    another user, so it is not a process this user recorded. Raises OSError when the system cannot answer."""
    system = platform.system()
    if system == "Darwin":
        return _darwin_start(pid)
    if system == "Linux":
        return linux_start(Path(f"/proc/{pid}/stat"))
    raise OSError(errno.ENOTSUP, f"no way to read a process's start time on {system or 'an unnamed system'}")


@functools.cache
def _libproc() -> ctypes.CDLL:
    return ctypes.CDLL(LIBPROC, use_errno=True)


def _darwin_start(pid: int) -> str | None:
    buffer = ctypes.create_string_buffer(BSDINFO_BYTES)
    libproc = _libproc()
    ctypes.set_errno(0)
    size = libproc.proc_pidinfo(pid, PROC_PIDTBSDINFO, ctypes.c_uint64(0), buffer, BSDINFO_BYTES)
    if size == BSDINFO_BYTES:
        seconds, micros = struct.unpack_from("=QQ", buffer.raw, START_OFFSET)
        return f"{seconds}.{micros:06d}"
    code = ctypes.get_errno()
    if code in (errno.ESRCH, errno.EPERM):
        return None
    raise OSError(code, f"proc_pidinfo({pid}) answered {size} bytes, not {BSDINFO_BYTES}: {os.strerror(code)}")


def linux_start(stat: Path) -> str | None:
    """The start time in one ``/proc/<pid>/stat``; the command name in it may hold spaces and parentheses."""
    try:
        text = stat.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):  # no such process, which is the answer
        return None
    fields = text.rpartition(")")[2].split()
    if len(fields) <= START_INDEX:
        raise OSError(errno.EIO, f"{stat} is not a process record: {text[:200]!r}")
    return None if fields[STATE_INDEX] in ENDED_STATES else fields[START_INDEX]
