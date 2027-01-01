"""What the board remembers of each scheduled job between two runs (``scheduled-jobs.json`` in its state folder).

launchd says how often a job ran and how its last run ended, never when it last succeeded. :func:`observe` dates a
success from two readings, when the exit code says the job did its work: by a log written since the older one, else by
a run count that moved.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

from check_platform.context import Context, parse_instant, state_dir
from check_platform.rows import MeasureError
from check_platform.scheduled_jobs_found import Job
from check_platform.state_lock import locked

NAME: Final = "scheduled-jobs.json"
#: sysexits EX_TEMPFAIL, which a job answers when it defers (a held lock, a quiet window, a spent budget).
DEFERRED: Final = 75
#: The archived board reads the jobs about once an hour, so a shorter period is never judged on less than two readings.
SAMPLE: Final = timedelta(hours=1)
OK: Final = frozenset({0})


@dataclass(frozen=True)
class Reading:
    """One ``launchctl print``: the runs since the job was loaded, and how the newest finished one ended.

    ``pid`` is the process of the run in progress, ``None`` when launchd names none. ``started`` is that run's start, or
    as text why it cannot be read; ``None`` when no run is in progress, or when nobody asked for it."""

    loaded: bool
    runs: int = 0
    running: bool = False
    last_exit: int | None = None
    started: datetime | str | None = None
    pid: int | None = None

    @property
    def completed(self) -> int:
        return self.runs - (1 if self.running else 0)


@dataclass(frozen=True)
class Record:
    """What is kept per job; the instants are ISO-8601 with their zone."""

    first_seen: str
    observed_at: str
    completed: int
    succeeded_at: str | None = None
    failed_exit: int | None = None


def limit(job: Job) -> timedelta:
    """Twice the job's period, and never under two readings of the board."""
    return 2 * max(job.period, SAMPLE)


def _log_written(job: Job) -> datetime | None:
    """When the job last wrote a log; None when none exists yet. A log that cannot be read raises."""
    stamps = []
    for path in job.logs:
        try:
            stamps.append(path.stat().st_mtime)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise MeasureError(f"stat {path}", f"{type(exc).__name__}: {exc}") from exc
    return datetime.fromtimestamp(max(stamps), UTC) if stamps else None


def observe(job: Job, reading: Reading, old: Record | None, now: datetime, ok: frozenset[int] = OK) -> Record:
    """The job's record after ``reading``. A success already counted keeps its date; the FIRST reading of a job dates
    its success only by a log written inside the limit, since launchd does not say when the run was. A record another
    board wrote after ``now`` stays: this reading is the older one. ``now`` is the board's start and the job is read
    later, so a log can be newer than ``now``: with a count that moved, that success is dated ``now``."""
    if old is not None and parse_instant(old.observed_at) > now:
        return old
    seen = now.isoformat()
    deferred = reading.completed == 0 or reading.last_exit == DEFERRED  # also when the job's ok_exits name 75
    succeeded = not deferred and reading.last_exit in ok
    failed = (old.failed_exit if old else None) if deferred else None if succeeded else reading.last_exit
    new = (Record(seen, seen, reading.completed, failed_exit=failed) if old is None
           else replace(old, observed_at=seen, completed=reading.completed, failed_exit=failed))
    if not succeeded:
        return new
    written = None if reading.running else _log_written(job)  # a run in progress is writing the log now
    since = now - limit(job) if old is None else parse_instant(old.observed_at)
    moved = old is not None and old.completed != reading.completed
    if written is not None and written > now and moved:  # without a new run it is a clock ahead, not a success
        written = now
    if written is not None and since < written <= now:  # also with the same count: a reload starts it again from 0
        return replace(new, succeeded_at=written.isoformat())
    # Between two readings further apart than the limit, the success can be too old: without a log it is not dated.
    undated = not moved or now - since > limit(job)
    return new if undated else replace(new, succeeded_at=seen)


def load(path: Path) -> dict[str, Record]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))  # fresh-read: each record carries its own instants
        return {label: Record(**fields) for label, fields in raw.items()}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise MeasureError(f"read {path}", f"{type(exc).__name__}: {exc}; move it aside to start new readings") from exc


def _save(path: Path, records: Mapping[str, Record]) -> None:
    partial = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        partial.write_text(json.dumps({label: asdict(record) for label, record in sorted(records.items())}, indent=1),
                           encoding="utf-8")
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def kept(ctx: Context, jobs: Sequence[Job], readings: Mapping[str, Reading],
         ok_exits: Mapping[str, frozenset[int]]) -> tuple[dict[str, Record], dict[str, MeasureError]]:
    """Every record after this board's readings, saved, and why a job could not be dated: that one, like a job not
    read this time or not loaded, keeps the record it had. A log two jobs write dates neither: it can be the other's."""
    path = state_dir(ctx.board, ctx.home) / NAME
    writers = Counter(log for job in jobs for log in job.logs)
    undated: dict[str, MeasureError] = {}
    with locked(path.parent):
        records = load(path)
        for job in jobs:
            if not readings[job.label].loaded:  # its count of 0 would make the old runs look new after a reload
                continue
            alone = replace(job, logs=tuple(log for log in job.logs if writers[log] == 1))
            try:
                records[job.label] = observe(alone, readings[job.label], records.get(job.label), ctx.now,
                                             ok_exits.get(job.label, OK))
            except MeasureError as exc:
                undated[job.label] = exc
        _save(path, records)
    return records, undated
