"""``host`` row ``host_launchd_background``: does a loaded hstack launchd job run in the ``Background`` class?

macOS runs a ``Background`` job below all other work. On a loaded host such a job does not finish: on 2026-12-23, at
load 300, the hourly storage reading ``com.hstack.actor-budgets-storage`` timed out at 60 s and 120 s for hours in
``Background``, and its three reads ended in under 5 s once it ran as ``Interactive``. No row said so.

One row, read-only (``launchctl list`` and ``launchctl print``, and the plist of a failed job; it never loads, restarts
or changes a job). The class is the one launchd RUNS the job in (``spawn type``), not the plist's on disk: an edited
plist changes nothing until the job is loaded again.

- NA off macOS (no command is run), and when no ``com.hstack.*`` job is loaded;
- FAIL when a ``Background`` job's last run failed;
- WARN when a ``Background`` job's last run did not fail, and when a job whose plist declares no ``ProcessType``
  (launchd's default class, throttled under load too) failed its last run. A job with no class whose runs end well is
  not named. A run ended by signal N (``last terminating signal``, printed instead of ``last exit code``) reads as
  exit 128 + N; a stop by SIGTERM (exit 143) of a job that runs again now is a restart, not a failure;
- UNKNOWN when ``launchctl`` cannot answer, or a job's class, last exit or plist cannot be read: the job is named, and
  the row is never PASS while one is unread;
- PASS otherwise, with the number of jobs read.
"""

from __future__ import annotations

import os
import platform
import plistlib
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded, run_command
from check_platform.daemon_logs import STOPPED, printed_last_run
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION = "host"
PLACE: Final = 200
ROW = "host_launchd_background"
PREFIX = "com.hstack."
TARGET: Final = "no loaded com.hstack.* job runs in launchd's Background class, and none without a class fails"
EVIDENCE = ("launchctl list", "launchctl print gui/<uid>/<label>")
# ``launchctl print``: no such service (the documented absent codes); the job was unloaded since the listing.
NOT_LOADED_CODES = (3, 113)
# One tab: the job's own fields, never those of a nested block.
_FIELD = re.compile(r"^\t(path|state|spawn type) = (.+?)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Job:
    """One loaded job as launchd reports it; ``last_exit`` is None when it never exited."""

    label: str
    spawn_type: str
    last_exit: int | None
    running: bool
    plist: str

    @property
    def failed(self) -> bool:
        if self.last_exit is None or self.last_exit == 0:
            return False
        return not (self.last_exit == STOPPED and self.running)


def _launchctl(*args: str) -> tuple[int, str]:
    program = shutil.which("launchctl")
    if program is None:
        raise MeasureError("launchctl", "launchctl is not on this host's PATH")
    proc = run_command([program, *args], timeout=30.0)
    if proc.returncode not in (0, *NOT_LOADED_CODES):
        raise MeasureError(f"launchctl {' '.join(args)}", f"exit {proc.returncode}: {proc.stderr.strip()[-200:]}")
    return proc.returncode, proc.stdout


def loaded_labels() -> list[str]:
    """Every loaded ``com.hstack.*`` label of this user's session."""
    code, out = _launchctl("list")
    lines = out.splitlines()
    if code != 0 or not lines or lines[0].split() != ["PID", "Status", "Label"]:
        raise MeasureError("launchctl list", f"exit {code}, not the `PID Status Label` table: {out[:80]!r}")
    labels = (line.split("\t")[-1].strip() for line in lines[1:])
    return sorted(label for label in labels if label.startswith(PREFIX))


def read_job(label: str) -> Job | None:
    """The job as launchd holds it now; None when it was unloaded since the listing."""
    target = f"gui/{os.getuid()}/{label}"
    code, out = _launchctl("print", target)
    if code != 0:
        return None
    fields: dict[str, str] = {}
    for key, value in _FIELD.findall(out):
        fields.setdefault(key, value)
    missing = [key for key in ("spawn type", "state") if key not in fields]
    if missing:
        raise MeasureError(f"launchctl print {target}", f"no `{missing[0]} = ...` line")
    last_exit, running = printed_last_run(out, target)
    return Job(label, fields["spawn type"].split(" (")[0], last_exit, running, fields.get("path", ""))


def _declares_no_class(job: Job) -> bool:
    """Whether the job's plist has no ``ProcessType``; ``Standard`` and an absent key are one spawn type."""
    try:
        with Path(job.plist).open("rb") as handle:
            loaded: object = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException) as exc:
        raise MeasureError(f"read {job.plist or 'the plist'}", f"{type(exc).__name__}: {exc}") from exc
    if not isinstance(loaded, dict):
        raise MeasureError(f"read {job.plist}", "it is not a dictionary")
    return "ProcessType" not in loaded


