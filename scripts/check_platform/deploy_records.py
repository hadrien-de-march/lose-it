"""What the ``deploy`` template group records on this machine, for ``deploy_attempts`` and ``deploy_prepare_row``.

The writer is ``scripts/deploy_attempt_ledger.py`` of that group: a start line and an end line per run, in the
project's ``deploy.state_dir``. This board belongs to another group, so it reads the files itself: names and format
are checked against the writer in ``tests/test_deploy_attempt_ledger.py``.

A project without the group has no ``scripts/deploy_config.sh`` and its rows are NA. A line that is no record is a
named failure, never passed over. Only the last :data:`TAIL_BYTES` are read, and a reader is told from when on.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path

from check_platform.context import Context, parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "deploy"
CONFIG = "deploy_config.sh"
NO_GROUP = "this project does not deploy with hstack's template (`templates.deploy` is off)"
ATTEMPTS_NAME = "deploy-attempts.jsonl"
TICKS_NAME = "deploy-prepare-ticks.jsonl"
WINDOW = timedelta(hours=24)
#: More than a month of either file: a tick's two lines are about 400 bytes, 48 ticks a day.
TAIL_BYTES = 1024 * 1024
#: A process id is handed out again: past this age a living one no longer proves that the run it started goes on.
LONGEST_RUN = timedelta(hours=6)
_VALUE = re.compile(r"^(DEPLOY_[A-Z_]+)='([^']*)'$", re.MULTILINE)


@dataclass(frozen=True)
class Step:
    name: str
    outcome: str


#: What a record holds where no version was named.
NO_SHA = "-"


@dataclass(frozen=True)
class Run:
    """One start, with its end when there is one."""

    id: str
    start: datetime
    pid: int
    entry: str = ""
    parent: str | None = None
    end: datetime | None = None
    #: It ended after this reading began, so for this reading it still runs.
    ended_later: bool = False
    status: str = ""
    exit: int = 0
    sha: str = NO_SHA
    #: ``None``: the writer could not read the steps back.
    steps: tuple[Step, ...] | None = ()
    steps_seen: int = 0
    #: Refused or failed steps, and skipped ones, that ``steps`` had no room for.
    failed_dropped: int = 0
    skipped_dropped: int = 0

    @property
    def at(self) -> datetime:
        return self.end or self.start

    def alive(self, now: datetime) -> bool:
        """Whether a run without an end still goes on."""
        if self.end is not None:
            return False
        return self.ended_later or (now - self.start <= LONGEST_RUN and process_lives(self.pid))


@dataclass(frozen=True)
class Reading:
    path: Path
    runs: tuple[Run, ...]
    #: Set when older lines were not read: the start of the oldest run that was.
    cut: datetime | None = None

    def recent(self, now: datetime) -> list[Run]:
        """The runs that ended, or started and have no end, in the last 24 h, oldest first."""
        if self.cut is not None and self.cut > now - WINDOW:
            raise MeasureError(f"tail -c {TAIL_BYTES} {self.path}", "its last MiB does not reach back 24 h")
        return [run for run in self.runs if run.at >= now - WINDOW]


def process_lives(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # why: only a living process of another user refuses the signal
        return True
    return True


def settings(ctx: Context) -> dict[str, str] | None:
    """The deploy group's rendered values, or ``None`` for a project without the group."""
    path = ctx.scripts_dir / CONFIG
    try:
        return dict(_VALUE.findall(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise MeasureError(f"cat {path}", str(exc)) from exc


def setting(values: Mapping[str, str], name: str) -> str:
    if name not in values:
        raise MeasureError("hstack sync", f"scripts/{CONFIG} has no {name}")
    return values[name]


def not_applicable(row_id: str, target: str, why: str) -> Row:
    return Row(row_id, SECTION, Status.NA, why, target)


def read(ctx: Context, values: Mapping[str, str], name: str) -> Reading:
    """The runs of one ledger; none when the file is not there yet."""
    path = Path(setting(values, "DEPLOY_LOCK_STATE_DIR").replace("$HOME", str(ctx.home), 1)) / name
    try:
        with path.open("rb") as handle:
            skipped = max(0, handle.seek(0, os.SEEK_END) - TAIL_BYTES)
            handle.seek(skipped)
            text = handle.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return Reading(path, ())
    except OSError as exc:
        raise MeasureError(f"cat {path}", str(exc)) from exc
    lines = text.split("\n")[1 if skipped else 0:-1]  # a last line without its newline is still being written
    runs = _runs(path, [line for line in lines if line.strip()], ctx.now, whole=not skipped)
    return Reading(path, runs, (runs[0].start if runs else ctx.now) if skipped else None)


def _runs(path: Path, lines: list[str], now: datetime, *, whole: bool) -> tuple[Run, ...]:
    """The runs that had started by ``now``; what was written after it belongs to the next reading."""
    runs: dict[str, Run] = {}
    for line in lines:
        try:
            _add(runs, json.loads(line), now, whole=whole)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            why = f"{path} holds a line that is no record ({type(exc).__name__}: {exc}); take it out"
            raise MeasureError(f"grep -nF '{line[:80]}' {path}", why) from exc
    return tuple(sorted(runs.values(), key=lambda run: run.start))


def _add(runs: dict[str, Run], record: dict[str, object], now: datetime, *, whole: bool) -> None:
    kind, attempt, at = record["event"], str(record["attempt"]), parse_instant(str(record["at"]))
    if kind == "start":
        parent = record.get("parent")
        if at <= now:
            runs[attempt] = Run(attempt, at, _whole(record["pid"], least=1), str(record.get("entry", "")),
                                None if parent is None else str(parent))
    elif kind != "end":
        raise ValueError(f"unknown event {kind!r}")
    elif attempt in runs:
        runs[attempt] = _ended(runs[attempt], record, at) if at <= now else replace(runs[attempt], ended_later=True)
    elif at <= now and whole:
        raise ValueError(f"the end of {attempt} has no start")


def _ended(run: Run, record: dict[str, object], at: datetime) -> Run:
    listed = record.get("steps", [])
    if listed is not None and not isinstance(listed, list):
        raise ValueError("`steps` is no list")
    steps = None if listed is None else tuple(Step(str(step["step"]), str(step["outcome"])) for step in listed)
    return replace(run, end=at, status=str(record["status"]), exit=_whole(record["exit"], least=-(2**31)),
                   sha=str(record.get("sha", "-")), steps=steps, steps_seen=_whole(record.get("steps_seen", 0)),
                   failed_dropped=_whole(record.get("failed_dropped", 0)),
                   skipped_dropped=_whole(record.get("skipped_dropped", 0)))


def _whole(value: object, *, least: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not least <= value < 2**31:
        raise ValueError(f"{value!r} is no whole number from {least}")
    return value
