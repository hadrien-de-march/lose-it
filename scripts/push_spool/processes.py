"""Run one command for the spool: a short one for its answer, a push into the request's log.

A push is its own process group, so it outlives a worker that is killed. ``<log>.push`` names that group before the push
starts (:data:`GATE`) until it ends: the next worker finds it (:func:`survivor`) and starts no second push beside it.
"""

from __future__ import annotations

import contextlib
import os
import shlex
import signal
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from .store import SpoolError, parse_stamp, read_object, utc_stamp, write_json

#: ``pr-push.sh`` and the writer lease: the push gave no result, try again. Also a command that gave no answer here.
NO_RESULT: Final = 75
PUSH_LIMIT_SECONDS: Final = 3600
ANSWER_LIMIT_SECONDS: Final = 180
#: What a push stopped at its limit gets to end by itself: the writer lease passes the signal on and waits.
STOP_GRACE_SECONDS: Final = 60
#: What a push's process runs first: it becomes the push when the worker says ``go``, once the group is on record. A
#: worker that dies before that closes the pipe, and nothing was pushed. A program that is not there is no result.
GATE: Final = ('IFS= read -r word && [ "$word" = go ] || exit 75; '
               'command -v "$1" >/dev/null || { echo "$1: not found" >&2; exit 75; }; exec "$@" </dev/null')
#: ``ps`` gives whole seconds, and Linux derives a start from the boot time, which a clock correction moves a little.
START_SLACK: Final = timedelta(seconds=5)


@dataclass(frozen=True)
class Done:
    """A command's exit code and its output; a push's output goes to the request's log instead."""

    code: int
    out: str = ""


#: ``(command, folder, log or None)``; the tests give a fake one.
Runner = Callable[[Sequence[str], Path, "Path | None"], Done]


def _answered(argv: Sequence[str], cwd: Path) -> Done:
    try:
        done = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=ANSWER_LIMIT_SECONDS, check=False)
    except subprocess.TimeoutExpired:
        return Done(NO_RESULT, f"no answer within {ANSWER_LIMIT_SECONDS} s")
    return Done(done.returncode, done.stdout if done.returncode == 0 else done.stdout + done.stderr)


def _signal(child: subprocess.Popen[bytes], number: int) -> None:
    """Signal its group; one that ended meanwhile has none left (macOS answers EPERM until the child is waited for)."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, number)


def _stop(child: subprocess.Popen[bytes]) -> None:
    _signal(child, signal.SIGTERM)
    try:
        child.wait(STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        _signal(child, signal.SIGKILL)
        child.wait()


def group_file(log: Path) -> Path:
    return log.with_suffix(".push")


def _leader_start(group: int) -> datetime | None:
    """When the process that leads ``group`` started; None when it ended and only its children are left."""
    done = run_command(["env", "LC_ALL=C", "TZ=UTC", "ps", "-o", "lstart=", "-p", str(group)], Path("/"), None)
    if done.code == 1 and not done.out.strip():
        return None
    try:
        return datetime.strptime(" ".join(done.out.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
    except ValueError as exc:
        raise SpoolError(f"`ps` did not say when process {group} started (exit {done.code}): "
                         f"{done.out.strip()[-300:]!r}; whether an earlier push still runs is unknown") from exc


def survivor(log: Path, now: datetime) -> str:
    """The push that writes ``log`` and still runs although its worker died, empty when there is none. Its age never
    ends it: the worker that would have stopped it at the limit is gone. The number is another process's by now when its
    leader started after the record was written, since ours kept it until then."""
    record = group_file(log)
    if not record.exists():
        return ""
    read = read_object(record)
    group, written = read.get("group"), parse_stamp(str(read.get("at")), str(record))
    if not isinstance(group, int) or group <= 1:
        raise SpoolError(f"{record}: {group!r} is no process group")
    try:
        os.killpg(group, 0)
    except (ProcessLookupError, PermissionError):  # ended, or another user's by now
        return ""
    started = _leader_start(group)
    if started is not None and started > written + START_SLACK:
        return ""
    late = now - written > timedelta(seconds=PUSH_LIMIT_SECONDS + STOP_GRACE_SECONDS)
    over = f", past its limit of {PUSH_LIMIT_SECONDS} s with nobody left to stop it" if late else ""
    return f"process group {group}, running since {utc_stamp(written)}{over}"


def _let_go(child: subprocess.Popen[bytes]) -> None:
    assert child.stdin is not None
    with child.stdin as gate:
        gate.write(b"go\n")


def _pushed(argv: Sequence[str], cwd: Path, log: Path) -> Done:
    with log.open("ab") as handle:
        handle.write(f"$ {shlex.join(argv)}\n".encode())
        handle.flush()
        child = subprocess.Popen(["sh", "-c", GATE, "push-gate", *argv], cwd=cwd, stdin=subprocess.PIPE, stdout=handle,
                                 stderr=subprocess.STDOUT, start_new_session=True)
        try:
            write_json(group_file(log), {"group": child.pid, "at": utc_stamp(datetime.now(UTC))})
            _let_go(child)
            return Done(child.wait(PUSH_LIMIT_SECONDS))
        except subprocess.TimeoutExpired:
            _stop(child)
            return Done(NO_RESULT, f"stopped after {PUSH_LIMIT_SECONDS} s")
        except OSError:  # the group could not be recorded (a full disk): never leave a push nobody can find
            _stop(child)
            raise
        finally:
            group_file(log).unlink(missing_ok=True)


def run_command(argv: Sequence[str], cwd: Path, log: Path | None) -> Done:
    """Run it in ``cwd``, bounded; with ``log``, as a push. One that could not run (a program not found, a full disk)
    gave no result: it says nothing about the commit."""
    try:
        return _answered(argv, cwd) if log is None else _pushed(argv, cwd, log)
    except OSError as exc:
        return Done(NO_RESULT, f"`{shlex.join(argv)[:200]}` could not run: {type(exc).__name__}: {exc}")
