"""``daemons`` rows ``scheduled_job/<label>``: when did each scheduled launchd job of this repository last SUCCEED?

Programme qtp-reference-2026-12, row retire-check-platform, ported from the reference's ``scheduled_jobs``. The
``daemons`` rows grade the units a repository lists. An audit of the reference on 2026-12-23 found five jobs dead for up
to 40 days that nobody had listed. Here the jobs are found on the host: every LaunchAgent with a schedule that starts in
this repository's checkout or names a file under it. The knobs are in :mod:`scheduled_jobs_config`.

launchd keeps no date of a job's last success, only a run count and the last exit code. Each board run compares them
with what the one before stored (``scheduled-jobs.json`` in the board's state folder): a count that moved with a good
exit code is a new success, dated by the job's log when it was written since, else by this reading. After a gap longer
than the job's limit only the log can date it, and a run in progress is writing that log: the board then waits for the
run to end (:func:`_let_runs_end`). A run can also take longer than the job's period: :func:`at_work`.

* FAIL: a ``required`` job is not installed, a job is installed but not loaded, its last success is older than twice
  its period (never under two hours), none was read for that long, or its newest run failed and none ever was. A run
  in progress that began inside that limit has the same time again to end;
* WARN: its newest run failed, inside that limit. Exit 75 is a deferral and changes nothing;
* UNMEASURED: no success is dated yet and the limit has not passed since the first reading;
* UNKNOWN: a plist, ``launchctl``, a job's log or the state file cannot be read. Without the state file
  (``scheduled_jobs/state``) no success is dated, and what launchd and the plists say by themselves is still graded.

A ``--offline`` board reads nothing here: one NA row. Read-only on launchd.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

from check_platform import scheduled_jobs_config
from check_platform.context import Context, guarded, parse_instant, run_command, state_dir
from check_platform.daemon_logs import printed_last_run
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status, unknown_row
from check_platform.scheduled_jobs_config import Settings
from check_platform.scheduled_jobs_found import Job, installed
from check_platform.scheduled_jobs_state import NAME, Reading, Record, kept, limit, load
from check_platform.shared_checkout import main_root

SECTION: Final = "daemons"
PLACE: Final = 20
ROW: Final = "scheduled_jobs"
STATE_ROW: Final = "scheduled_jobs/state"
PREFIX: Final = "scheduled_job/"
TARGET: Final = "every scheduled job of this repository can be read on this host"
RUNS: Final = re.compile(r"^\truns = (\d+)", re.MULTILINE)
PID: Final = re.compile(r"^\tpid = (\d+)", re.MULTILINE)
#: ``launchctl print``: no such service.
NOT_LOADED: Final = (3, 113)
#: How often, and how many seconds apart, jobs caught in the middle of a run are looked at: 30 s at most in all.
LOOKS: Final = 10
PAUSE: Final = 3.0


def run_started(pid: int | None) -> datetime | str:
    """When process ``pid`` of a run in progress started, in whole seconds, or as text why it cannot be read."""
    if pid is None:
        return "launchctl calls the job running and names no process"
    try:
        proc = run_command(["env", "LC_ALL=C", "TZ=UTC", "ps", "-o", "lstart=", "-p", str(pid)], timeout=30.0)
        if proc.returncode != 0:
            return f"ps of process {pid} exited {proc.returncode}: {proc.stderr.strip()[-99:] or 'it is gone'}"
        return datetime.strptime(" ".join(proc.stdout.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=UTC)
    except (MeasureError, ValueError) as exc:
        return f"ps of process {pid}: {exc}"


def read_job(label: str) -> Reading:
    """The reading a row is graded by: :func:`look_at`, and for a run in progress when it started."""
    reading = look_at(label)
    return replace(reading, started=run_started(reading.pid)) if reading.running else reading


def look_at(label: str) -> Reading:
    """What launchd holds of ``label`` now; an answer without a run count raises."""
    program = shutil.which("launchctl")
    if program is None:
        raise MeasureError("launchctl", "launchctl is not on this host's PATH")
    target = f"gui/{os.getuid()}/{label}"
    proc = run_command([program, "print", target], timeout=30.0)
    if proc.returncode in NOT_LOADED:
        return Reading(False)
    runs = RUNS.search(proc.stdout)
    if proc.returncode != 0 or runs is None:
        raise MeasureError(f"launchctl print {target}",
                           f"exit {proc.returncode}, no run count: {(proc.stderr or proc.stdout).strip()[-200:]}")
    if int(runs.group(1)) == 0:
        return Reading(True)
    last_exit, running = printed_last_run(proc.stdout, target)
    pid = PID.search(proc.stdout)
    return Reading(True, int(runs.group(1)), running, last_exit, pid=int(pid.group(1)) if pid else None)


def _hours(span: timedelta) -> str:
    return f"{span.total_seconds() / 3600:g} h"


def _unloaded_row(job: Job) -> Row:
    return Row(PREFIX + job.label, SECTION, Status.FAIL, "installed but not loaded: it never runs",
               "every installed scheduled job is loaded", (f"launchctl print gui/<uid>/{job.label}", str(job.plist)),
               f"load it: `launchctl bootstrap gui/$UID {job.plist}`, or remove the plist if it is retired")


def grade(ctx: Context, job: Job, record: Record) -> Row:
    """The row of a loaded job."""
    row_id, bound = PREFIX + job.label, limit(job)
    target = f"last success within {_hours(bound)} (its period is {_hours(job.period)})"
    logs = ", ".join(str(path) for path in job.logs) or "no log (its plist declares none)"
    done = parse_instant(record.succeeded_at) if record.succeeded_at else None
    first = parse_instant(record.first_seen)
    said = f"last succeeded {ctx.when(done)}" if done else f"no success read since {ctx.when(first)}"
    failed = record.failed_exit is not None
    if failed:
        said += f"; its newest run failed (exit {record.failed_exit})"
    evidence = (f"launchctl print gui/<uid>/{job.label}", f"log: {logs}")
    action = f"read {logs}, fix the cause of the newest failure, and confirm that the next run succeeds"
    late = ctx.now - (done or first) > bound
    if late or (failed and done is None):
        status = Status.FAIL
    elif failed:
        status = Status.WARN
    elif done is None:
        status, action = Status.UNMEASURED, "none yet: the next success is dated; past the limit without one, it FAILs"
    else:
        status, action = Status.PASS, ""
    return Row(row_id, SECTION, status, said[:VALUE_CHARS], target, evidence, action)


def at_work(ctx: Context, job: Job, record: Record, started: datetime | str | None) -> Row:
    """The row of a loaded job whose run in progress began at ``started``. A job that is late only because that run is
    not over PASSes: the run began within the limit of the last success and is itself no older than the limit. A run
    that hangs, a newest run that failed and runs that only defer stay as graded. A start that cannot be read changes no
    grade and is named in the evidence."""
    row = grade(ctx, job, record)
    if isinstance(started, str):
        return replace(row, evidence=(*row.evidence, f"the start of its run in progress cannot be read: {started}"))
    if started is None or row.status is not Status.FAIL or record.failed_exit is not None or not record.succeeded_at:
        return row
    if max(started - parse_instant(record.succeeded_at), ctx.now - started) > limit(job):
        return row
    said = f"a run is at work since {ctx.when(started)}; {row.value}"
    return replace(row, status=Status.PASS, value=said[:VALUE_CHARS], action="")


def _absent_row(label: str) -> Row:
    return Row(PREFIX + label, SECTION, Status.FAIL, "required, and not installed on this host: it never runs",
               "every job of scheduled_jobs.required is installed", (f"~/Library/LaunchAgents/{label}.plist",),
               "install it with the installer the repository ships for it, or take it out of scheduled_jobs.required")


def _dated(ctx: Context, known: list[Job], readings: Mapping[str, Reading], settings: Settings) -> list[Row]:
    """The rows that need the last board's readings: when each loaded job last succeeded."""
    records, undated = kept(ctx, known, readings, settings.ok_exits)
    return [unknown_row(PREFIX + job.label, SECTION, "the job's logs can be read", undated[job.label])
            if job.label in undated else at_work(ctx, job, records[job.label], readings[job.label].started)
            for job in known if readings[job.label].loaded]


