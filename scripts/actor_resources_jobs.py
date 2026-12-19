"""The scheduled jobs of ``actor_resources.py``: the launchd agents declared in a LaunchAgents directory.

Strictly read-only. A plist is read with ``plutil -extract <key> ... -o -`` and nothing else (never ``-convert``,
``-replace`` or ``-insert``, which rewrite the file), and the live pid of each label comes from ``launchctl list``.
Nothing is loaded, unloaded, started or stopped.

A label maps to a repo through its program: the first of ``Program``, the ``ProgramArguments`` words and
``WorkingDirectory`` that is a path inside one of the repo roots. A job whose program sits in none of them keeps
its row with no repo. Only files named ``*.plist`` are jobs: a ``.plist.bak-...`` or ``.plist.retired-...`` copy
beside them is not loaded by launchd.

A plist whose ``plutil`` read does not finish within its deadline (a loaded host), or fails (malformed XML, an
unreadable ``ProgramArguments``), is skipped and named in ``unread``, with the cause: its processes are then
attributed as though it were not a job, and the measure says so. One bad third-party plist never blinds the budgets
of every actor. A ``launchctl list`` past its deadline, when the caller
asks for it (``pid_causes``), leaves every job listed with an unknown pid and its cause appended there: the job
processes cannot then be told apart, and the caller says which readings that leaves unmeasured.
"""
from __future__ import annotations

import json
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from actor_resources_procs import DeadlineError, MeasureError, Run, repo_of_path, run_tool

LAUNCHCTL_ARGV = ("launchctl", "list")
_ABSENT_KEY = "No value at that key path"
_WORKERS = 8


class PlistReadError(MeasureError):
    """One plist content or extraction failed (malformed XML, a wrongly typed value): that file is skipped. A tool
    that cannot start stays a plain ``MeasureError`` and stops the measure."""


@dataclass(frozen=True)
class Job:
    label: str
    plist: str
    program: tuple[str, ...]
    working_directory: str
    repo: str
    pid: int | None


def _extract(plist: Path, key: str, form: str, run: Run) -> str | None:
    """One key of a plist as text; None when the key is absent. Any other failure names the plist."""
    done = run(("plutil", "-extract", key, form, "-o", "-", str(plist)))
    if done.returncode == 0:
        return done.stdout.strip()
    message = (done.stdout + done.stderr).strip()
    if _ABSENT_KEY in message:
        return None
    raise PlistReadError(f"{plist}: `plutil -extract {key}` failed (exit {done.returncode}): {message[:200]}")


def _program(plist: Path, run: Run) -> tuple[str, ...]:
    words: list[str] = []
    single = _extract(plist, "Program", "raw", run)
    if single:
        words.append(single)
    listed = _extract(plist, "ProgramArguments", "json", run)
    if listed is None:
        return tuple(words)
    try:
        parsed: object = json.loads(listed)
    except ValueError as exc:
        raise PlistReadError(f"{plist}: ProgramArguments is not a JSON array: {listed[:120]!r}") from exc
    if not isinstance(parsed, list):
        raise PlistReadError(f"{plist}: ProgramArguments is not a JSON array: {listed[:120]!r}")
    for index, word in enumerate(parsed):
        if not isinstance(word, str):
            raise PlistReadError(f"{plist}: ProgramArguments[{index}] must be a string, got {type(word).__name__}")
        words.append(word)
    return tuple(words)


def read_plist(plist: Path, run: Run = run_tool) -> tuple[str, tuple[str, ...], str] | None:
    """(label, program words, working directory) of one launchd plist; None when it has no Label and so declares
    no job (an updater leaves an empty plist behind). A plist plutil cannot read is refused naming it."""
    label = _extract(plist, "Label", "raw", run)
    if not label:
        return None
    return label, _program(plist, run), _extract(plist, "WorkingDirectory", "raw", run) or ""


def read_or_skip(plist: Path, run: Run) -> tuple[str, tuple[str, ...], str] | None | str:
    """``read_plist``, or the cause (text) of a plist that could not be read: past its deadline, or failing
    (malformed XML). The caller names the plist with it."""
    try:
        return read_plist(plist, run)
    except DeadlineError as exc:
        return str(exc)
    except PlistReadError as exc:
        return str(exc).removeprefix(f"{plist}: ")


def parse_launchctl_list(text: str) -> dict[str, int | None]:
    """label -> live pid (None when the job is not running), from ``launchctl list``."""
    pids: dict[str, int | None] = {}
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or fields[2] == "Label":
            continue
        pids[fields[2]] = int(fields[0]) if fields[0].isdigit() else None
    return pids


def live_pids(run: Run = run_tool) -> dict[str, int | None]:
    done = run(LAUNCHCTL_ARGV)
    if done.returncode != 0:
        raise MeasureError(f"`launchctl list` failed (exit {done.returncode}): {done.stderr.strip()[:200]}")
    return parse_launchctl_list(done.stdout)


def job_repo(program: Sequence[str], working_directory: str, roots: Sequence[tuple[str, str]]) -> str:
    """The repo whose root holds the job's program or working directory; "" when none does."""
    for word in (*program, working_directory):
        repo = repo_of_path(word, roots) if word.startswith("/") else None
        if repo:
            return repo
    return ""


def pids_or_cause(run: Run, pid_causes: list[str] | None) -> dict[str, int | None]:
    """``live_pids``; when ``pid_causes`` is given, a ``launchctl list`` past its deadline appends its cause there
    and answers no pid. A non-zero exit, or a deadline with no ``pid_causes``, still stops the measure."""
    try:
        return live_pids(run)
    except DeadlineError as exc:
        if pid_causes is None:
            raise
        pid_causes.append(str(exc))
        return {}


def read_jobs(directory: Path, roots: Sequence[tuple[str, str]], run: Run = run_tool,
              pid_causes: list[str] | None = None) -> tuple[list[Job], list[str], list[str]]:
    """(every ``*.plist`` job of the directory by label, the plists with no Label, each plist skipped because its
    read passed its deadline or failed, with the cause). A missing directory has none. See ``pids_or_cause``."""
    if not directory.exists():
        return [], [], []
    try:
        plists = sorted(path for path in directory.iterdir() if path.name.endswith(".plist") and path.is_file())
    except OSError as exc:
        raise MeasureError(f"{directory}: could not be listed: {exc}") from exc
    if not plists:
        return [], [], []
    pids = pids_or_cause(run, pid_causes)
    with ThreadPoolExecutor(max_workers=_WORKERS) as pool:
        read = list(pool.map(lambda plist: read_or_skip(plist, run), plists))
    jobs = [Job(found[0], str(plist), found[1], found[2], job_repo(found[1], found[2], roots), pids.get(found[0]))
            for plist, found in zip(plists, read, strict=True) if isinstance(found, tuple)]
    unlabelled = [str(plist) for plist, found in zip(plists, read, strict=True) if found is None]
    unread = [f"{plist}: {found}" for plist, found in zip(plists, read, strict=True)
              if isinstance(found, str)]
    return sorted(jobs, key=lambda job: job.label), unlabelled, unread


def owner_repos(jobs: Sequence[Job], unread: Sequence[str], repos: Sequence[str]) -> frozenset[str]:
    """The repos a job-started session may belong to: those of the jobs read, and every declared repo (``repos``)
    once a plist went unread, since the unread job may be any repo's (hstack#5760)."""
    return frozenset({job.repo for job in jobs if job.repo} | (set(repos) if unread else set()))
