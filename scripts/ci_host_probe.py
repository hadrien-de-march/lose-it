#!/usr/bin/env python3
"""Host readings for ``ci_host_admission.py``: memory, kernel memory pressure and the process table.

Split out so the admission logic stays one reviewable file. Pure parsing
functions take text so tests feed canned ``vm_stat`` / ``/proc/meminfo`` /
``ps`` output; the ``read_*`` functions run the probes and raise
``AdmissionUnavailable`` rather than guess when one cannot be read.

The memory reading must stay in step with ``hstack.compute_pool.host_memory``
(the packaged pool cannot import this synced script): unused memory is macOS
free + speculative + purgeable pages or Linux ``MemAvailable``, and PRESSURE is
the kernel's own judgement -- ``kern.memorystatus_vm_pressure_level`` at warn (2)
or critical (4), or any ``vm_stat`` Swapouts during ``SWAP_WINDOW_SECONDS``, on
Darwin; PSI ``some avg10 >= PSI_SOME_AVG10_LIMIT`` on Linux, with no PSI file
meaning the floor alone applies (docs/ci_optimization_audit.d/1749-kernel-pressure-gate).
An elevated Darwin reading also names the largest memory footprints, in both
implementations (hstack#3004).
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

PS_ARGV = ("ps", "-A", "-o", "pid=,ppid=,rss=,lstart=")
PRESSURE_SYSCTL = "kern.memorystatus_vm_pressure_level"
DARWIN_LEVELS = {1: "normal", 2: "warn", 4: "critical"}
SWAP_WINDOW_SECONDS = 2.0
PSI_PATH = Path("/proc/pressure/memory")
PSI_SOME_AVG10_LIMIT = 10.0
# The largest footprints a pressure refusal names (hstack#3004): one sample, sorted by footprint, which
# counts compressed pages (RSS does not). Measured at 0.65 s on the loaded CI Mac; run only when refusing.
HOLDERS_SHOWN = 3
TOP_ARGV = ("top", "-l", "1", "-n", str(HOLDERS_SHOWN), "-o", "mem", "-stats", "pid,command,mem")


class AdmissionUnavailable(Exception):
    """The gate cannot measure or record; the caller must say so and degrade."""


@dataclass(frozen=True)
class Proc:
    pid: int
    ppid: int
    rss_kib: int
    start: str


@dataclass(frozen=True)
class HostMemory:
    available_mib: int
    total_mib: int
    source: str
    pressure_elevated: bool
    pressure: str  # the reading that decided pressure_elevated


def parse_vm_stat(text: str) -> tuple[int, dict[str, int]]:
    """``vm_stat`` output -> (page size, {label: pages})."""
    lines = text.splitlines()
    if not lines or "page size of" not in lines[0]:
        raise AdmissionUnavailable(f"unrecognised vm_stat header: {lines[:1]!r}")
    page_size = int(lines[0].split("page size of")[1].split()[0])
    pages: dict[str, int] = {}
    for line in lines[1:]:
        label, _, value = line.rpartition(":")
        if value.strip().rstrip(".").isdigit():
            pages[label.strip().strip('"')] = int(value.strip().rstrip("."))
    return page_size, pages


def vm_stat_counts(pages: dict[str, int], wanted: tuple[str, ...]) -> list[int]:
    missing = [key for key in wanted if key not in pages]
    if missing:
        raise AdmissionUnavailable(f"vm_stat lacks {missing}; observed labels {sorted(pages)}")
    return [pages[key] for key in wanted]


def darwin_available_mib(text: str) -> int:
    """free + speculative + purgeable; inactive/file-backed excluded (see module doc)."""
    page_size, pages = parse_vm_stat(text)
    return sum(vm_stat_counts(pages, ("Pages free", "Pages speculative", "Pages purgeable"))) * page_size // (1 << 20)


def darwin_pressure(level_text: str, first: str, second: str) -> tuple[bool, str]:
    """(elevated, detail) from the pressure sysctl and two vm_stat samples SWAP_WINDOW_SECONDS apart."""
    raw = level_text.strip()
    if not raw.isdigit() or int(raw) not in DARWIN_LEVELS:
        raise AdmissionUnavailable(f"sysctl -n {PRESSURE_SYSCTL}: expected one of {sorted(DARWIN_LEVELS)}; "
                                   f"observed {raw!r}")
    page_size, pages = parse_vm_stat(first)
    before, compressor = vm_stat_counts(pages, ("Swapouts", "Pages occupied by compressor"))
    (after,) = vm_stat_counts(parse_vm_stat(second)[1], ("Swapouts",))
    if after < before:
        raise AdmissionUnavailable(f"vm_stat Swapouts went backwards: {before} -> {after}")
    level = int(raw)
    detail = (f"{PRESSURE_SYSCTL}={level} ({DARWIN_LEVELS[level]}), swapouts +{after - before} over "
              f"{SWAP_WINDOW_SECONDS:g}s, compressor {compressor * page_size // (1 << 20)} MiB")
    return level >= 2 or after > before, detail


def linux_pressure(psi_text: str | None) -> tuple[bool, str]:
    """(elevated, detail) from ``/proc/pressure/memory``; None (no PSI) leaves the floor alone in charge."""
    if psi_text is None:
        return False, f"{PSI_PATH} absent (kernel without PSI): MemAvailable floor only"
    for line in psi_text.splitlines():
        fields = line.split()
        if fields and fields[0] == "some":
            values = {key: value for key, _, value in (field.partition("=") for field in fields[1:])}
            try:
                avg10 = float(values["avg10"])
            except (KeyError, ValueError):
                break
            return avg10 >= PSI_SOME_AVG10_LIMIT, f"{PSI_PATH} some avg10={avg10:g} (limit {PSI_SOME_AVG10_LIMIT:g})"
    raise AdmissionUnavailable(f"{PSI_PATH}: no readable 'some avg10=' line; observed {psi_text[:200]!r}")


def linux_meminfo_mib(text: str) -> tuple[int, int]:
    """(MemAvailable, MemTotal) in MiB from ``/proc/meminfo``."""
    fields: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key] = int(parts[0]) // 1024
    if "MemAvailable" not in fields or "MemTotal" not in fields:
        raise AdmissionUnavailable("/proc/meminfo lacks MemAvailable/MemTotal")
    return fields["MemAvailable"], fields["MemTotal"]


def _capture(argv: list[str]) -> str:
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=30,
                              env={**os.environ, "LC_ALL": "C"}, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AdmissionUnavailable(f"{argv[0]} failed: {exc}") from exc
    if done.returncode != 0:
        raise AdmissionUnavailable(f"{' '.join(argv)} exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def _darwin_memory(sleep: Callable[[float], None]) -> HostMemory:
    first = _capture(["vm_stat"])
    total = int(_capture(["sysctl", "-n", "hw.memsize"]).strip()) // (1024 * 1024)
    level = _capture(["sysctl", "-n", PRESSURE_SYSCTL])
    sleep(SWAP_WINDOW_SECONDS)
    elevated, detail = darwin_pressure(level, first, _capture(["vm_stat"]))
    if elevated:
        detail = f"{detail}; {_largest_footprints()}"
    return HostMemory(darwin_available_mib(first), total, "vm_stat free+speculative+purgeable", elevated, detail)


def parse_top_holders(text: str, shown: int = HOLDERS_SHOWN) -> str:
    """``top -l 1 -o mem -stats pid,command,mem`` -> ``"fseventsd[389] 79G, ..."``, largest first."""
    lines = text.splitlines()
    headers = [index for index, line in enumerate(lines) if line.split()[:3] == ["PID", "COMMAND", "MEM"]]
    rows = [line.split() for line in lines[headers[-1] + 1:]] if headers else []
    holders = [f"{' '.join(row[1:-1])}[{row[0]}] {row[-1]}" for row in rows if len(row) >= 3 and row[0].isdigit()]
    if not holders:
        raise AdmissionUnavailable(f"top: no process row under a 'PID COMMAND MEM' header; observed {text[-200:]!r}")
    return ", ".join(holders[:shown])


def _largest_footprints() -> str:
    """What holds the memory. Diagnosis only: a failed probe is stated, never raised, so it cannot turn a
    pressure reading into an unavailable one."""
    try:
        return f"largest footprints: {parse_top_holders(_capture(list(TOP_ARGV)))}"
    except AdmissionUnavailable as exc:
        return f"largest footprints unreadable: {exc}"


def _psi_text() -> str | None:
    try:
        return PSI_PATH.read_text()
    except FileNotFoundError:
        return None


def read_host_memory(sleep: Callable[[float], None] = time.sleep) -> HostMemory:
    """Measure the host now; any unreadable probe raises AdmissionUnavailable, never 'no pressure'."""
    try:
        if sys.platform == "darwin":
            return _darwin_memory(sleep)
        if sys.platform.startswith("linux"):
            available, total = linux_meminfo_mib(Path("/proc/meminfo").read_text())
            elevated, detail = linux_pressure(_psi_text())
            return HostMemory(available, total, "/proc/meminfo MemAvailable", elevated, detail)
    except (OSError, ValueError) as exc:
        raise AdmissionUnavailable(f"memory probe unreadable: {exc}") from exc
    raise AdmissionUnavailable(f"no memory probe for platform {sys.platform!r}")


def parse_process_table(text: str) -> dict[int, Proc]:
    """``ps -A -o pid=,ppid=,rss=,lstart=`` -> {pid: Proc}; malformed rows skipped."""
    table: dict[int, Proc] = {}
    for line in text.splitlines():
        fields = line.split(None, 3)
        if len(fields) == 4 and all(f.isdigit() for f in fields[:3]):
            pid, ppid, rss = (int(f) for f in fields[:3])
            table[pid] = Proc(pid, ppid, rss, " ".join(fields[3].split()))
    return table


def read_process_table() -> dict[int, Proc]:
    return parse_process_table(_capture(list(PS_ARGV)))


def tree_rss_mib(pid: int, table: dict[int, Proc]) -> int:
    """Resident size of ``pid`` and every descendant."""
    children: dict[int, list[int]] = {}
    for proc in table.values():
        children.setdefault(proc.ppid, []).append(proc.pid)
    total, stack, seen = 0, [pid], set()
    while stack:
        current = stack.pop()
        if current in seen or current not in table:
            continue
        seen.add(current)
        total += table[current].rss_kib
        stack.extend(children.get(current, []))
    return total // 1024
