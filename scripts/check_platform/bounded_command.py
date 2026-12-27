"""Run one reading that starts programs of its own, and stop all of them when its time is over.

``context.run_command`` stops only the program it started. A shell script's ``ssh``, ``lsof`` or ``find`` would go on
after it. Here the reading gets its own process group: past the limit, or when the board or its section is stopped,
the whole group gets SIGTERM, then SIGKILL after :data:`GRACE_SECONDS`.

The group is its own session, so a hang-up of the terminal reaches only the board. While a reading runs in the main
thread, SIGTERM and SIGHUP therefore end the board through ``SystemExit`` where nothing else handles them: the group
is stopped on the way out.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from typing import Final

from check_platform.rows import MeasureError

GRACE_SECONDS: Final = 5.0


def _signal(group: int, number: signal.Signals) -> None:
    try:
        os.killpg(group, number)
    except ProcessLookupError:
        pass  # every process of the group has ended


def _stop(proc: subprocess.Popen[str]) -> None:
    _signal(proc.pid, signal.SIGTERM)
    try:
        proc.communicate(timeout=GRACE_SECONDS)
    except subprocess.TimeoutExpired:  # why: something of the group still holds the output; SIGKILL below
        pass
    _signal(proc.pid, signal.SIGKILL)
    proc.communicate()


def _leave(number: int, _frame: FrameType | None) -> None:
    raise SystemExit(128 + number)


@contextmanager
def _ends_through_exit() -> Iterator[None]:
    """SIGTERM and SIGHUP raise ``SystemExit`` while open, unless they have a handler; main thread only."""
    main = threading.current_thread() is threading.main_thread()
    bare = [number for number in (signal.SIGTERM, signal.SIGHUP)
            if main and signal.getsignal(number) is signal.SIG_DFL]
    for number in bare:
        signal.signal(number, _leave)
    try:
        yield
    finally:
        for number in bare:
            signal.signal(number, signal.SIG_DFL)


def run_bounded(argv: Sequence[str], *, cwd: Path, seconds: float,
                waiting_for: str) -> subprocess.CompletedProcess[str]:
    """``argv``'s result; no program, or none within ``seconds``, raises naming the command and ``waiting_for``."""
    with _ends_through_exit():
        return _run(argv, cwd, seconds, waiting_for)


def _run(argv: Sequence[str], cwd: Path, seconds: float, waiting_for: str) -> subprocess.CompletedProcess[str]:
    command = " ".join(argv)
    try:
        proc = subprocess.Popen(list(argv), cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as exc:
        raise MeasureError(command, f"{type(exc).__name__}: {exc}") from exc
    try:
        out, err = proc.communicate(timeout=seconds)
    except subprocess.TimeoutExpired as exc:
        _stop(proc)
        raise MeasureError(command, f"no answer within {seconds:.0f} s while waiting for {waiting_for}") from exc
    except BaseException:
        _stop(proc)
        raise
    return subprocess.CompletedProcess(list(argv), proc.returncode, out, err)
