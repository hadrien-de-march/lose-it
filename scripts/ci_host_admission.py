#!/usr/bin/env python3
"""Memory-priced host admission for heavy CI lanes (hstack#1749).

WHY THIS EXISTS
    ``ci-host-semaphore.py`` counts LANES, priced in cores. hstack#1749 measured
    lanes dying at the 45-minute wall with 58-64% CPU idle and 3.9 GB of 128 GB
    unused (docs/ci_optimization_audit.d/1783-the-constraint-is-not-cpu). The
    operator ruled on 2026-09-26 (DECIDED on hstack#1696 and #1749): one shared
    admission gate for every repo on the host, priced on MEMORY (and CPU).

    A lane is admitted while the KERNEL reports no memory pressure (Darwin
    ``kern.memorystatus_vm_pressure_level`` below warn and no swap-out during
    the probe window; Linux PSI ``some avg10`` below its limit), unused memory
    is at or above a floor, its CPU fits the cores, AND it can take one of the
    semaphore's ``slot-*.lock`` files, so the lane-counting path and an explicit
    HSTACK_CI_HOST_SEMAPHORE_SLOTS see it. "Unused" is Linux ``MemAvailable``,
    or macOS free + speculative + purgeable pages.

    Declared peaks are recorded and REPORTED, never subtracted from that
    reading (hstack#1749, 2026-10-03). On a healthy 128 GiB host it read
    0.5-3.9 GiB beside 48 GiB of inactive pages the kernel reclaims on demand,
    so "unused - owed - peak >= floor" kept every lane waiting for its whole
    deadline. Kernel pressure is the signal; the floor is the absolute backstop
    (docs/ci_optimization_audit.d/1749-kernel-pressure-gate).

RECORDS (crash-safe)
    ``<lock_dir>/admissions/<pid>.json`` (pid, kernel start time, peak, CPU,
    slot, job label); the admitting process then ``exec``s the lane, so the pid
    IS the lane. Dead or reused pids are reclaimed, loudly, by the next attempt,
    under the same flock mutex that serialises decide-and-record.

USAGE
    ``HSTACK_CI_HOST_ADMISSION=memory ci-host-semaphore.py run -- <cmd>``;
    ``ci_host_admission.py status <dir>`` prints the reading and live holders.
"""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ci_host_probe import (  # noqa: E402 -- sys.path bootstrap must precede the import
    AdmissionUnavailable,
    HostMemory,
    Proc,
    read_host_memory,
    read_process_table,
    tree_rss_mib,
)

# Per-worker resident size of one hstack quality-lane xdist worker, measured
# with ``ps`` during hstack#1780's lane on 2026-09-04 (eight workers, ~857,000
# KB apiece; docs/ci_optimization_audit.d/suite-exceeds-its-ceiling). It is an
# UPPER bound -- forked workers share pages -- which is the safe side for a
# default: a lane that declares nothing is priced at the most it was seen using.
MEASURED_WORKER_RSS_KIB = 857_000
PEAK_ENV = "HSTACK_CI_HOST_ADMISSION_PEAK_MIB"
FLOOR_ENV = "HSTACK_CI_HOST_ADMISSION_FLOOR_MIB"
# Floor default: an absolute backstop below every healthy reading recorded on
# the CI Mac (0.5 GiB minimum on 2026-10-03), so it refuses only a host that is
# out of memory before the kernel has raised its pressure level.
FLOOR_DEFAULT_MIB = 256
RECORDS_DIR = "admissions"
MUTEX_FILE = "admission.mutex"
MUTEX_WAIT_SECONDS = 30.0
REPORT_EVERY_SECONDS = 60.0
# OPERATOR DECIDED 2026-10-23 (hstack#3340): when NO admitted lane or semaphore slot holds capacity, the
# refusal comes from memory this gate never admitted (a desktop session, a leak). Nothing the gate does
# can release it, so waiting out the whole timeout only delays the same fail-open: a LuminaSpot desktop
# Mac sat at pressure 'warn' for hours and every 90 s lane paid 720 s. The admission rule is unchanged
# (hstack#1749's warn still refuses); only a holder-less wait ends after this long, still recorded.
NO_HOLDER_WAIT_SECONDS = 60.0
# An unreadable record has no start time, so pid reuse cannot retire it. No CI
# job outlives the fleet's one-hour janitor bound (max timeout*60 + 900 <= 3600),
# so a record file older than that belongs to nobody.
UNREADABLE_MAX_AGE_SECONDS = 3600


