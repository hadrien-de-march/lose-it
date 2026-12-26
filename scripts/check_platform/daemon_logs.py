"""Readers of the ``daemons`` section (hstack#4408): a log's tail, the merge janitor's ticks, ``launchctl print``.

Read-only by construction: the only program run is ``launchctl print``, which loads, unloads, kicks and
restarts nothing. Every read that cannot answer raises :class:`MeasureError`, so the row reads UNKNOWN
(operator rule 2026-11-15: a failed read is never green).

The tick markers are the ones ``scripts/merge-janitor-tick.sh`` writes: a header
``=== <prefix>-merge-janitor tick <UTC instant> (pid N) ===``, then ``=== tick OK <UTC instant> ===`` on a
success, ``=== tick OK (deferred: <why>) <UTC instant> ===`` when a spent GitHub bucket put it off, or a line
carrying ``merge-janitor-tick FAILED`` on a failure. A tick with none of them (a lock skip, or one still running)
has no outcome and is not graded.
"""

from __future__ import annotations

import itertools
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from check_platform.context import parse_instant, run_command
from check_platform.rows import MeasureError

#: How much of a log's end is read: about 600 merge-janitor ticks, enough to measure a long failure streak.
TAIL_BYTES = 4 * 1024 * 1024
TICK_HEADER = re.compile(r"^=== \S*merge-janitor tick (\S+) \(pid \d+\) ===$")
TICK_OK = re.compile(r"^=== tick OK (?:\(deferred: ([^)]+)\) )?\S+ ===$")
TICK_FAILED = "merge-janitor-tick FAILED"
#: A result line that names one of these words is a failure.
FAILURE_WORD = re.compile(r"\b(FAILED|FATAL)\b")
#: The job's own last-run lines (one tab: never a nested block's). When launchd stopped the job's previous run with a
#: signal (a deploy's restart sends SIGTERM), ``launchctl print`` carries no ``last exit code`` line, only
#: ``last terminating signal = Terminated: 15``.
LAST_RUN = re.compile(r"^\t(last exit code|last terminating signal) = (.+?)\s*$", re.MULTILINE)
RUNNING = re.compile(r"^\tstate = running\s*$", re.MULTILINE)
_SIGNAL_NUMBER = re.compile(r":\s*(\d+)$")
#: A run ended by signal N reads as exit 128 + N, the shell's convention: SIGTERM is 143, SIGKILL 137.
SIGNALLED = 128
#: 128 + SIGTERM: how a stopped job's exit reads.
STOPPED = SIGNALLED + 15
NOT_LOADED = "Could not find service"
OK, FAILED = "OK", "FAILED"


@dataclass(frozen=True)
class LogTail:
    """The last lines of a log; ``truncated`` when the file is longer than what was read."""

    lines: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class Tick:
    """One merge-janitor tick: when it started, how it ended (``None``: no outcome), its error line, and why it was
    deferred when it was."""

    started: datetime
    outcome: str | None = None
    error: str = ""
    deferred: str = ""


def read_tail(path: Path, limit: int = TAIL_BYTES) -> LogTail:
    """The last ``limit`` bytes of ``path`` as lines; an unreadable file is a named failure."""
    try:
        with path.open("rb") as handle:
            size = handle.seek(0, os.SEEK_END)
            handle.seek(max(0, size - limit))
            data = handle.read()
    except OSError as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}") from exc
    lines = data.decode("utf-8", errors="replace").splitlines()
    truncated = size > limit
    # A cut tail starts mid-line: that first fragment is not a line of the log.
    return LogTail(tuple(lines[1:] if truncated else lines), truncated)


def _ended(tick: Tick, line: str) -> Tick:
    if tick.outcome is not None:
        return tick
    ended = TICK_OK.match(line)
    if ended:
        return Tick(tick.started, OK, deferred=ended.group(1) or "")
    if TICK_FAILED in line:
        return Tick(tick.started, FAILED, line.strip())
    return tick


