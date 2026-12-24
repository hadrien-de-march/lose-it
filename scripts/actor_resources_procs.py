"""Process snapshots and their attribution to actors, for ``actor_resources.py``.

A snapshot is one ``ps`` listing (pid, parent, RSS, cumulative CPU time, executable) and the working directories
come from one ``lsof -a -d cwd -Fpn``. Attribution is pure, from those tables:

* the REPO of a process is the one whose root (shared checkout, pool directory, cache root) contains its working
  directory, else that of its nearest ancestor that has one;
* the RUNTIME is that of its nearest ancestor (itself included) whose executable is named claude, codex or grok;
* a process under a launchd job's pid, with no agent runtime above it, belongs to that job;
* whatever is left is ``other``: counted, never dropped. The measuring command's own process tree is the ``measure``
  actor, so the cost of measuring is not charged to the session that asked.

CPU used is the CPU-time delta between two snapshots over the measured wall time between them. A process born
between them counts its whole CPU time; one that vanished counts nothing for the interval (its last seconds are not
observable from ``ps``) and is reported in ``vanished``, never an error.
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from typing import TypeVar

T = TypeVar("T")
Run =Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]
PS_ARGV = ("ps", "-axww", "-o", "pid=,ppid=,rss=,time=,comm=")
PS_COMMAND_ARGV = ("ps", "-axww", "-o", "pid=,command=")
LSOF_ARGV = ("lsof", "-a", "-d", "cwd", "-Fpn")
WRAPPERS = ("node", "bun", "deno")
OTHER = "other"
NO_RUNTIME = "none"
_MAX_DEPTH = 256
_PS_LINE = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)(?:\s+(.*))?$")
#: The bound of one read-only host tool, and the interactive default of ``--ps-seconds``. A launchd Background
#: run on a loaded host needs more: ``ps -axww`` timed out at 30 s every hour from 2026-12-02 ~05:00 Paris at a
#: load of ~240 on 16 cores, so the hourly recorder passes its own ``--ps-seconds`` (actor_budgets.py).
DEFAULT_LISTING_SECONDS = 30.0
PS_SECONDS_FLAG = "--ps-seconds"
#: The deadline of the whole measure, every phase included (hstack#5762).
TOTAL_SECONDS_FLAG = "--total-seconds"


class MeasureError(Exception):
    """An input of the measure could not be read; the message names it."""


class DeadlineError(MeasureError):
    """A read-only host tool did not finish within its deadline. Only the readings that need that tool read
    UNMEASURED, naming it: on a loaded host one slow ``ps`` or ``plutil`` must not cost the whole measure."""


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    rss_kib: int
    cpu_seconds: float
    comm: str


@dataclass(frozen=True)
class Actor:
    """One row key: ``kind`` is session (repo x agent runtime), repo (no agent), job, other or measure."""

    kind: str
    repo: str
    runtime: str = NO_RUNTIME
    label: str = ""

    def name(self) -> str:
        if self.kind == "job":
            return f"job {self.label}"
        if self.kind in (OTHER, "measure"):
            return self.kind
        return f"{self.repo} (no agent)" if self.runtime == NO_RUNTIME else f"{self.repo} x {self.runtime}"


@dataclass
class Usage:
    procs: int = 0
    rss_kib: int = 0
    cpu_seconds: float = 0.0
    cpu_delta: float = 0.0
    sessions: set[int] = field(default_factory=set)
    commands: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class Context:
    """What attribution reads besides the process table."""

    cwds: Mapping[int, str]
    commands: Mapping[int, str]
    roots: Sequence[tuple[str, str]]
    runtime_names: Mapping[str, Sequence[str]]
    job_pids: Mapping[int, tuple[str, str]]
    self_pid: int


def run_tool(argv: Sequence[str], seconds: float = DEFAULT_LISTING_SECONDS,
             flag: str = "") -> subprocess.CompletedProcess[str]:
    """Run one read-only host tool within ``seconds``; a tool that cannot start or does not finish is refused
    naming it, the deadline used and, when the deadline came from an option, that ``flag``."""
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, check=False, timeout=seconds,
                              errors="replace", env={**os.environ, "LC_ALL": "C"})
    except subprocess.TimeoutExpired as exc:
        raise DeadlineError(f"`{' '.join(argv)}` could not be read: it did not finish within "
                            f"{_bound_text(seconds, flag)}") from exc
    except OSError as exc:
        raise MeasureError(f"`{' '.join(argv)}` could not be read: {exc}") from exc


def _bound_text(seconds: float, flag: str) -> str:
    if flag == TOTAL_SECONDS_FLAG:
        return f"the {seconds:g} s left of the {flag} deadline of the whole measure"
    return f"the {flag} deadline of {seconds:g} s; rerun with a larger {flag}" if flag else f"{seconds:g} s"


def now() -> float:
    """The clock every deadline of the measure reads, looked up at each call so a test can replace it."""
    return time.monotonic()


class Total:
    """ONE deadline the whole measure shares (``--total-seconds``), counted from its start (hstack#5762).

    Each phase gets the smaller of its own deadline and what is left of the total, so phases that each fit their
    own deadline can no longer add up past the recorder's outer one. A phase is recorded in ``cuts`` (once per
    phase) only when it actually ran out of the total: refused for lack of time, or still running when the total
    ended. Merely being OFFERED less than its own deadline is no cut, so a phase that then finishes keeps a clean
    measure (hstack#5760). ``seconds`` None means no total: every phase keeps its own deadline only."""

    def __init__(self, seconds: float | None) -> None:
        self.seconds = seconds
        self.started = now()
        self.cuts: dict[str, str] = {}

    def left(self) -> float | None:
        """Seconds left of the total (never below 0), or None when there is no total."""
        return None if self.seconds is None else max(self.seconds - (now() - self.started), 0.0)

    def end(self) -> float | None:
        """The total's absolute end on the ``now()`` clock, or None when there is no total: a phase handed this
        END, never a duration, cannot count its own setup time twice or lose it (hstack#5768)."""
        return None if self.seconds is None else self.started + self.seconds

    def phase_end(self, own: float, flag: str) -> tuple[float, str]:
        """(an absolute end on ``now()``, the flag that set it), both from ONE clock reading (hstack#5797)."""
        end, total_end = now() + own, self.end()
        return (end, flag) if total_end is None or end <= total_end else (total_end, TOTAL_SECONDS_FLAG)

    def bound(self, own: float, flag: str, phase: str) -> tuple[float, str]:
        """(the deadline ``phase`` gets, the flag that set it): its own, or what is left of the total. Pure: an
        allowance is never a cut; the caller calls ``record_cut`` once the phase has actually run out."""
        left = self.left()
        return (own, flag) if left is None or own <= left else (left, TOTAL_SECONDS_FLAG)

    def record_cut(self, phase: str) -> None:
        """Name ``phase`` in ``cuts``: it ran out of the total (refused, or not finished when the total ended)."""
        if self.seconds is None:
            raise MeasureError(f"{phase}: recorded as cut by the {TOTAL_SECONDS_FLAG} deadline, but none was given")
        self.cuts.setdefault(phase, f"{phase}: cut short by the {TOTAL_SECONDS_FLAG} deadline of {self.seconds:g} s "
                                    f"of the whole measure")

    def within(self, phase: str, work: Callable[[], T]) -> T | None:
        """``work()`` bounded by the total's absolute end: None, with ``phase`` cut, when ``work`` would start at or
        past it (it is then never called, even by a thread scheduled late) or finishes at or past it (its daemon
        thread is abandoned and ends with the command). Completion time decides, never collection time. An error
        ``work`` raises before the end goes up unchanged. No total: ``work()`` as is (hstack#5760)."""
        if self.seconds is None:
            return work()
        end = self.started + self.seconds
        result: Future[tuple[float, T | None, BaseException | None]] = Future()
        if now() < end:
            threading.Thread(target=_settle, args=(result, work, end), daemon=True).start()
            done, _pending = wait([result], timeout=max(end - now(), 0.0))
            finished, value, error = result.result() if done else (end, None, None)
            if finished < end:
                if error is not None:
                    raise error
                return value
        self.record_cut(phase)
        return None

    def required(self, phase: str, work: Callable[[], T]) -> T:
        """``within``, for a phase the measure cannot go on without (the layout load, the root discovery): one the
        total stops ends the measure with a MeasureError naming the phase, never an empty result (hstack#5768)."""
        found = self.within(phase, lambda: (work(),))  # wrapped: a work returning None is no timeout
        if found is None:
            raise MeasureError(f"{phase}: not finished within the {TOTAL_SECONDS_FLAG} deadline of the whole "
                               "measure; nothing was measured")
        return found[0]


def _settle(result: Future[tuple[float, T | None, BaseException | None]], work: Callable[[], T], end: float) -> None:
    """Run ``work`` unless the end has passed by the time this thread runs, and stamp when it finished."""
    if now() >= end:
        result.set_result((now(), None, None))
        return
    try:
        value = work()
    except BaseException as exc:  # noqa: BLE001  stamped and handed to the waiting caller, which raises it
        result.set_result((now(), None, exc))
        return
    result.set_result((now(), value, None))


def bounded_run(seconds: float, flag: str, total: Total, phase: str) -> Run:
    """A runner whose every call gets ``seconds`` (``flag``) or what is left of ``total``, whichever is smaller;
    past the total, the tool is not started and the call is refused as a deadline, naming the total. The phase is
    cut only when a tool is refused, or times out on the total's allowance, never when it finishes in time."""

    def run(argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        bound, by = total.bound(seconds, flag, phase)
        if bound <= 0:
            total.record_cut(phase)
            raise DeadlineError(f"`{' '.join(argv)}` could not be read: it was not started, the {by} deadline "
                                f"of the whole measure had passed")
        try:
            return run_tool(argv, bound, by)
        except DeadlineError:
            if by == TOTAL_SECONDS_FLAG:
                total.record_cut(phase)
            raise

    return run


def listing_run(seconds: float, total: Total | None = None) -> Run:
    """The runner of the process listings of one sample (both ``ps`` snapshots, the command listing and the
    ``lsof`` working directories), each bounded by the measure's ``--ps-seconds`` and what is left of ``total``."""
    return bounded_run(seconds, PS_SECONDS_FLAG, total or Total(None), "the process listings")


def parse_cpu_time(text: str) -> float:
    """``[DD-][HH:]MM:SS[.cc]`` (macOS prints minutes unbounded) in seconds; anything else is refused."""
    days, _, clock = text.rpartition("-")
    parts = clock.split(":")
    try:
        numbers = [float(part) for part in parts]
        total = float(days) * 86400 if days else 0.0
    except ValueError as exc:
        raise MeasureError(f"ps: CPU time {text!r} is not [DD-][HH:]MM:SS[.cc]") from exc
    if not 2 <= len(numbers) <= 3:
        raise MeasureError(f"ps: CPU time {text!r} is not [DD-][HH:]MM:SS[.cc]")
    clock_seconds = 0.0
    for number in numbers:
        clock_seconds = clock_seconds * 60 + number
    return total + clock_seconds


def parse_ps(text: str) -> dict[int, Proc]:
    """The process table from ``ps -o pid=,ppid=,rss=,time=,comm=``; a line of another shape is refused."""
    procs: dict[int, Proc] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = _PS_LINE.match(line)
        if not match:
            raise MeasureError(f"ps: unreadable line {line[:120]!r} (expected pid ppid rss time comm)")
        pid = int(match.group(1))
        procs[pid] = Proc(pid, int(match.group(2)), int(match.group(3)), parse_cpu_time(match.group(4)),
                          (match.group(5) or "").strip())
    return procs


def parse_commands(text: str) -> dict[int, str]:
    """pid -> full command line, from ``ps -o pid=,command=``."""
    commands: dict[int, str] = {}
    for line in text.splitlines():
        head, _, rest = line.strip().partition(" ")
        if head.isdigit():
            commands[int(head)] = rest.strip()
    return commands


def parse_lsof_cwd(text: str) -> dict[int, str]:
    """pid -> working directory, from ``lsof -a -d cwd -Fpn`` (``p<pid>`` then ``n<path>`` lines)."""
    cwds: dict[int, str] = {}
    pid: int | None = None
    for line in text.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds.setdefault(pid, line[1:])
    return cwds


def snapshot(run: Run = run_tool) -> dict[int, Proc]:
    done = run(PS_ARGV)
    if done.returncode != 0:
        raise MeasureError(f"`{' '.join(PS_ARGV)}` failed (exit {done.returncode}): {done.stderr.strip()[:200]}")
    procs = parse_ps(done.stdout)
    if not procs:
        raise MeasureError(f"`{' '.join(PS_ARGV)}` listed no process")
    return procs


def read_commands(run: Run = run_tool) -> dict[int, str]:
    done = run(PS_COMMAND_ARGV)
    if done.returncode != 0:
        raise MeasureError(f"`{' '.join(PS_COMMAND_ARGV)}` failed (exit {done.returncode}): "
                           f"{done.stderr.strip()[:200]}")
    return parse_commands(done.stdout)


def read_cwds(run: Run = run_tool) -> dict[int, str]:
    """Working directories of the processes lsof may read. A nonzero exit is refused even with a partial listing:
    the processes it left out would be charged to an ancestor or ``other`` as though attribution had succeeded.
    Measured 2026-12-01 on the Mac this was written for: lsof exits 0 with an empty stderr while it reads 1009 of
    1314 processes (the unreadable ones are simply absent), so a nonzero exit is a real failure (hstack#5602)."""
    done = run(LSOF_ARGV)
    cwds = parse_lsof_cwd(done.stdout)
    if not cwds:
        raise MeasureError(f"`{' '.join(LSOF_ARGV)}` named no working directory (exit {done.returncode}): "
                           f"{done.stderr.strip()[:200]}")
    if done.returncode != 0:
        raise MeasureError(f"`{' '.join(LSOF_ARGV)}` returned only a partial listing ({len(cwds)} working "
                           f"directories, exit {done.returncode}): {done.stderr.strip()[:200]}")
    return cwds


def repo_of_path(path: str, roots: Sequence[tuple[str, str]]) -> str | None:
    """The repo of the LONGEST root that is ``path`` or contains it."""
    best: tuple[int, str] | None = None
    for root, repo in roots:
        if (path == root or path.startswith(root.rstrip("/") + "/")) and (best is None or len(root) > best[0]):
            best = (len(root), repo)
    return best[1] if best else None


def runtime_of(proc: Proc, command: str, names: Mapping[str, Sequence[str]]) -> str | None:
    """The agent runtime a process IS: its executable's name, or the script a JavaScript wrapper runs."""
    candidates = [os.path.basename(proc.comm).lower()]
    words = command.split()
    if candidates[0] in WRAPPERS and len(words) > 1:
        candidates.append(os.path.basename(words[1]).lower())
    for runtime, wanted in names.items():
        if any(candidate in wanted for candidate in candidates):
            return runtime
    return None


def _chain(pid: int, procs: Mapping[int, Proc]) -> list[int]:
    chain: list[int] = []
    seen: set[int] = set()
    while pid in procs and pid not in seen and len(chain) < _MAX_DEPTH:
        chain.append(pid)
        seen.add(pid)
        pid = procs[pid].ppid
    return chain


def classify(pid: int, procs: Mapping[int, Proc], ctx: Context) -> tuple[Actor, int | None]:
    """(the actor of a process, the pid of its nearest agent-runtime process or None)."""
    chain = _chain(pid, procs)
    if ctx.self_pid in chain:
        return Actor("measure", OTHER), None
    runtime: tuple[str, int] | None = None
    repo: str | None = None
    job: tuple[str, str] | None = None
    for link in chain:
        found = runtime_of(procs[link], ctx.commands.get(link, ""), ctx.runtime_names) if runtime is None else None
        runtime = (found, link) if found else runtime
        repo = repo or (repo_of_path(ctx.cwds[link], ctx.roots) if link in ctx.cwds else None)
        job = job or ctx.job_pids.get(link)
    if runtime is not None:
        return Actor("session", repo or (job[1] if job else "") or OTHER, runtime[0]), runtime[1]
    if job is not None:
        return Actor("job", job[1] or OTHER, label=job[0]), None
    if repo is not None:
        return Actor("repo", repo), None
    return Actor(OTHER, OTHER), None


def attribute(before: Mapping[int, Proc], after: Mapping[int, Proc], ctx: Context) -> tuple[dict[Actor, Usage], int]:
    """(usage per actor from the LATER snapshot with CPU deltas against the earlier one, vanished processes)."""
    usage: dict[Actor, Usage] = {}
    for pid, proc in after.items():
        actor, session = classify(pid, after, ctx)
        row = usage.setdefault(actor, Usage())
        row.procs += 1
        row.rss_kib += proc.rss_kib
        row.cpu_seconds += proc.cpu_seconds
        earlier = before.get(pid)
        # A pid seen before with MORE CPU time is a reused pid: a new process, whose whole time is in the interval.
        continued = earlier is not None and earlier.cpu_seconds <= proc.cpu_seconds
        row.cpu_delta += proc.cpu_seconds - (earlier.cpu_seconds if earlier is not None and continued else 0.0)
        if session is not None:
            row.sessions.add(session)
        name = os.path.basename(proc.comm) or "?"
        row.commands[name] = row.commands.get(name, 0) + proc.rss_kib
    return usage, sum(1 for pid in before if pid not in after)
