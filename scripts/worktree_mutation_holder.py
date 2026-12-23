"""Who holds the worktree mutation mutex, and what a waiter says about it.

On 2026-12-10 a `worktree-claim.sh claim` waited about 35 minutes behind the host mutex and nothing named the
holder: the lock is a bare `flock`, so the waiter printed one line and blocked silently. This module gives the
mutex a name. The holder writes a small JSON record beside the lock file (`<mutex>.holder`) once it holds the
mutex and removes it before it lets go; a waiter that has waited past a threshold prints the holder and its age on
stderr and appends the same facts to `mutex-waits.jsonl` beside the worktree event log, then repeats every period.

The wait log is a SEPARATE file, never `events.jsonl`: the readers of that log (`worktree_events_net.read_events`)
count a line whose event is not a claim, release or reap as unreadable and refuse the whole log.

    worktree_mutation_lock.py --note TEXT     # the holder names the step it is in (shell callers)
    worktree_mutation_lock.py --holder        # print the current holder, or say there is none

The record is advice for humans and logs: the kernel `flock` stays the only lock, and a record whose pid is gone
is reported as stale, never trusted.
"""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import secrets
import stat
import sys
import time
from collections.abc import Callable

WAIT_ENV = "HSTACK_WORKTREE_MUTATION_WAIT_LOG_SECONDS"
REPEAT_ENV = "HSTACK_WORKTREE_MUTATION_WAIT_REPEAT_SECONDS"
MAX_WAIT_ENV = "HSTACK_WORKTREE_MUTATION_MAX_WAIT_SECONDS"
WAIT_EXPIRED_EXIT = 75  # EX_TEMPFAIL: the mutex was never held and the command never started
PID_ENV = "HSTACK_WORKTREE_MUTATION_PID"
DEFAULT_WAIT_SECONDS = 30.0
DEFAULT_REPEAT_SECONDS = 60.0
POLL_SECONDS = 0.1
WAITS_LOG_NAME = "mutex-waits.jsonl"
COMMAND_LIMIT = 400
_SECRET_FLAG = re.compile(r"(?i)(--?[\w-]*(?:token|secret|password|passwd|credential|key)[\w-]*)(=\S*)?$")


class WaitExpired(RuntimeError):
    """The mutex stayed held past the caller's own bound (MAX_WAIT_ENV); nothing ran."""


def redact(argv: list[str]) -> str:
    """The command line with every credential value masked: a claim token on a ``--token=T`` flag must never reach
    the holder record, a waiter's stderr or the wait log."""
    words, mask_next = [], False
    for word in argv:
        match = _SECRET_FLAG.match(word)
        if mask_next:
            word, mask_next = "<redacted>", False
        elif match:
            word, mask_next = (f"{match.group(1)}=<redacted>", False) if match.group(2) else (word, True)
        words.append(word)
    return " ".join(words)


def _seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "")
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise RuntimeError(f"{name}={raw!r} is not a number of seconds") from exc
    if value <= 0:
        raise RuntimeError(f"{name}={raw!r} must be above 0")
    return value


def holder_path(mutex: str) -> str:
    return f"{mutex}.holder"


def _write(path: str, record: dict[str, object]) -> None:
    # A unique name opened with O_EXCL never opens a path someone planted (a FIFO would block us while we hold the
    # mutex); the rename then puts the finished record in place atomically.
    temporary = f"{path}.{os.getpid()}.{secrets.token_hex(8)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        try:
            os.write(fd, (json.dumps(record, sort_keys=True) + "\n").encode())
        finally:
            os.close(fd)
        os.replace(temporary, path)
    except OSError:
        try:
            os.unlink(temporary)
        except OSError as exc:
            print(f"worktree-mutation: WARNING: could not remove the leftover {temporary}: {exc}", file=sys.stderr)
        raise


