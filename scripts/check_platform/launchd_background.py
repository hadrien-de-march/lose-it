"""``host`` row ``host_launchd_background``: does a loaded launchd job of hstack or of this repository run in the
``Background`` class?

macOS runs a ``Background`` job below all other work. On a loaded host such a job does not finish: on 2026-12-23, at
load 300, the hourly storage reading ``com.hstack.actor-budgets-storage`` timed out at 60 s and 120 s for hours in
``Background``, and its three reads ended in under 5 s once it ran as ``Interactive``. No row said so. A repository's
own jobs starve the same way: on 2026-12-30 the clean-up job of one had 2 s of processor time in 12 minutes, a week
after its installer had been corrected, because nobody had run the installer again.

The jobs read are the ``com.hstack.*`` ones and this repository's, with or without a schedule: those whose plist in
``~/Library/LaunchAgents`` starts in its checkout or names it, and those whose label begins with
``scheduled_jobs.label_prefix`` of `.hstack.yaml`. A job that must yield to all other work is named in
``scheduled_jobs.background_by_design``: its class is then no finding.

One row, read-only (``launchctl list`` and ``launchctl print``, and the plist of a failed job; it never loads, restarts
or changes a job). The class is the one launchd RUNS the job in (``spawn type``), not the plist's on disk: an edited
plist changes nothing until the job is loaded again.

- NA off macOS (no command is run), and when no such job is loaded;
- FAIL when a ``Background`` job's last run failed;
- WARN when a ``Background`` job's last run did not fail, and when a job whose plist declares no ``ProcessType``
  (launchd's default class, throttled under load too) failed its last run. A job with no class whose runs end well is
  not named. A run ended by signal N (``last terminating signal``, printed instead of ``last exit code``) reads as
  exit 128 + N; a stop by SIGTERM (exit 143) of a job that runs again now is a restart, not a failure. Nor is a
  deferral (exit 75). A job's ``scheduled_jobs.ok_exits`` replace 0 as its good codes, as in its ``scheduled_job/``
  row;
- UNKNOWN when ``launchctl`` cannot answer, or a job's class, last exit or plist, or the ``scheduled_jobs`` block
  cannot be read: each is named, and the row is never PASS while one is unread;
- PASS otherwise, with the number of jobs read.
"""

from __future__ import annotations

import os
import platform
import plistlib
import re
import shutil
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from check_platform import scheduled_jobs_config
from check_platform.context import Context, guarded, run_command
from check_platform.daemon_logs import STOPPED, printed_last_run
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status
from check_platform.scheduled_jobs_config import Settings
from check_platform.scheduled_jobs_found import own_labels
from check_platform.scheduled_jobs_state import DEFERRED, OK
from check_platform.shared_checkout import main_root

SECTION = "host"
PLACE: Final = 200
ROW = "host_launchd_background"
PREFIX = "com.hstack."
TARGET: Final = ("no loaded launchd job of hstack or of this repository runs in the Background class, except those of "
                 "scheduled_jobs.background_by_design, and none without a class fails")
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

    def failed(self, good: Collection[int] = OK) -> bool:
        """Whether its last run failed; ``good`` are the exit codes that say the job did its work."""
        if self.last_exit is None or self.last_exit == DEFERRED or self.last_exit in good:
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


def loaded_labels(own: Collection[str], prefixes: tuple[str, ...]) -> list[str]:
    """Every loaded label of this user's session that is in ``own`` or begins with one of ``prefixes``."""
    code, out = _launchctl("list")
    lines = out.splitlines()
    if code != 0 or not lines or lines[0].split() != ["PID", "Status", "Label"]:
        raise MeasureError("launchctl list", f"exit {code}, not the `PID Status Label` table: {out[:80]!r}")
    labels = (line.split("\t")[-1].strip() for line in lines[1:])
    return sorted(label for label in labels if label.startswith(prefixes) or label in own)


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


def finding(job: Job, settings: Settings) -> tuple[Status, str] | None:
    """What is wrong with the job's class, None when nothing is."""
    failed = job.failed(settings.ok_exits.get(job.label, OK))
    ended = "never ended a run" if job.last_exit is None else f"last exit {job.last_exit}"
    if job.spawn_type == "background" and job.label not in settings.background_by_design:
        return (Status.FAIL if failed else Status.WARN), f"{job.label} (Background, {ended})"
    if job.spawn_type == "daemon" and failed and _declares_no_class(job):
        return Status.WARN, f"{job.label} (no ProcessType, {ended})"
    return None


def _own(ctx: Context) -> tuple[set[str], Settings, list[str]]:
    """(this repository's job labels, its settings, what could not be read of the two). Each is read by itself: a block
    that cannot be read hides no job, and a folder that cannot be read hides no ``com.hstack.*`` job."""
    settings, labels, unread = Settings(), set[str](), list[str]()
    try:
        settings = scheduled_jobs_config.load(ctx.repo_root / ".hstack.yaml")
    except MeasureError as exc:
        unread.append(f"the settings: {exc}")
    try:
        labels, broken = own_labels(ctx.home / "Library" / "LaunchAgents", {ctx.repo_root, main_root(ctx)})
        unread += broken
    except MeasureError as exc:
        unread.append(f"this repository's own jobs: {exc}")
    return labels, settings, unread


def _survey(labels: list[str], settings: Settings) -> tuple[list[tuple[Status, str]], list[str], int]:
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
            seen = finding(job, settings)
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
                     "gui/$UID/<label>` and `launchctl bootstrap gui/$UID <plist>`; unload a job nobody needs any "
                     "more, and name one that must yield in `scheduled_jobs.background_by_design`")
    if unread:
        steps.append("run `launchctl print gui/$UID/<label>` for each unread job and read what it answers; repair or "
                     "remove each plist, and repair the settings, named as not read")
    return "; ".join(steps)


def _measure(ctx: Context) -> Row:
    own, settings, unread = _own(ctx)
    prefixes = (PREFIX, settings.label_prefix) if settings.label_prefix else (PREFIX,)
    found, silent, read = _survey(loaded_labels(own, prefixes), settings)
    unread += silent
    if not read and not unread:
        return Row(ROW, SECTION, Status.NA, f"no {PREFIX}* job and none of this repository is loaded here", TARGET,
                   EVIDENCE)
    failed = any(status is Status.FAIL for status, _ in found)
    named = "; ".join(text for _, text in sorted(found, key=lambda item: item[0] is not Status.FAIL))
    unread_text = f"{len(unread)} not read: {'; '.join(unread)}" if unread else ""
    value = "; ".join(part for part in (named, unread_text) if part)
    if not value:
        return Row(ROW, SECTION, Status.PASS, f"{read} loaded jobs read, none in Background unless it is meant to be",
                   TARGET, EVIDENCE)
    status = Status.FAIL if failed else Status.UNKNOWN if unread else Status.WARN
    return Row(ROW, SECTION, status, value[:VALUE_CHARS], TARGET, EVIDENCE, action=_action(bool(found), bool(unread)))


def collect(ctx: Context, *, system: Callable[[], str] = platform.system) -> list[Row]:
    """The row; off macOS it is NA and runs no command."""
    host = system()
    if host != "Darwin":
        return [Row(ROW, SECTION, Status.NA, f"launchd is macOS only; this host is {host}", TARGET)]
    return guarded(ROW, SECTION, TARGET, lambda: _measure(ctx))
