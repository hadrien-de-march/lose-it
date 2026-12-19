#!/usr/bin/env python3
"""Name heavy test processes running OUTSIDE every host admission (hstack#1740).

ci-heartbeat.sh §6c runs ``scan`` once per tick and appends each stdout line to
its problem list.

WHY. The host admission gate bounds only the work that asks it. On 2026-08-24
33 of ~35 live pytest processes on the fleet host belonged to one consumer whose
repo-owned workflow never called the gate, while both semaphore slots sat empty:
the repos that honoured the bound were the ones that lost, and it looked like
unrelated CI flakiness. The operator decided on 2026-09-28 (item 4a) that such
ungated work is DETECTED and REPORTED here, not hard-blocked at the runner; the
deliberate bypasses (``UNIT_GATE_DISABLE=1``, ``QUALITY_GATE_HOST_SEMAPHORE=0``)
stay and announce themselves in their own logs.

WHAT COUNTS AS ADMITTED is read from what the gates RECORD, never guessed:

* the host-compute pool: every non-queued row of ``host-compute status --json``
  (``jobs``). Its payload process group ``child_pgid`` is admitted, as are its
  supervisor and payload-leader pids when their recorded birth matches ``ps``;
* the memory-priced semaphore gate: ``<lock dir>/admissions/<pid>.json``. The
  admitting process ``exec``s the lane, so the recorded pid (birth-matched) IS
  the lane;
* the plain flock semaphore, which keeps no record: the pids ``lsof`` shows
  holding a ``slot-*.lock`` (the lane is ``exec``ed with the descriptor).

A heavy process is admitted when it, or any ancestor, is one of those pids or
sits in one of those process groups. xdist workers run in process groups of
their own, so ancestry is required, not just the group.

SELF-MATCH. The patterns live in this file, never in an argv, and this process
and its ancestors are excluded, so the probe cannot report itself.

FAIL LOUD. An unreadable process table, pool status, admission directory or
slot-holder probe prints ONE ``ungated-work probe FAILED`` line and attributes
nothing: reporting nothing would read as "nothing ungated".
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

PS_ARGV = ("/bin/ps", "-ww", "-A", "-o", "pid=,ppid=,pgid=,%cpu=,lstart=,command=")
PS_TIMEOUT_SECONDS = 30
STATUS_TIMEOUT_SECONDS = 30
LSOF_TIMEOUT_SECONDS = 30
COMMAND_WIDTH = 160
PYTEST_NAMES = frozenset({"pytest", "py.test"})
# execnet's popen bootstrap, which is how pytest-xdist starts every worker.
XDIST_WORKER_SIGNATURE = "import sys;exec(eval(sys.stdin.readline()))"
FAILED = "ungated-work probe FAILED"
# Interpreter options whose value is a separate token (``python -X dev -m pytest``).
INTERPRETER_VALUE_FLAGS = frozenset({"-X", "-W"})


class ProbeError(Exception):
    """A record source could not be read; the message names the source and cause."""


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    pgid: int
    cpu: float
    start: str
    command: str


class Anchors(NamedTuple):
    """What the gates record as admitted: pids (birth-checked upstream) and groups."""

    pids: frozenset[int]
    groups: frozenset[int]
    sources: str


def _normal(stamp: str) -> str:
    return " ".join(stamp.split())


def parse_ps(text: str) -> dict[int, Proc]:
    """Rows of ``PS_ARGV`` output (``LC_ALL=C``); a malformed row is an error, never skipped."""
    rows: dict[int, Proc] = {}
    for line in text.splitlines():
        parts = line.split(None, 9)
        if not parts:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
            cpu = float(parts[3])
        except (ValueError, IndexError) as exc:
            raise ProbeError(f"process table row unparseable ({exc}): {line!r}") from exc
        if len(parts) < 9:
            raise ProbeError(f"process table row has no start time: {line!r}")
        rows[pid] = Proc(pid, ppid, pgid, cpu, " ".join(parts[4:9]), parts[9] if len(parts) > 9 else "")
    if not rows:
        raise ProbeError("process table is empty")
    return rows


def heavy_kind(command: str) -> str | None:
    """``pytest`` / ``xdist worker`` for a heavy test process, else None."""
    tokens = command.split()
    if not tokens:
        return None
    exe = os.path.basename(tokens[0])
    if exe in PYTEST_NAMES:
        return "pytest"
    if not exe.lower().startswith("python"):
        return None
    args = tokens[1:]
    if XDIST_WORKER_SIGNATURE in command and "-c" in args:
        return "xdist worker"
    skip = False
    for index, arg in enumerate(args):
        if skip:
            skip = False
        elif arg == "-m":
            return "pytest" if args[index + 1:index + 2] == ["pytest"] else None
        elif arg in INTERPRETER_VALUE_FLAGS:
            skip = True
        elif not arg.startswith("-"):
            return "pytest" if os.path.basename(arg) in PYTEST_NAMES else None
    return None


def _born(pid: int | None, start: str, rows: dict[int, Proc]) -> bool:
    """``pid`` is alive and, when a birth is recorded, it is that same process (not a reused pid)."""
    row = rows.get(pid) if pid is not None else None
    return row is not None and (not start or _normal(start) == _normal(row.start))


def _pool_row(job: object) -> tuple[int, str, int | None, str]:
    if not isinstance(job, dict):
        raise ProbeError(f"host-compute status: malformed admission row {job!r}")
    pid, start, pgid, child_start = (job.get(k) for k in ("supervisor_pid", "supervisor_start", "child_pgid",
                                                           "child_start"))
    if type(pid) is not int or not isinstance(start, str) or not start:
        raise ProbeError(f"host-compute status: admission row without supervisor identity {job!r}")
    if pgid is not None and (type(pgid) is not int or not isinstance(child_start, str) or not child_start):
        raise ProbeError(f"host-compute status: admission row with an incomplete payload identity {job!r}")
    return pid, start, pgid, child_start if isinstance(child_start, str) else ""


def pool_anchors(status: object, rows: dict[int, Proc]) -> tuple[set[int], set[int]]:
    """(pids, groups) from ``host-compute status --json``; a schema drift is a ProbeError.

    A payload group whose leader is gone still counts (leaked members keep an
    orphaned admission charged, exactly as the pool itself holds it); a leader
    alive under a DIFFERENT birth means the group id was reused, so it does not.
    """
    if not isinstance(status, dict) or status.get("version") != 1 or not isinstance(status.get("jobs"), list):
        raise ProbeError("host-compute status: expected version 1 with a 'jobs' list")
    pids: set[int] = set()
    groups: set[int] = set()
    for job in status["jobs"]:
        pid, start, pgid, child_start = _pool_row(job)
        if _born(pid, start, rows):
            pids.add(pid)
        if pgid is None:
            continue
        if _born(pgid, child_start, rows):
            pids.add(pgid)
            groups.add(pgid)
        elif pgid not in rows:
            groups.add(pgid)
    return pids, groups


def _parse_record(name: str, text: str) -> tuple[int, str, str | None]:
    """``(pid, start, problem)``: a degraded record is charged as ``ci_host_admission.holds``
    charges it, and ``problem`` says so, so corrupted admission data never reads as healthy."""
    stem = name[: -len(".json")] if name.endswith(".json") else name
    try:
        record = json.loads(text)
        pid, start = int(record["pid"]), str(record.get("start") or "")
        degraded = f"DEGRADED semaphore admission record {name}: no start time -- charged while pid {pid} lives"
        return pid, start, None if start else degraded + ", with no birth check"
    except (ValueError, TypeError, KeyError) as exc:
        cause = f"{type(exc).__name__}: {exc}"
    fallback = f"charged by its file-name pid {stem} with no birth check, as the gate charges it"
    if not stem.isdigit():
        fallback = "ignored: its file name carries no pid"
    problem = f"MALFORMED semaphore admission record {name} ({cause}) -- {fallback}"
    return (int(stem) if stem.isdigit() else 0), "", problem


def record_anchors(records: Iterable[tuple[str, str]], rows: dict[int, Proc]) -> set[int]:
    """Pids of semaphore admission records ``(file name, text)`` whose birth matches ``ps``."""
    pids: set[int] = set()
    for name, text in records:
        pid, start, _ = _parse_record(name, text)
        if pid and _born(pid, start, rows):
            pids.add(pid)
    return pids


def record_problems(records: Iterable[tuple[str, str]]) -> list[str]:
    """One heartbeat problem line per malformed admission record, naming the fallback taken."""
    return [problem for name, text in records if (problem := _parse_record(name, text)[2])]


def parse_lsof(returncode: int, stdout: str, stderr: str) -> set[int]:
    """Holder pids from ``lsof -F p``. rc 1 with no stderr only means some file is not open."""
    if returncode not in (0, 1) or stderr.strip():
        raise ProbeError(f"lsof on the semaphore slots exited {returncode}: {stderr.strip() or '<no stderr>'}")
    return {int(line[1:]) for line in stdout.splitlines() if line.startswith("p") and line[1:].isdigit()}


def _admitted(pid: int, rows: dict[int, Proc], anchors: Anchors, memo: dict[int, bool]) -> bool:
    chain: list[int] = []
    verdict = False
    current: int | None = pid
    while current is not None and current in rows and current not in chain:
        if current in memo:
            verdict = memo[current]
            break
        chain.append(current)
        row = rows[current]
        if current in anchors.pids or row.pgid in anchors.groups:
            verdict = True
            break
        current = row.ppid if row.ppid != current else None
    for seen in chain:
        memo[seen] = verdict
    return verdict


def _lineage(pid: int, rows: dict[int, Proc]) -> set[int]:
    seen: set[int] = set()
    while pid in rows and pid not in seen:
        seen.add(pid)
        pid = rows[pid].ppid
    return seen


def ungated(rows: dict[int, Proc], anchors: Anchors, self_pid: int) -> dict[int, tuple[str, list[Proc]]]:
    """Ungated heavy processes grouped under their topmost ungated heavy ancestor."""
    excluded = _lineage(self_pid, rows)
    memo: dict[int, bool] = {}
    kinds = {
        p.pid: kind
        for p in rows.values()
        if p.pid not in excluded and (kind := heavy_kind(p.command)) and not _admitted(p.pid, rows, anchors, memo)
    }
    groups: dict[int, tuple[str, list[Proc]]] = {}
    for pid in sorted(kinds):
        root = _topmost_heavy_ancestor(pid, rows, kinds)
        groups.setdefault(root, (kinds[root], []))[1].append(rows[pid])
    return groups


def _topmost_heavy_ancestor(pid: int, rows: dict[int, Proc], kinds: dict[int, str]) -> int:
    """The highest ungated heavy process on ``pid``'s whole ancestry, ``pid`` itself if none.

    The walk crosses NON-heavy intermediates (a shell wrapper between two pytests),
    so one offending tree is one problem line with one CPU total (review on #2281).
    """
    root, seen, cursor = pid, {pid}, rows[pid].ppid
    while cursor in rows and cursor not in seen:
        seen.add(cursor)
        if cursor in kinds:
            root = cursor
        cursor = rows[cursor].ppid
    return root


def offender_line(root: Proc, kind: str, members: list[Proc], anchors: Anchors) -> str:
    """One operator-facing problem line: pid, truncated command, CPU%, and why it is ungated."""
    command = root.command if len(root.command) <= COMMAND_WIDTH else root.command[: COMMAND_WIDTH - 3] + "..."
    cpu = sum(p.cpu for p in members)
    extra = len(members) - 1
    return (
        f"UNGATED heavy test work: {kind} pid {root.pid} (pgid {root.pgid}, {cpu:.1f}% CPU"
        f"{f' incl. {extra} heavy descendant(s)' if extra else ''}): {command!r} -- neither it nor any "
        f"ancestor is a recorded admission ({anchors.sources}), so this load is invisible to the host "
        "admission gate. Run it through scripts/gated-pytest.sh or ci-host-semaphore.py run; a deliberate "
        "UNIT_GATE_DISABLE=1 / QUALITY_GATE_HOST_SEMAPHORE=0 bypass is reported here by design"
    )


def report(rows: dict[int, Proc], anchors: Anchors, self_pid: int) -> list[str]:
    found = ungated(rows, anchors, self_pid)
    return [offender_line(rows[root], kind, members, anchors) for root, (kind, members) in sorted(found.items())]


def _run(argv: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, LC_ALL="C", LANG="C")
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeError(f"{argv[0]} could not complete within {timeout}s: {exc}") from exc


def read_ps() -> dict[int, Proc]:
    done = _run(list(PS_ARGV), PS_TIMEOUT_SECONDS)
    if done.returncode or done.stderr.strip():
        raise ProbeError(f"ps exited {done.returncode}: {done.stderr.strip() or '<no stderr>'}")
    return parse_ps(done.stdout)


def read_pool(rows: dict[int, Proc]) -> tuple[set[int], set[int], str, list[str]]:
    """Pool anchors and problem lines; a host with no pool configuration has none, and says so."""
    config = Path(os.environ.get("HSTACK_COMPUTE_CONFIG") or Path.home() / ".config/hstack/compute-pool.json")
    binary = Path(os.environ.get("HSTACK_COMPUTE_BIN") or Path.home() / ".local/bin/host-compute")
    if "HSTACK_COMPUTE_CONFIG" not in os.environ and not config.exists():
        return set(), set(), f"no host-compute pool configured ({config} absent)", []
    done = _run([str(binary), "status", "--config", str(config), "--json"], STATUS_TIMEOUT_SECONDS)
    # 75 still prints the full report when only the memory reading is missing.
    if done.returncode not in (0, 75):
        raise ProbeError(f"host-compute status --config {config} exited {done.returncode}: "
                         f"{done.stderr.strip() or '<no stderr>'}")
    try:
        status = json.loads(done.stdout)
    except ValueError as exc:
        raise ProbeError(f"host-compute status --config {config} printed no JSON (rc {done.returncode}): "
                         f"{exc}; stderr: {done.stderr.strip() or '<none>'}") from exc
    pids, groups = pool_anchors(status, rows)
    problems = [] if done.returncode == 0 else [
        f"DEGRADED host-compute status --config {config} exited 75: {done.stderr.strip() or '<no stderr>'} -- "
        "its admissions are still attributed from the report it printed"]
    return pids, groups, f"{len(status['jobs'])} host-compute admission(s), groups {sorted(groups) or 'none'}", problems


def semaphore_dir() -> Path | None:
    """The semaphore lock directory, resolved exactly as ``ci-host-semaphore.py _resolve_lock_dir``."""
    explicit = os.environ.get("HSTACK_CI_HOST_SEMAPHORE_DIR")
    if explicit:
        return Path(explicit) if os.path.isabs(explicit) else None
    home = os.environ.get("HOME") or ""
    return Path(home, ".hstack-ci-host-semaphore") if os.path.isabs(home) else None


def _entries(directory: Path, prefix: str, suffix: str) -> list[Path]:
    """Sorted ``prefix*suffix`` files in ``directory``; only an ABSENT directory is empty.

    ``Path.glob`` swallowed scan errors, so an unreadable admissions directory read
    as "no admissions" (#2284); ``os.scandir`` propagates them.
    """
    try:
        with os.scandir(directory) as it:
            names = [e.name for e in it if e.name.startswith(prefix) and e.name.endswith(suffix)]
    except FileNotFoundError:
        return []
    return [directory / name for name in sorted(names)]


def read_semaphore(rows: dict[int, Proc]) -> tuple[set[int], str, list[str]]:
    lock_dir = semaphore_dir()
    if lock_dir is None:
        raise ProbeError("semaphore lock directory unresolvable (HSTACK_CI_HOST_SEMAPHORE_DIR/HOME not absolute)")
    if not lock_dir.exists():
        return set(), f"no semaphore directory at {lock_dir}", []
    try:
        records = [(p.name, p.read_text()) for p in _entries(lock_dir / "admissions", "", ".json")]
        slots = [str(p) for p in _entries(lock_dir, "slot-", ".lock")]
    except OSError as exc:
        raise ProbeError(f"semaphore directory {lock_dir} unreadable: {exc}") from exc
    pids = record_anchors(records, rows)
    if slots:
        done = _run(["lsof", "-F", "p", "--", *slots], LSOF_TIMEOUT_SECONDS)
        pids |= parse_lsof(done.returncode, done.stdout, done.stderr)
    note = f"semaphore {lock_dir}: {len(records)} admission record(s), {len(slots)} slot file(s)"
    return pids, note, record_problems(records)


def scan() -> list[str]:
    try:
        rows = read_ps()
        pool_pids, groups, pool_note, pool_problems = read_pool(rows)
        sem_pids, sem_note, sem_problems = read_semaphore(rows)
    except ProbeError as exc:
        return [f"{FAILED}: {exc} -- heavy test processes outside every host admission cannot be told "
                "from admitted ones this tick, so none is attributed"]
    anchors = Anchors(frozenset(pool_pids | sem_pids), frozenset(groups), f"{pool_note}; {sem_note}")
    return pool_problems + sem_problems + report(rows, anchors, os.getpid())


def main(argv: list[str]) -> int:
    if argv != ["scan"]:
        print("usage: ci_heartbeat_ungated_work.py scan", file=sys.stderr)
        return 2
    for line in scan():
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
