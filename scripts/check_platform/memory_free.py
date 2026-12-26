"""``host`` section: free disk and free RAM of every machine the actor budgets measure.

Ported from a consumer's reference implementation (the reference-port programme, row a32). ``memory_free_disk/<m>``
and ``memory_free_ram/<m>``, one of each per machine, graded on the measure already stored (``machine_readings``): the
board opens no connection for them. The declared limits are ``actor_budgets.machines`` (``machine_config``).

Disk. FAIL under the machine's floor, WARN under what the work it must take needs:

* this host: the floor is ``disk_floor_gib``, else the higher of ``host_disk.floor_gib`` and
  :data:`HOST_FLOOR_GIB`; the need is ``disk_need_gib``, else the disk ``actor_resources.research_floor`` reserves;
* any other machine with a ``disk_floor_gib``: that floor and its ``disk_need_gib``;
* a machine without one: the used-percentage bands (``disk_warn_used_percent``, ``disk_fail_used_percent``), and on a
  CI box also :data:`CI_FAIL_GIB` and :data:`CI_WARN_GIB`. The percentage counts the blocks a file system reserves
  for root as used, so it can read higher than ``df`` and never lower.

RAM. This host on macOS: the kernel's own memory-pressure level, the one reading nobody stores (a local ``sysctl``):
normal passes, warning WARNs, critical FAILs. Every other machine: FAIL when its available RAM is under
``ram_floor_gib``, else under ``ram_floor_percent`` of its RAM.

A machine with no usable newest measure is UNKNOWN on both rows, and so is one whose RAM floor cannot be told.
"""

from __future__ import annotations

import platform
from collections.abc import Callable
from functools import partial
from typing import Final

from check_platform.context import guarded, run_command
from check_platform.machine_config import KEY, THIS_HOST, MachinesConfig
from check_platform.machine_readings import CI, GIB, Machines, Reading
from check_platform.rows import VALUE_CHARS, MeasureError, Row, Status

SECTION: Final = "host"
DISK, RAM = "memory_free_disk/", "memory_free_ram/"
#: The canonical "free disk first" line of the development host (docs/disk_hygiene.md).
HOST_FLOOR_GIB: Final = 20.0
#: A CI box: under the first a job may run out of disk, under the second its disk janitor is already reclaiming.
CI_FAIL_GIB, CI_WARN_GIB = 3.0, 8.0
#: xnu's ``kern.memorystatus_vm_pressure_level``: normal, warning, critical.
PRESSURE: Final = {1: (Status.PASS, "normal"), 2: (Status.WARN, "warning"), 4: (Status.FAIL, "critical")}
PRESSURE_ARGV: Final = ("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level")
RAM_TARGET: Final = "available RAM at or above the machine's floor"
PRESSURE_TARGET: Final = "kernel memory pressure normal (WARN at warning, FAIL at critical)"
Limit = tuple[bool, Status, str]


def pressure_level() -> int | None:
    """This host's memory-pressure level; None on a system that has none (anything but macOS)."""
    if platform.system() != "Darwin":
        return None
    done = run_command(PRESSURE_ARGV, timeout=30.0)
    text = done.stdout.strip()
    if done.returncode != 0 or not text.isdigit():
        raise MeasureError(" ".join(PRESSURE_ARGV), f"exit {done.returncode}, printed {text!r}: {done.stderr[-200:]}")
    return int(text)


def _unread(rid: str, reading: Reading, target: str) -> Row:
    return Row(rid, SECTION, Status.UNKNOWN, f"{reading.name}: {reading.problem}"[:VALUE_CHARS], target,
               (str(reading.log),), f"run `{reading.record}` and fix what it reports; until it answers the machine is "
               "not graded")


def _bands(reading: Reading, config: MachinesConfig, free: float) -> list[Limit]:
    """The limits of a machine with no floor of its own."""
    size = reading.total("disk_gib", "capacity")
    if not size:
        raise MeasureError(reading.record, f"{reading.name}: the measure holds no disk size, so no used percentage")
    used = 100 * (size - free) / size
    limits = [(used >= config.disk_fail_used_percent, Status.FAIL, f"at {config.disk_fail_used_percent:g} % used"),
              (used >= config.disk_warn_used_percent, Status.WARN, f"at {config.disk_warn_used_percent:g} % used")]
    if reading.kind == CI:
        limits.insert(0, (free < CI_FAIL_GIB, Status.FAIL, f"under {CI_FAIL_GIB:g} GiB free (a CI job needs it)"))
        limits.append((free < CI_WARN_GIB, Status.WARN, f"under {CI_WARN_GIB:g} GiB free (the disk janitor's floor)"))
    return limits


