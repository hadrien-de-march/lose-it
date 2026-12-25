#!/usr/bin/env python3
"""Stop the pytest partitions a finished CI job left running on this host.

When a runner dies or kills a declared lane's job hard, ``ci_lane_execute.py`` and its pytest processes can go on
holding the box's memory and CPU. The CI janitor calls this at the start of every tick (sweep 0). A process is
signalled only when ALL of these hold:

* it runs as this user and is at least ``--min-age-seconds`` old;
* it carries the exact argument the executor writes for a run of ``--repo``: ``ci_lane_execute.py --admitted
  --actions-run <run>`` right after the interpreter, or the collection plugin plus, as the last argument, the
  selection file inside the scratch directory named after the run. A run of another repository is not judged here;
* no runner is above it: the ancestor whose parent is PID 1 is the process itself, the executor, or the shell of
  the job's step, never a runner;
* GitHub says that run is completed. One failed status probe signals nothing at all.

The identity is read again right before each signal, so a reused PID is never hit.

Exit codes: 0 done, or nothing to do; 2 the process table or GitHub could not be read, nothing unverified was
signalled.

Guard test: tests/test_reap_orphaned_ci_partitions.py
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import PurePosixPath

EXECUTOR = "ci_lane_execute.py"
PLUGIN = ("-p", "ci_lane_collection")
_INTERPRETER = re.compile(r"[Pp]ython[0-9.]*")
_RUN = r"(?P<slug>[A-Za-z0-9._-]+)__(?P<run>[0-9]+)"
_ACTIONS_RUN = re.compile(_RUN)
_SELECTION = re.compile(rf"@/(?:[^/]+/)*hstack-lane-collection-{_RUN}-[^/]+/(?:partition-[0-9]+/)?selection\.args")
#: The file the Actions runner writes a step's ``run:`` to.
_STEP_SCRIPT = re.compile(r"/(?:[^/]+/)*_temp/[0-9a-f-]{36}\.sh")
INIT = 1
_PROBE_SECONDS = 30
_TERM_GRACE_SECONDS = 1.0


@dataclass(frozen=True)
class ProcessRow:
    """One ``ps`` row; ``command`` is the whole argument line."""

    age_seconds: int
    pid: int
    ppid: int
    pgid: int
    uid: int
    command: str

    def is_executor(self) -> bool:
        words = self.command.split()
        return (len(words) > 1 and _INTERPRETER.fullmatch(PurePosixPath(words[0]).name) is not None
                and PurePosixPath(words[1]).name == EXECUTOR)

    def is_step_shell(self) -> bool:
        words = self.command.split()
        return (len(words) > 1 and PurePosixPath(words[0]).name in ("bash", "sh")
                and _STEP_SCRIPT.fullmatch(words[-1]) is not None)

    def run_id(self, repo: str) -> int | None:
        """The Actions run of ``repo`` this lane process belongs to; ``None`` for any other process."""
        words = self.command.split()
        if len(words) < 5 or not _INTERPRETER.fullmatch(PurePosixPath(words[0]).name):
            return None
        if self.is_executor():
            match = _ACTIONS_RUN.fullmatch(words[4]) if words[2:4] == ["--admitted", "--actions-run"] else None
        else:
            plugged = any(tuple(words[index:index + 2]) == PLUGIN for index in range(1, len(words) - 2))
            match = _SELECTION.fullmatch(words[-1]) if plugged else None
        owned = match is not None and match["slug"].lower() == repo.replace("/", "__").lower()
        return int(match["run"]) if match and owned else None


def parse_age(raw: str) -> int:
    """``ps etime`` (``[[dd-]hh:]mm:ss``) in seconds."""
    days, _, clock = raw.rpartition("-")
    values = [int(value) for value in clock.split(":")]
    if len(values) not in (2, 3):
        raise ValueError(f"unsupported elapsed time {raw!r}")
    hours, minutes, seconds = [0, *values][-3:]
    return int(days or 0) * 86_400 + hours * 3_600 + minutes * 60 + seconds


def parse_row(line: str) -> ProcessRow | None:
    """One row, or ``None`` for a line without an argument list (a kernel thread, an exited process)."""
    fields = line.split(maxsplit=5)
    if len(fields) != 6:
        return None
    age, pid, ppid, pgid, uid, command = fields
    return ProcessRow(parse_age(age), int(pid), int(ppid), int(pgid), int(uid), command.strip())


def process_rows(*selection: str) -> list[ProcessRow]:
    """``ps`` over every process, or over ``selection``; a row that does not parse raises."""
    argv = ["ps", "-ww", *(selection or ("-ax",)), "-o", "etime=,pid=,ppid=,pgid=,uid=,args="]
    done = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=_PROBE_SECONDS)
    if done.returncode == 1 and selection and not done.stderr.strip():
        return []  # the one process asked for has exited
    if done.returncode != 0 or not done.stdout.strip():
        raise RuntimeError(f"`{' '.join(argv)}` exited {done.returncode} with "
                           f"{done.stderr.strip() or 'no diagnostic and no row'}")
    return [row for row in map(parse_row, done.stdout.splitlines()) if row is not None]


def abandoned(row: ProcessRow, table: dict[int, ProcessRow]) -> bool:
    """Whether the job's own processes are all that is left above ``row``: its runner is gone."""
    top, climbed = row, {row.pid}
    while top.ppid != INIT:
        above = table.get(top.ppid)
        if above is None or above.pid in climbed:
            return False
        climbed.add(above.pid)
        top = above
    return top is row or top.is_executor() or top.is_step_shell()