def janitor_ticks(lines: Sequence[str], path: Path) -> list[Tick]:
    """Every tick the lines hold, oldest first; a header whose instant does not parse is a named failure."""
    ticks: list[Tick] = []
    for line in lines:
        header = TICK_HEADER.match(line)
        if header:
            try:
                ticks.append(Tick(parse_instant(header.group(1))))
            except ValueError as exc:
                raise MeasureError(f"read {path}", f"tick header {line!r}: {exc}") from exc
        elif ticks:
            ticks[-1] = _ended(ticks[-1], line)
    return ticks


def failure_streak(finished: Sequence[Tick]) -> list[Tick]:
    """The failed ticks at the end of ``finished`` (ticks with an outcome), oldest first."""
    streak: list[Tick] = []
    for tick in reversed(finished):
        if tick.outcome != FAILED:
            break
        streak.append(tick)
    return streak[::-1]


def deferred_streak(finished: Sequence[Tick]) -> list[Tick]:
    """The deferred ticks at the end of ``finished``, oldest first."""
    return list(itertools.takewhile(lambda tick: bool(tick.deferred), reversed(finished)))[::-1]


def newest_result(lines: Sequence[str], pattern: str) -> str | None:
    """The newest line matching ``pattern`` (a unit's result lines), stripped; ``None`` when none does."""
    compiled = re.compile(pattern)
    for line in reversed(lines):
        if compiled.search(line):
            return line.strip()
    return None


def detail_since_success(lines: Sequence[str], result_pattern: str, detail_pattern: str) -> str | None:
    """The newest line matching ``detail_pattern``, from its match on, among the lines after the newest result
    line that names no failure word; ``None`` when there is none, so a detail from before a success never
    explains a later failure."""
    result, detail = re.compile(result_pattern), re.compile(detail_pattern)
    for line in reversed(lines):
        found = detail.search(line)
        if found:
            return line[found.start():].strip()
        if result.search(line) and not FAILURE_WORD.search(line):
            return None
    return None


def launchctl_last_run(label: str) -> tuple[int | None, bool]:
    """(last exit, running) of ``label`` in this user's GUI domain, read by ``launchctl print``; see
    :func:`printed_last_run`.

    Raises :class:`MeasureError` when ``launchctl`` is absent (not macOS), the unit is not loaded, or the
    answer carries no parseable last exit (``last exit code`` or ``last terminating signal``).
    """
    launchctl = shutil.which("launchctl")
    if launchctl is None:
        raise MeasureError("launchctl print", "launchctl is not on this host's PATH (launchd units are macOS only)")
    target = f"gui/{os.getuid()}/{label}"
    proc = run_command([launchctl, "print", target], timeout=30.0)
    answer = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        detail = "not loaded" if NOT_LOADED in answer else f"exit {proc.returncode}"
        raise MeasureError(f"launchctl print {target}", f"{detail}: {answer[-200:]}")
    return printed_last_run(proc.stdout, target)


def printed_last_run(answer: str, target: str) -> tuple[int | None, bool]:
    """(last exit, running) of a ``launchctl print`` answer; the exit is ``None`` when the job never exited.

    A ``last exit code`` line wins; without one, ``last terminating signal`` reads as 128 + its number. An answer
    with neither, or with one that does not parse, raises :class:`MeasureError` naming ``target``.
    """
    lines: dict[str, str] = {}
    for key, value in LAST_RUN.findall(answer):
        lines.setdefault(key, value)
    running = RUNNING.search(answer) is not None
    if "last exit code" in lines:
        return _exit_code(lines["last exit code"], target), running
    signal = lines.get("last terminating signal")
    if signal is None:
        raise MeasureError(f"launchctl print {target}",
                           "no `last exit code = ...` line, and no `last terminating signal = ...` line")
    number = _SIGNAL_NUMBER.search(signal)
    if number is None:
        raise MeasureError(f"launchctl print {target}", f"unparseable last terminating signal {signal!r}")
    return SIGNALLED + int(number.group(1)), running


def _exit_code(text: str, target: str) -> int | None:
    if text == "(never exited)":
        return None
    code = re.match(r"-?\d+", text)
    if code is None:
        raise MeasureError(f"launchctl print {target}", f"unparseable last exit code {text!r}")
    return int(code.group(0))