def _limits(reading: Reading, machines: Machines, free: float) -> list[Limit]:
    """(crossed, the grade it gives, the limit in words), the FAIL ones first."""
    machine, floor, need = reading.machine, reading.machine.disk_floor_gib, reading.machine.disk_need_gib
    if reading.kind == THIS_HOST:
        floor = max(HOST_FLOOR_GIB, machines.host_disk_floor_gib) if floor is None else floor
        need = reading.total("disk_gib", "research_floor") if need is None else need
    limits = _bands(reading, machines.config, free) if floor is None else [
        (free < floor, Status.FAIL, f"under the {floor:g} GiB floor")]
    if need and need > (floor or 0):
        why = "disk_need_gib" if machine.disk_need_gib is not None else "the reserved research floor"
        limits.append((free < need, Status.WARN, f"under the {need:g} GiB its work needs ({why})"))
    return limits


def _disk_action(reading: Reading) -> str:
    if reading.kind == THIS_HOST:
        return "free disk with /clean-disk (reap merged worktrees first)"
    return (f"find what holds the disk of {reading.name} and reclaim it (a CI box: its disk janitor and `docker system "
            "df`; a research box: the uploads no run needs)")


def free_gib(reading: Reading) -> float:
    """The free disk of a usable measure; one that holds none is a :class:`MeasureError`."""
    exact = reading.total("disk_gib", "free_bytes")
    free = reading.total("disk_gib", "free") if exact is None else exact / GIB
    if free is None:
        raise MeasureError(reading.record, f"{reading.name}: the measure holds no free disk")
    return free


def disk_row(reading: Reading, machines: Machines) -> Row:
    """One machine's free disk at its newest stored measure."""
    rid = DISK + reading.name
    if reading.problem:
        return _unread(rid, reading, "free disk above the machine's floor and what its work needs")
    free = free_gib(reading)
    limits = _limits(reading, machines, free)
    target = "; ".join(f"{status.value} {text}" for _, status, text in limits)
    size = reading.total("disk_gib", "capacity")
    value = f"{reading.label}: {free:.1f} GiB free" + (f" of {size:.1f}" if size is not None else "")
    hit = next(((status, text) for crossed, status, text in limits if crossed), None)
    if hit is None:
        return Row(rid, SECTION, Status.PASS, value, target, (str(reading.log),))
    return Row(rid, SECTION, hit[0], f"{value}; {hit[1]}", target, (str(reading.log),), _disk_action(reading))


def _pressure_row(rid: str, level: int) -> Row:
    if level not in PRESSURE:
        raise MeasureError(" ".join(PRESSURE_ARGV), f"unknown memory-pressure level {level}")
    status, word = PRESSURE[level]
    action = "" if status is Status.PASS else ("name the largest processes (`top -l 1 -o mem -n 15`) and queue or "
                                              "shrink new work; never kill another session's")
    return Row(rid, SECTION, status, f"kernel memory pressure level {level} ({word})", PRESSURE_TARGET, (), action)


def _available(reading: Reading) -> float | None:
    """Capacity less used; a research box's measure holds its available RAM alone, as what is ``left``."""
    capacity, used = reading.total("ram_gib", "capacity"), reading.total("ram_gib", "used")
    if capacity is not None:
        return None if used is None else max(0.0, capacity - used)
    return reading.total("ram_gib", "left")


def _ram_floor(reading: Reading, config: MachinesConfig) -> tuple[float, str]:
    if reading.machine.ram_floor_gib is not None:
        return reading.machine.ram_floor_gib, f"`{KEY}.hosts.{reading.name}.ram_floor_gib`"
    capacity = reading.total("ram_gib", "capacity")
    if capacity is None:
        raise MeasureError(f"read `{KEY}.hosts.{reading.name}`", f"{reading.name}: its measure holds no RAM size and "
                           "it declares no `ram_floor_gib`, so no floor can be told")
    return capacity * config.ram_floor_percent / 100, f"{config.ram_floor_percent:g} % of its RAM"


def ram_row(reading: Reading, machines: Machines, level: Callable[[], int | None]) -> Row:
    """One machine's free RAM: this host's pressure level where there is one, else the newest stored measure."""
    rid = RAM + reading.name
    pressure = level() if reading.kind == THIS_HOST else None
    if pressure is not None:
        return _pressure_row(rid, pressure)
    if reading.problem:
        return _unread(rid, reading, RAM_TARGET)
    free = _available(reading)
    if free is None:
        raise MeasureError(reading.record, f"{reading.name}: the measure holds no available RAM")
    floor, source = _ram_floor(reading, machines.config)
    value, target = f"{reading.label}: {free:.1f} GiB of RAM available", f"at least {floor:.1f} GiB, {source}"
    if free >= floor:
        return Row(rid, SECTION, Status.PASS, value, target, (str(reading.log),))
    return Row(rid, SECTION, Status.FAIL, value, target, (str(reading.log),),
               f"name what holds the RAM of {reading.name} and queue its new work elsewhere; never kill a running job")


def rows(machines: Machines, level: Callable[[], int | None] = pressure_level) -> list[Row]:
    """The disk row then the RAM row of every machine."""
    found: list[Row] = []
    for reading in machines.readings:
        found += guarded(DISK + reading.name, SECTION, "free disk", partial(disk_row, reading, machines))
        found += guarded(RAM + reading.name, SECTION, RAM_TARGET, partial(ram_row, reading, machines, level))
    return found