def read(mutex: str) -> dict[str, object] | None:
    """The holder record, or None when there is none or it cannot be read as one."""
    path = holder_path(mutex)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)  # a FIFO planted there must not block us
    except FileNotFoundError:
        return None
    except OSError as exc:
        print(f"worktree-mutation: cannot open the holder record {path}: {exc}", file=sys.stderr)
        return None
    try:
        with os.fdopen(fd, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            private = info.st_uid == os.getuid() and info.st_nlink == 1 and not info.st_mode & 0o077
            if not stat.S_ISREG(info.st_mode) or not private:
                raise ValueError(f"expected a private regular file owned by UID {os.getuid()}")
            record = json.loads(handle.read())
    except (OSError, ValueError) as exc:
        print(f"worktree-mutation: cannot read the holder record {path}: {exc}", file=sys.stderr)
        return None
    return record if isinstance(record, dict) else None


def record_holder(mutex: str, argv: list[str]) -> None:
    """Called by the process that now holds `mutex`. Never fails the transaction: a record is advice."""
    record: dict[str, object] = {
        "pid": os.getpid(), "caller_pid": os.getppid(), "command": redact(argv)[:COMMAND_LIMIT],
        "cwd": os.getcwd(), "step": "", "since": time.time(),
    }
    try:
        _write(holder_path(mutex), record)
    except OSError as exc:
        print(f"worktree-mutation: cannot record the holder in {holder_path(mutex)}: {exc}", file=sys.stderr)


def clear_holder(mutex: str) -> None:
    """Remove the record, only when it is this process's own: a successor's record is never touched."""
    record = read(mutex)
    if record is None or record.get("pid") != os.getpid():
        return
    try:
        os.unlink(holder_path(mutex))
    except OSError as exc:
        print(f"worktree-mutation: WARNING: could not remove the holder record {holder_path(mutex)}: {exc}",
              file=sys.stderr)


def note_step(mutex: str, text: str) -> int:
    """Name the step the holder is in. Only the supervisor named by the caller's environment may write it."""
    record = read(mutex)
    if record is None or str(record.get("pid")) != os.environ.get(PID_ENV, ""):
        return 0
    record["step"] = text[:COMMAND_LIMIT]
    try:
        _write(holder_path(mutex), record)
    except OSError as exc:
        print(f"worktree-mutation: cannot note the step in {holder_path(mutex)}: {exc}", file=sys.stderr)
    return 0


def _alive(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def describe(record: dict[str, object] | None, now: float) -> tuple[str, float | None]:
    """(sentence naming the holder, its age in seconds or None)."""
    if record is None:
        return "no holder record (the holder predates the record, or is not a canonical tool)", None
    since = record.get("since")
    age = now - since if isinstance(since, (int, float)) else None
    stale = "" if _alive(record.get("pid")) else " [pid not running: stale record]"
    step = f"; step: {record['step']}" if record.get("step") else ""
    held = f" for {age:.0f}s" if age is not None else ""
    return (f"held by pid {record.get('pid')}{held}{stale}: {record.get('command')!r} "
            f"(caller pid {record.get('caller_pid')}, cwd {record.get('cwd')}){step}"), age


def _log_wait(waited: float, record: dict[str, object] | None, age: float | None) -> None:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        import worktree_events
        entry: dict[str, object] = {
            # timezone.utc, not datetime.UTC (3.11+): the synced mutex launcher supports Python 3.9.
            "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),  # noqa: UP017
            "event": "mutex_wait",
            "waiter_pid": os.getpid(), "waiter_caller_pid": os.getppid(), "waited_seconds": round(waited, 1),
            "holder": record, "holder_age_seconds": None if age is None else round(age, 1),
        }
        worktree_events.append_line(worktree_events.log_path().with_name(WAITS_LOG_NAME), entry)
    except (OSError, ImportError) as exc:
        print(f"worktree-mutation: the wait record was not logged: {exc}", file=sys.stderr)
    finally:
        sys.path.pop(0)


def acquire_waiting(fd: int, mutex: str, say: Callable[[str], None],
                    clock: Callable[[], float] = time.monotonic) -> None:
    """Take the exclusive flock on `fd`, naming the holder once past the threshold and again every period.

    Waits without end unless the caller set MAX_WAIT_ENV; past that many seconds raises WaitExpired, even when the
    mutex came free meanwhile: the caller was told that nothing starts after its bound."""
    first, period = _seconds(WAIT_ENV, DEFAULT_WAIT_SECONDS), _seconds(REPEAT_ENV, DEFAULT_REPEAT_SECONDS)
    started = clock()
    next_report = started + first
    longest = _seconds(MAX_WAIT_ENV, float("inf"))
    while clock() - started < longest:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if clock() - started < longest:
                return
            fcntl.flock(fd, fcntl.LOCK_UN)  # a busy host stopped this process past its bound, between check and try
            break
        except BlockingIOError:
            pass
        now = clock()
        if now >= next_report:
            record = read(mutex)
            sentence, age = describe(record, time.time())
            say(f"worktree-mutation: still waiting for kernel mutex {mutex} after {now - started:.0f}s; {sentence}")
            _log_wait(now - started, record, age)
            next_report = now + period
        time.sleep(max(0.0, min(POLL_SECONDS, started + longest - clock())))
    raise WaitExpired(f"not obtained within {longest:g}s ({MAX_WAIT_ENV}); "
                      f"{describe(read(mutex), time.time())[0]}; nothing was run")

