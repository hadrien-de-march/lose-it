#!/usr/bin/env python3
"""Run a script of the tested commit that may hang, for the launcher of ``gated-pytest.sh --remote``.

``agent_pytest_run.py`` runs the consumer's ``agent_pytest.teardown`` with it, after the tests. pytest's status is known
by then and still unpublished, so nothing the script does may keep the launcher waiting: neither a hang nor a program it
leaves behind that holds its output open.
Guard tests: tests/test_agent_pytest_teardown.py
"""

from __future__ import annotations

import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path

#: How long one look at the script waits for output before it asks whether the script has ended.
LOOK_SECONDS = 0.2


def _end_group(proc: subprocess.Popen[bytes]) -> None:
    """End every program of the script's process group; the script started a session, so the group is its own.
    PermissionError when only programs of another user are left in it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:  # why: none is left
        return
    except PermissionError as exc:
        if sys.platform == "darwin":  # why: macOS answers so when only ended programs are left
            return
        raise PermissionError(exc.errno, f"a program it left in process group {proc.pid} cannot be ended") from exc


def _show_until_ended(proc: subprocess.Popen[bytes], pipe: int, show: Callable[[bytes], object], end: float) -> bool:
    """Show what the script writes until it has ended and its output is read, or until ``end``; whether it has ended."""
    open_pipe, ended = True, False
    while True:
        if not ended and proc.poll() is not None:  # before the limit is read: it may end during the last look
            ended = True
            _end_group(proc)  # before the last reads: a program it left could write for ever
        look = min(LOOK_SECONDS, end - time.monotonic())
        if look <= 0:
            break
        if open_pipe and select.select([pipe], [], [], 0 if ended else look)[0]:
            chunk = os.read(pipe, 65_536)
            open_pipe = bool(chunk)
            show(chunk)
        elif ended:
            break
        elif not open_pipe:  # the script closed its output and still runs
            time.sleep(look)
    return ended


def run_limited(argv: list[str], cwd: Path, env: Mapping[str, str], show: Callable[[bytes], object],
                limit: float) -> int | None:
    """The exit status of ``argv``, whose output goes to ``show`` as it comes; None when it had not ended after
    ``limit`` seconds. In both cases no program of its process group that this user runs is left. OSError when it cannot
    start, or when it left only programs that this user cannot end."""
    with subprocess.Popen(argv, cwd=str(cwd), env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, start_new_session=True) as proc:
        try:
            if proc.stdout is None:
                raise OSError(f"the output pipe of {argv[0]} was not opened")
            ended = _show_until_ended(proc, proc.stdout.fileno(), show, time.monotonic() + limit)
        finally:
            if proc.returncode is None:  # else its group was ended with it, and its number may be another's by now
                _end_group(proc)
    return proc.returncode if ended else None