def _history(ctx: Context) -> Mapping[str, Record]:
    """What the last board kept. A file that cannot be read is no history here: the ``STATE_ROW`` row names it."""
    try:
        return load(state_dir(ctx.board, ctx.home) / NAME)
    except MeasureError:
        return {}


def _read_each(labels: Sequence[str], read: Callable[[str], Reading],
               failed: dict[str, MeasureError]) -> dict[str, Reading]:
    """What launchd says of each label now. One it fails to answer for goes to ``failed`` and is not asked again."""
    readings: dict[str, Reading] = {}
    for label in labels:
        if label in failed:
            continue
        try:
            readings[label] = read(label)
        except MeasureError as exc:
            failed[label] = exc
    return readings


def _let_runs_end(ctx: Context, jobs: Sequence[Job], look: Callable[[Sequence[str]], Mapping[str, Reading]],
                  pause: Callable[[float], None]) -> None:
    """Wait for the runs in progress that hide a last success: the last board is further back than the job's limit, and
    the log is the present run's. It comes before the first reading that is graded, since a reading kept over a wait
    would be paired with the log of a later run. A run that outlasts the wait is read as it is: a hung job FAILs."""
    history = _history(ctx)
    hidden = [job.label for job in jobs if job.label in history
              and ctx.now - parse_instant(history[job.label].observed_at) > limit(job)]
    for _ in range(LOOKS):
        if not any(reading.running for reading in look(hidden).values()):
            return
        pause(PAUSE)