def candidates(rows: list[ProcessRow], *, repo: str, uid: int, min_age_seconds: int) -> list[ProcessRow]:
    """The abandoned lane processes of ``repo``, executors first: a live one would start its next partition."""
    table = {row.pid: row for row in rows}
    found = [row for row in rows if row.uid == uid and row.age_seconds >= min_age_seconds
             and row.run_id(repo) is not None and abandoned(row, table)]
    return sorted(found, key=lambda row: (not row.is_executor(), row.pid))


def run_completed(repo: str, run_id: int) -> bool:
    done = subprocess.run(["gh", "api", f"repos/{repo}/actions/runs/{run_id}", "--jq", ".status"],
                          capture_output=True, text=True, check=False, timeout=_PROBE_SECONDS)
    if done.returncode != 0:
        raise RuntimeError(f"the status of run {run_id} of {repo} is unreadable: "
                           f"{done.stderr.strip() or done.stdout.strip() or 'no diagnostic'}")
    return done.stdout.strip() == "completed"


def completed_runs(repo: str, run_ids: set[int]) -> set[int]:
    """The runs that ended. One unreadable run raises, so nothing is signalled on a partial answer."""
    if not run_ids:
        return set()
    ordered = sorted(run_ids)
    with ThreadPoolExecutor(max_workers=min(8, len(ordered))) as pool:
        states = list(pool.map(lambda run_id: run_completed(repo, run_id), ordered))
    return {run_id for run_id, ended in zip(ordered, states) if ended}


def still_the_same(row: ProcessRow) -> bool:
    """Whether ``row.pid`` is, right now, the process that was judged; PID 1 adopts it once its parent is stopped."""
    return any((live.pid, live.pgid, live.uid, live.command) == (row.pid, row.pgid, row.uid, row.command)
               and live.ppid in (row.ppid, INIT) for live in process_rows("-p", str(row.pid)))


def _signal(row: ProcessRow, number: signal.Signals) -> bool:
    if not still_the_same(row):
        return False
    try:
        os.kill(row.pid, number)
    except ProcessLookupError:
        return False
    return True


def reap(rows: list[ProcessRow], *, dry_run: bool) -> int:
    """SIGTERM each row, then SIGKILL the ones that ignored it; the count signalled (or that would be)."""
    signalled = []
    for row in rows:
        if not (still_the_same(row) if dry_run else _signal(row, signal.SIGTERM)):
            print(f"orphan-reaper: pid {row.pid} exited or changed before the signal; skipped")
            continue
        print(f"orphan-reaper: {'would stop' if dry_run else 'stopping'} pid {row.pid}, "
              f"{'the lane executor' if row.is_executor() else 'a pytest partition'} of a completed run, "
              f"{row.age_seconds} s old")
        signalled.append(row)
    if signalled and not dry_run:
        time.sleep(_TERM_GRACE_SECONDS)
        for row in signalled:
            if _signal(row, signal.SIGKILL):
                print(f"orphan-reaper: pid {row.pid} ignored SIGTERM; sent SIGKILL")
    return len(signalled)


def sweep(repo: str, *, min_age_seconds: int, dry_run: bool) -> None:
    found = candidates(process_rows(), repo=repo, uid=os.getuid(), min_age_seconds=min_age_seconds)
    owners = {row.pid: run_id for row in found if (run_id := row.run_id(repo)) is not None}
    ended = completed_runs(repo, set(owners.values()))
    eligible = [row for row in found if owners[row.pid] in ended]
    kept = sorted(set(owners.values()) - ended)
    if kept:
        print(f"orphan-reaper: kept the partitions of run(s) not completed: {', '.join(map(str, kept))}")
    count = reap(eligible, dry_run=dry_run)
    print(f"orphan-reaper: orphaned={len(found)} eligible={len(eligible)} "
          f"{'would_stop' if dry_run else 'stopped'}={count}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stop the pytest partitions a finished CI job left on this host.")
    parser.add_argument("--repo", required=True, help="owner/name whose Actions runs own the processes")
    parser.add_argument("--min-age-seconds", type=int, default=1_800)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.min_age_seconds < 60:
        parser.error("--min-age-seconds must be at least 60")
    try:
        sweep(args.repo, min_age_seconds=args.min_age_seconds, dry_run=args.dry_run)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(f"orphan-reaper: UNREADABLE: {exc}; nothing unverified was signalled", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