def finding(job: Job) -> tuple[Status, str] | None:
    """What is wrong with the job's class, None when nothing is."""
    ended = "never ended a run" if job.last_exit is None else f"last exit {job.last_exit}"
    if job.spawn_type == "background":
        return (Status.FAIL if job.failed else Status.WARN), f"{job.label} (Background, {ended})"
    if job.spawn_type == "daemon" and job.failed and _declares_no_class(job):
        return Status.WARN, f"{job.label} (no ProcessType, {ended})"
    return None


def _survey(labels: list[str]) -> tuple[list[tuple[Status, str]], list[str], int]:
    """(findings, unread jobs with their cause, jobs read): one unread job never hides what the others say, and a job
    unloaded since the listing is none of the three."""
    found: list[tuple[Status, str]] = []
    unread: list[str] = []
    read = 0
    for label in labels:
        try:
            job = read_job(label)
            if job is None:
                continue
            seen = finding(job)
        except MeasureError as exc:
            unread.append(f"{label}: {exc}")
            continue
        read += 1
        if seen is not None:
            found.append(seen)
    return found, unread, read


def _action(found: bool, unread: bool) -> str:
    """What to do: change the class of the named findings only, and look at the jobs nothing could be read of."""
    steps = []
    if found:
        steps.append("for each job named with its class (Background, or no ProcessType), set `ProcessType` to "
                     "`Interactive` in its plist (through its installer where it has one), then `launchctl bootout "
                     "gui/$UID/<label>` and `launchctl bootstrap gui/$UID <plist>`")
    if unread:
        steps.append("run `launchctl print gui/$UID/<label>` for each unread job and read what it answers")
    return "; ".join(steps)


def _measure() -> Row:
    found, unread, read = _survey(loaded_labels())
    if not read and not unread:
        return Row(ROW, SECTION, Status.NA, f"no {PREFIX}* job is loaded on this host", TARGET, EVIDENCE)
    failed = any(status is Status.FAIL for status, _ in found)
    named = "; ".join(text for _, text in sorted(found, key=lambda item: item[0] is not Status.FAIL))
    unread_text = f"{len(unread)} not read: {'; '.join(unread)}" if unread else ""
    value = "; ".join(part for part in (named, unread_text) if part)
    if not value:
        return Row(ROW, SECTION, Status.PASS, f"{read} loaded {PREFIX}* jobs read, none in Background", TARGET,
                   EVIDENCE)
    status = Status.FAIL if failed else Status.UNKNOWN if unread else Status.WARN
    return Row(ROW, SECTION, status, value[:VALUE_CHARS], TARGET, EVIDENCE, action=_action(bool(found), bool(unread)))


def collect(ctx: Context, *, system: Callable[[], str] = platform.system) -> list[Row]:
    """The row; off macOS it is NA and runs no command."""
    host = system()
    if host != "Darwin":
        return [Row(ROW, SECTION, Status.NA, f"launchd is macOS only; this host is {host}", TARGET)]
    return guarded(ROW, SECTION, TARGET, _measure)