def _rows(ctx: Context, read: Callable[[str], Reading], look: Callable[[str], Reading],
          pause: Callable[[float], None]) -> list[Row]:
    agents = ctx.home / "Library" / "LaunchAgents"
    settings = scheduled_jobs_config.load(ctx.repo_root / ".hstack.yaml")
    jobs, labels, unread = installed(agents, {ctx.repo_root, main_root(ctx)}, settings.period)
    failed: dict[str, MeasureError] = {}
    _let_runs_end(ctx, jobs, lambda hidden: _read_each(hidden, look, failed), pause)
    readings = _read_each([job.label for job in jobs], read, failed)
    rows = [unknown_row(PREFIX + label, SECTION, "launchctl says how the job's last run ended", exc)
            for label, exc in failed.items()]
    known = [job for job in jobs if job.label in readings]
    rows += [_unloaded_row(job) for job in known if not readings[job.label].loaded]
    rows += guarded(STATE_ROW, SECTION, TARGET, lambda: _dated(ctx, known, readings, settings))
    rows += [_absent_row(label) for label in settings.required if label not in labels]
    if unread:
        rows.append(Row(ROW, SECTION, Status.UNKNOWN, "; ".join(unread)[:VALUE_CHARS], TARGET, (),
                        "repair or remove the plist named here"))
    return rows or [Row(ROW, SECTION, Status.NA, "no scheduled job of this repository on this host", TARGET)]


def collect(ctx: Context, *, read: Callable[[str], Reading] = read_job, look: Callable[[str], Reading] = look_at,
            system: Callable[[], str] = platform.system, pause: Callable[[float], None] = time.sleep) -> list[Row]:
    if ctx.offline or system() != "Darwin":
        why = "offline: launchd is not read" if ctx.offline else f"launchd is macOS only; this host is {system()}"
        return [Row(ROW, SECTION, Status.NA, why, TARGET)]
    return guarded(ROW, SECTION, TARGET, lambda: _rows(ctx, read, look, pause))