@dataclass(frozen=True)
class Admission:
    pid: int
    start: str
    peak_mib: int
    cpu: int
    label: str
    status: str = "admitted"
    slot: str = ""  # the slot-*.lock this lane holds, so it is not charged twice


@dataclass(frozen=True)
class Decision:
    admit: bool
    reason: str  # names the reading, the arithmetic and every holder
    held: bool = True  # an admitted lane or a semaphore slot holds capacity (False = nobody it admitted)


def say(msg: str, loud: bool = False) -> None:
    print(f"{'::warning::' if loud else ''}ci-host-admission: {msg}", file=sys.stderr, flush=True)


def default_peak_mib(cpu: int) -> int:
    """A lane's peak when it declares none: its width times the measured worker."""
    return cpu * MEASURED_WORKER_RSS_KIB // 1024


def describe(admission: Admission, table: dict[int, Proc]) -> str:
    resident = tree_rss_mib(admission.pid, table)
    return (f"pid {admission.pid} [{admission.label}] peak {admission.peak_mib} MiB "
            f"({resident} MiB resident now), cpu {admission.cpu}, {admission.status}")


def load_admissions(lock_dir: Path, price: Admission) -> list[Admission]:
    """Every record; an unreadable one is reported and charged ``price``'s peak and CPU."""
    found = []
    for path in sorted((lock_dir / RECORDS_DIR).glob("*.json")):
        try:
            record = Admission(**json.loads(path.read_text()))
            if not all(isinstance(v, int) for v in (record.pid, record.peak_mib, record.cpu)):
                raise ValueError("pid/peak_mib/cpu must be integers")
            found.append(record)
        except (OSError, ValueError, TypeError) as exc:
            if not path.stem.isdigit():
                say(f"ignoring foreign file {path} ({exc})", loud=True)
                continue
            say(f"unreadable admission record {path} ({exc}); charging it this lane's price", loud=True)
            found.append(Admission(int(path.stem), "", price.peak_mib, price.cpu, f"unreadable {path.name}"))
    return found


def holds(admission: Admission, table: dict[int, Proc]) -> bool:
    """Same pid AND kernel start time (a reused pid is not the holder); an
    unreadable record (no start) counts while its pid lives."""
    return admission.pid in table and admission.start in ("", table[admission.pid].start)


def reap(lock_dir: Path, admissions: list[Admission], table: dict[int, Proc]) -> list[Admission]:
    """Unlink dead holders' records, loudly; only ``attempt`` calls it, under the mutex."""
    live = []
    for admission in admissions:
        path = lock_dir / RECORDS_DIR / f"{admission.pid}.json"
        if admission.start == "" and _age(path) > UNREADABLE_MAX_AGE_SECONDS:
            say(f"reclaimed unreadable admission record {path}: older than the "
                f"{UNREADABLE_MAX_AGE_SECONDS}s job ceiling, so no live job owns it", loud=True)
            path.unlink(missing_ok=True)
            continue
        if holds(admission, table):
            live.append(admission)
            continue
        say(f"reclaimed admission of dead holder pid {admission.pid} [{admission.label}] "
             f"(peak {admission.peak_mib} MiB, cpu {admission.cpu})")
        path.unlink(missing_ok=True)
    return live


def _age(path: Path) -> float:
    try:
        return time.time() - path.stat().st_mtime
    except FileNotFoundError:
        return 0.0


