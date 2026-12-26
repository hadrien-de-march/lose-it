#!/usr/bin/env python3
"""Run a command of ``gated-pytest.sh --remote`` that may be sent a second time, so that its first run has ended whole.

Ported from the reference consumer (loseit-reference-2026-12/n38). The ``gh`` or ``git`` first on PATH is often a wrapper:
``subprocess.run`` stops only that script at its limit, and its child can still send the request afterwards.
Guard tests: tests/test_agent_pytest_whole.py
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import FrameType

#: UNVALIDATED (donor): how long a stopped command may take to end by itself (git then removes its lock files).
STOP_GRACE_SECONDS = 10.0
LOOK_SECONDS = 0.1
#: The stops of this process that no longer reach the command, which has a session of its own, and their defaults.
STOPS: dict[signal.Signals, Callable[[int, FrameType | None], object] | signal.Handlers] = {
    signal.SIGINT: signal.default_int_handler, signal.SIGTERM: signal.SIG_DFL, signal.SIGHUP: signal.SIG_DFL}


def sent_again(argv: list[str]) -> bool:
    """Whether the route may run ``argv`` a second time after a time-out: the dispatch, the local scratch tag, and the
    scratch tag's push (not its deletion, whose refspec starts with ``:``)."""
    if argv[:4] == ["gh", "api", "--method", "POST"]:
        return any(word.endswith("/dispatches") for word in argv[4:5])
    if argv[:2] == ["git", "push"]:
        return argv[-1].startswith("refs/tags/")
    return argv[:2] == ["git", "tag"] and any(not word.startswith("-") for word in argv[2:3])


class _Stops:
    """Notes a stop that stands on its default, and raises it once the block is left. Nothing is raised inside: an
    exception from a handler, before the wait or during the grace, would leave the group alive."""

    def __init__(self) -> None:
        self.got, self.taken = 0, list[signal.Signals]()

    def _note(self, number: int, _frame: FrameType | None) -> None:
        self.got = self.got or number

    def __enter__(self) -> _Stops:
        if threading.current_thread() is threading.main_thread():  # Python sets handlers nowhere else
            self.taken = [number for number, default in STOPS.items() if signal.getsignal(number) == default]
            for number in self.taken:
                signal.signal(number, self._note)
        return self

    def __exit__(self, *_exc: object) -> None:
        for number in self.taken:
            signal.signal(number, STOPS[number])
        if self.got:
            raise KeyboardInterrupt if self.got == signal.SIGINT else SystemExit(128 + self.got)


def _signal_group(proc: subprocess.Popen[str], number: int) -> bool:
    """Signal the command's process group (0 only looks); False when no program of it is left."""
    try:
        os.killpg(proc.pid, number)
    except (ProcessLookupError, PermissionError):  # why: none is left, or (macOS: EPERM) only ended ones are
        return False
    return True


def _ended_whole(proc: subprocess.Popen[str]) -> bool:
    """Whether the whole group ended within STOP_GRACE_SECONDS: a wrapper may die before its child has cleaned up."""
    end = time.monotonic() + STOP_GRACE_SECONDS
    while proc.poll() is None or _signal_group(proc, 0):  # poll() reaps the first program, else it counts as left
        if time.monotonic() >= end:
            return False
        time.sleep(LOOK_SECONDS)
    return True


def _output(proc: subprocess.Popen[str], timeout: float, stops: _Stops) -> tuple[str, str]:
    """The command's output; TimeoutExpired at its limit, or as soon as this process is told to stop."""
    end = time.monotonic() + timeout
    while not stops.got and (left := end - time.monotonic()) > 0:
        try:
            return proc.communicate(timeout=min(left, LOOK_SECONDS))
        except subprocess.TimeoutExpired:  # why: only this look ended; communicate() keeps what it read
            continue
    raise subprocess.TimeoutExpired(proc.args, timeout)


def run_whole(argv: list[str], cwd: Path, timeout: float,
              env: Mapping[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` with captured text output, except that at the time limit, or when this process gets one of
    STOPS, the whole process group is stopped: SIGTERM, then SIGKILL for what is left after STOP_GRACE_SECONDS. Not
    covered: a SIGKILL of this process, a stop that is ignored or has its own handler, calls off the main thread."""
    with _Stops() as stops, subprocess.Popen(argv, cwd=str(cwd), env=env, stdout=subprocess.PIPE, text=True,
                                             stderr=subprocess.PIPE, start_new_session=True) as proc:
        try:
            out, err = _output(proc, timeout, stops)
        except BaseException:
            _signal_group(proc, signal.SIGTERM)
            if not _ended_whole(proc):
                _signal_group(proc, signal.SIGKILL)  # before the print: the terminal may be gone
                print(f"agent-pytest: `{' '.join(argv[:4])} ...` did not end {STOP_GRACE_SECONDS:g} s after its stop: "
                      "killed", file=sys.stderr, flush=True)
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)
