"""Single-flight for a top-level ``worktree-claim.sh clean``: one sweep per repository at a time.

Measured on a consumer's Mac on 2026-11-30: four ``clean --auto-safe`` sweeps ran at once (the disk
self-heal's, two agents' and a reclaim agent's), each taking the host-wide worktree mutation mutex once per
slot. ``flock`` hands a released lock to no waiter in particular, so a claim queued beside four sweeps
lost the mutex again and again and waited 30-50 minutes. A second sweep finds nothing the first one will
not find, so it now exits at once, naming the running one, with ``ALREADY_RUNNING_RC``.

``worktree_clean_flight.py <flight-file> <command...>`` takes an exclusive, NON-blocking ``flock`` on the
flight file, writes who holds it (a record that cannot be written, on a full disk, is said and stops nothing: the
lock decides), and runs the command as its child until it ends. The descriptor is not
inheritable (PEP 446) and the child is started with ``close_fds``, so nothing the sweep starts (a ``gh``,
a ``git`` that leaves a daemon behind) can keep the flight held after the sweep: the flight lasts exactly
as long as this process. The child learns that it runs inside the flight from
``HSTACK_WORKTREE_CLEAN_FLIGHT_PID``, which names this process, its parent.

``--new-session`` before the flight file runs both in a session of their own: a claim's budget sweep
(``worktree-claim-budget.sh``) outlives the claim that started it, so a signal to that claim's process
group must not reach it.
"""
from __future__ import annotations

import fcntl
import os
import shlex
import signal
import stat
import subprocess
import sys
import time
from types import FrameType

# The exit status of a top-level ``worktree-claim.sh clean`` that found another one running.
ALREADY_RUNNING_RC = 8
FLIGHT_PID_ENV = "HSTACK_WORKTREE_CLEAN_FLIGHT_PID"
_FORWARDED = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _say(text: str) -> None:
    """One line on stderr, else on stdout, and never an exception (step_deadline.say has the reason): a line that finds
    no room on a full disk changes neither whether the sweep runs nor the exit code."""
    line = f"{text}\n".encode(errors="replace")
    for stream in (2, 1):
        try:
            if os.write(stream, line) == len(line):
                return
        except OSError:  # why: the other stream is tried next; when both refuse, there is nobody left to tell
            continue


def _holder(fd: int) -> str:
    """The running sweep's record, read from the flight file the lock is on."""
    raw = os.pread(fd, 4096, 0).decode("utf-8", "replace").strip()
    field, space, _rest = raw.partition(" ")
    pid = field.removeprefix("pid=")
    if not space or not pid.isdigit():  # without the space the pid may be cut: another process
        return "it has no holder record: it started a moment ago, or could not write one"
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        # The holder took the lock and has not yet replaced the record its predecessor left.
        return f"it started a moment ago; the record still names the previous sweep, {raw}"
    except PermissionError:
        pass  # alive, under another user: the record is current
    return raw


def _record(fd: int, command: list[str]) -> None:
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    text = f"pid={os.getpid()} started={started} command={shlex.join(command)}\n".encode()
    try:
        os.ftruncate(fd, 0)
        done = 0
        while done < len(text):  # a disk that fills up takes a part of it
            put = os.pwrite(fd, text[done:], done)
            if put == 0:
                raise OSError(f"the write stopped at {done} of {len(text)} bytes")
            done += put
        return
    except OSError as exc:  # why: a full disk is what the sweep is there to end
        _say(f"worktree-clean-flight: the sweep runs, but who holds the flight could not be written: {exc}")
    try:
        os.ftruncate(fd, 0)  # a part of a pid would name another process
    except OSError as exc:  # why: as above
        _say(f"worktree-clean-flight: a part of that record stays in the flight file: {exc}")


def _run(command: list[str]) -> int:
    # The handlers go in BEFORE the child starts, and a signal that lands while Popen has not yet returned
    # its handle is queued and delivered right after: with the default handler in that window a SIGTERM would
    # end this supervisor, release the flight, and leave the freshly started sweep running beside the next one.
    started: list[subprocess.Popen[bytes]] = []
    pending: list[int] = []

    def forward(signum: int, _frame: FrameType | None) -> None:
        if started:
            started[0].send_signal(signum)
        else:
            pending.append(signum)

    for signum in _FORWARDED:
        signal.signal(signum, forward)
    child = subprocess.Popen(command, env={**os.environ, FLIGHT_PID_ENV: str(os.getpid())}, close_fds=True)
    started.append(child)
    for queued in pending:
        child.send_signal(queued)
    # The flight is held until the sweep has ENDED, a forwarded signal included: a second sweep must not
    # start beside one that is still finishing its last removal.
    code = child.wait()
    return 128 - code if code < 0 else code


def _open_private(path: str) -> int:
    """The flight file, opened without following a symlink and proved a regular file of this user that no one
    else can write (the rule the merged-PR proof cache applies to its own files).

    It lives at a predictable path in a shared temporary directory: a symlink or a hard link planted there by
    another user would otherwise have ``_record`` truncate whatever file it points at.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o022:
        os.close(fd)
        raise PermissionError(
            f"it is not a regular file of uid {os.geteuid()} with one link that group and other cannot write "
            f"(mode {stat.filemode(info.st_mode)}, uid {info.st_uid}, links {info.st_nlink})"
        )
    return fd


def _leave_session() -> None:
    try:
        os.setsid()
    except PermissionError:
        pass  # already the leader of a process group of its own: a signal to the caller's group misses it


def main(argv: list[str]) -> int:
    if argv[:1] == ["--new-session"]:
        _leave_session()
        argv = argv[1:]
    if len(argv) < 2:
        _say("worktree-clean-flight: usage: worktree_clean_flight.py [--new-session] <flight-file> <command...>")
        return 2
    path, command = argv[0], argv[1:]
    try:
        fd = _open_private(path)
    except OSError as exc:
        _say(f"worktree-clean-flight: cannot open the flight file {path}: {exc}; no sweep was started.")
        return 1
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _say(f"worktree-claim clean: another clean of this repository is already running ({_holder(fd)}; "
             f"flight file {path}). This run exits at once and surveyed nothing: a second sweep would only "
             "queue beside the first on the worktree mutex every claim waits on. Read that sweep's output, "
             "or run clean again once it has ended.")
        return ALREADY_RUNNING_RC
    _record(fd, command)
    return _run(command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