def decide(request: Admission, host: HostMemory, live: list[Admission], table: dict[int, Proc],
           floor_mib: int, cores: int, legacy: tuple[list[str], int]) -> Decision:
    """Admit iff the kernel reports no memory pressure, unused memory >= floor, and declared CPU fits.

    ``legacy`` is (held slot files of the lane-counting semaphore, CPU per such
    lane). Those holders record no pid, so only their CPU can be charged.
    What admitted lanes still owe is reported, not subtracted (module doc).
    """
    legacy_slots, legacy_cpu = legacy
    outstanding = sum(max(0, a.peak_mib - tree_rss_mib(a.pid, table)) for a in live)
    memory_ok = not host.pressure_elevated and host.available_mib >= floor_mib
    cpu_used = sum(a.cpu for a in live) + len(legacy_slots) * legacy_cpu
    cpu_after = cores - cpu_used - request.cpu
    holders = [describe(a, table) for a in live]
    holders += [f"legacy semaphore slot {slot} held by a lane not using memory admission "
                f"(charged cpu {legacy_cpu}; its memory is visible only once allocated)"
                for slot in legacy_slots]
    reason = (f"pressure {'ELEVATED' if host.pressure_elevated else 'clear'} ({host.pressure}); "
              f"{host.available_mib} MiB unused ({host.source}) vs floor {floor_mib} MiB; peak "
              f"{request.peak_mib} MiB requested, {outstanding} MiB still owed to admitted lanes "
              f"(reported, not subtracted); cpu {cpu_used}+{request.cpu} of {cores}; "
              f"holders: {'; '.join(holders) or 'none'}")
    return Decision(memory_ok and cpu_after >= 0, reason, held=bool(holders))


def write_record(lock_dir: Path, admission: Admission) -> None:
    records = lock_dir / RECORDS_DIR
    records.mkdir(parents=True, exist_ok=True)
    tmp = records / f".{admission.pid}.json.tmp"
    tmp.write_text(json.dumps(asdict(admission), sort_keys=True))
    os.replace(tmp, records / f"{admission.pid}.json")


def locked_mutex(lock_dir: Path, clock: Callable[[], float] = time.monotonic) -> int:
    """Take the decide-and-record mutex without ever blocking uninterruptibly."""
    fd = os.open(lock_dir / MUTEX_FILE, os.O_CREAT | os.O_RDWR, 0o666)
    deadline = clock() + MUTEX_WAIT_SECONDS
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if clock() >= deadline:
                os.close(fd)
                raise AdmissionUnavailable(f"{lock_dir / MUTEX_FILE} held for over {MUTEX_WAIT_SECONDS}s") from None
            time.sleep(0.05)


@dataclass(frozen=True)
class Gate:
    """Everything one admission attempt reads; injectable so tests fake the host."""
    lock_dir: Path
    floor_mib: int
    cores: int
    slots: SlotHooks
    memory: Callable[[], HostMemory]
    processes: Callable[[], dict[int, Proc]]


@dataclass(frozen=True)
class SlotHooks:
    """The lane-counting semaphore, as the gate sees it (supplied by its caller)."""
    held: Callable[[], list[str]]  # slot-*.lock file names locked right now
    lane_cpu: int  # CPU charged for a slot held by a lane with no admission record
    take: Callable[[], tuple[int, str] | None]  # (fd, name) of a freshly locked slot


def attempt(gate: Gate, request: Admission, force: bool = False,
            unless_held: bool = False) -> tuple[Decision, int | None]:
    """One locked decide-and-record pass -> (decision, held slot fd when admitted).

    ``force`` records a fail-open admission; with ``unless_held`` only when this locked
    pass still finds no holder (hstack#3340's 60 s path). A lane admitted on memory must also
    take a slot, so slot-mode lanes and the operator's slot cap both count it.
    """
    fd = locked_mutex(gate.lock_dir)
    try:
        table = gate.processes()
        live = [a for a in reap(gate.lock_dir, load_admissions(gate.lock_dir, request), table) if a.pid != request.pid]
        legacy = ([s for s in gate.slots.held() if s not in {a.slot for a in live}], gate.slots.lane_cpu)
        decision = decide(request, gate.memory(), live, table, gate.floor_mib, gate.cores, legacy)
        slot = gate.slots.take() if decision.admit else None
        if decision.admit and slot is None:
            decision = Decision(False, f"{decision.reason}; every host-semaphore slot is held", held=True)
        if decision.admit or (force and not (unless_held and decision.held)):
            granted = replace(request, slot=slot[1]) if slot else replace(request, status="failed-open")
            try:
                write_record(gate.lock_dir, granted)
            except OSError:
                if slot:
                    os.close(slot[0])  # never carry a slot into the degrade path
                raise
        return decision, slot[0] if slot else None
    finally:
        os.close(fd)


def wait_for_admission(gate: Gate, request: Admission, timeout: float, poll: float,
                       clock: Callable[[], float] = time.monotonic) -> int | None:
    """Poll until admitted (the held slot fd), or fail open (None, recorded) at the deadline or once
    NO_HOLDER_WAIT_SECONDS have passed with no admitted holder."""
    deadline, last_report, unheld_since = clock() + timeout, float("-inf"), None
    while True:
        decision, slot_fd = attempt(gate, request)
        if slot_fd is not None:
            say(f"admitted pid {request.pid} [{request.label}]: {decision.reason}")
            return slot_fd
        now = clock()
        unheld_since = None if decision.held else (now if unheld_since is None else unheld_since)
        no_holder = unheld_since is not None and now - unheld_since >= NO_HOLDER_WAIT_SECONDS
        if now >= deadline or no_holder:
            final = now >= deadline
            decision, slot_fd = attempt(gate, request, force=True, unless_held=not final)
            if slot_fd is not None:
                say(f"admitted pid {request.pid} [{request.label}] at the deadline: {decision.reason}")
                return slot_fd
            if final or not decision.held:
                _say_failed_open(decision, f"{timeout:.0f}s" if final else
                                 f"{NO_HOLDER_WAIT_SECONDS:.0f}s with no admitted holder")
                return None
            unheld_since = None  # a holder appeared in the locked re-check: the full wait applies again
        if now - last_report >= REPORT_EVERY_SECONDS:
            say(f"WAITING pid {request.pid} [{request.label}]: {decision.reason}")
            last_report = now
        time.sleep(max(0.0, min(poll, deadline - now)))


def _say_failed_open(decision: Decision, waited: str) -> None:
    say(f"not admitted after {waited} -- running WITHOUT admission (fail-open, recorded "
        f"so later lanes count it): {decision.reason}", loud=True)


def positive_env(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    if not raw.isdigit() or int(raw) < 1:
        raise AdmissionUnavailable(f"{name}={raw!r} is not a positive integer (MiB)")
    return int(raw)


def job_label() -> str:
    run, env = os.environ.get("GITHUB_RUN_ID"), os.environ
    return f"{env.get('GITHUB_REPOSITORY')} run {run} job {env.get('GITHUB_JOB')}" if run else f"local {os.getcwd()}"


def own_request(cpu: int, table: dict[int, Proc]) -> Admission:
    """This process's declaration: peak from PEAK_ENV, else the measured default."""
    pid = os.getpid()
    if pid not in table:
        raise AdmissionUnavailable(f"own pid {pid} missing from the process table")
    peak = positive_env(PEAK_ENV, default_peak_mib(cpu))
    return Admission(pid, table[pid].start, peak, cpu, job_label())


def admit(lock_dir: Path, cpu: int, cores: int, timeout: float, poll: float, slots: SlotHooks) -> int | None:
    """Block until admitted (returns the slot fd to keep); None means it failed open.

    Raises AdmissionUnavailable BEFORE recording anything when the host cannot
    be measured or the declaration is invalid, so the caller can degrade.
    """
    read_host_memory()  # an unmeasurable host degrades here, before any record is written
    floor = positive_env(FLOOR_ENV, FLOOR_DEFAULT_MIB)
    request = own_request(cpu, read_process_table())
    if cpu > cores:  # it would never fit, not even on an idle host: every run waited, then started without admission
        say(f"the lane declares {cpu} CPUs and this host has {cores}: it is charged {cores}")
        request = replace(request, cpu=cores)
    gate = Gate(lock_dir, floor, cores, slots, read_host_memory, read_process_table)
    return wait_for_admission(gate, request, timeout, poll)


def status(argv: list[str]) -> int:
    """``status <lock_dir>``: the host reading and every live admission, by name."""
    if len(argv) != 3 or argv[1] != "status":
        print(f"usage: {os.path.basename(argv[0])} status <lock_dir>", file=sys.stderr)
        return 2
    lock_dir, table = Path(argv[2]), read_process_table()
    records = load_admissions(lock_dir, Admission(0, "", 0, 0, "status"))  # read-only: never reaps
    host = read_host_memory()
    print(f"host: {host.available_mib} MiB unused of {host.total_mib} MiB ({host.source}); "
          f"pressure {'ELEVATED' if host.pressure_elevated else 'clear'} ({host.pressure})")
    for a in records:
        print(describe(a, table) if holds(a, table) else f"stale pid {a.pid} [{a.label}] (next admission reclaims)")
    if not records:
        print("no admissions")
    return 0


if __name__ == "__main__":
    sys.exit(status(sys.argv))
