"""How many pytest partitions a shard may run at once, and how many files one may hold.

``pytest.partitions: N`` used to start all N processes together, whatever they weigh. In the reference
consumer that shape lost two shards of one full run to the kernel's OOM killer on 3.8 GiB boxes: memory grows
with the test files one pytest process imports and runs, so a full shard outgrows a shape sized on a sample.
Capping the concurrency alone would not have been enough: one of those shards died with two partitions alive,
because each held 677 files.

So N is a REQUEST and two things are derived from the memory the shard may use:

1. ``files_cap``: the box is sized for as many slots as get ``SLOT_BASES`` times the import base each; a
   partition is capped at the files whose planned footprint fits one such slot, and the partition COUNT rises
   until the largest one fits.
2. ``slots``: how many partitions run at once, as many as fit side by side at the planned footprint of the
   largest partition actually built. It never exceeds the N the job asked for.

``slots x planned footprint of the largest partition <= available memory`` therefore holds by construction.

The memory available is the smaller of the shard's own admission (``pytest.memory_mib``, which the executor
reserves from the host semaphore) and the box's ``MemTotal`` less a reserve for everything that is not a
partition. A host without ``/proc/meminfo`` (macOS) is planned on the admission alone. On Linux an unreadable
``/proc/meminfo`` refuses the shard: the concurrency is never guessed.

The constants are knobs of ``pytest.partition_memory`` in ``.hstack.yaml`` (``ci_lane_pytest_args.py``).

Guard test: tests/test_ci_partition_memory_plan.py
"""

from __future__ import annotations

import math
import os
import resource
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ci_lane_pytest_args import PartitionMemory
from ci_unit_shard_files import assign_shards

#: Test seam, and the way to plan on another box's numbers: a file in ``/proc/meminfo`` form.
MEMINFO_ENV = "CI_PARTITION_MEMINFO_PATH"
#: The least memory worth opening a slot for, in import bases: at least two thirds of a slot then pays for
#: tests rather than for one more copy of the interpreter and the application.
SLOT_BASES = 3
_KIB_PER_MIB = 1024


@dataclass(frozen=True)
class MemoryPlan:
    """The shape that runs: ``partitions`` in all, ``slots`` of them at once."""

    available_mib: int
    sizing_slots: int
    files_cap: int
    partitions: int
    largest_files: int
    slots: int


def footprint_mib(files: int, knobs: PartitionMemory) -> int:
    """Planned memory of one pytest partition holding ``files`` test files."""
    return knobs.base_mib + knobs.mib_per_file * files


def mem_total_mib(text: str, source: str) -> int:
    """``MemTotal`` of a ``/proc/meminfo`` text; an absent or malformed row raises, naming it."""
    for line in text.splitlines():
        fields = line.split()
        if fields[:1] == ["MemTotal:"]:
            if len(fields) == 3 and fields[1].isdigit() and int(fields[1]) > 0 and fields[2] == "kB":
                return int(fields[1]) // _KIB_PER_MIB
            raise ValueError(f"{source}: malformed MemTotal row {line!r}; cannot size the pytest partitions")
    raise ValueError(f"{source}: no MemTotal row; cannot size the pytest partitions")


def host_memory_mib() -> int | None:
    """The box's ``MemTotal``, or ``None`` on a host that has no ``/proc/meminfo`` by design."""
    named = os.environ.get(MEMINFO_ENV, "")
    if not named and not sys.platform.startswith("linux"):
        return None
    path = Path(named or "/proc/meminfo")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{path}: unreadable ({exc}); refusing to guess how many pytest partitions this box "
                         "can hold") from exc
    return mem_total_mib(text, str(path))


def available_mib(admitted_mib: int, host_mib: int | None, knobs: PartitionMemory) -> int:
    """What the partitions may use together: the admission, and never more than the box can give."""
    return admitted_mib if host_mib is None else min(admitted_mib, host_mib - knobs.os_reserve_mib)


def _largest(files: list[str], total: int, durations: dict[str, float] | None, sizes: dict[str, float]) -> int:
    return max(len(bucket) for bucket in assign_shards(files, total, durations, sizes, workers=1))


def _count_for(files: list[str], requested: int, cap: int, durations: dict[str, float] | None,
               sizes: dict[str, float]) -> tuple[int, int]:
    """``(partitions, largest)``: the least count >= ``requested`` whose ACTUAL largest group fits ``cap``.

    The balancer packs by duration, not by count, so ``ceil(files / cap)`` is only where the search starts: a
    file with a huge recorded duration gets a partition alone and the others share the rest.
    """
    total = min(max(requested, math.ceil(len(files) / cap)), len(files))
    largest = _largest(files, total, durations, sizes)
    while largest > cap and total < len(files):
        total += 1
        largest = _largest(files, total, durations, sizes)
    return total, largest


def build_plan(files: Sequence[str], requested: int, available: int, knobs: PartitionMemory,
               durations: dict[str, float] | None, sizes: dict[str, float]) -> MemoryPlan:
    """The plan for one shard's ``files``; raises when the memory cannot hold one single-file partition."""
    unique = sorted(set(files))
    if not unique or requested < 1:
        raise ValueError(f"cannot plan {requested} pytest partition(s) over {len(unique)} test file(s)")
    if available < footprint_mib(1, knobs):
        raise ValueError(f"{available} MiB available cannot hold ONE pytest partition ({footprint_mib(1, knobs)} "
                         "MiB planned for a single file): raise pytest.memory_mib, use a larger box, or correct "
                         "pytest.partition_memory")
    slot_floor = max(SLOT_BASES * knobs.base_mib, footprint_mib(1, knobs))
    sizing = min(requested, max(1, available // slot_floor))
    cap = (available // sizing - knobs.base_mib) // knobs.mib_per_file
    partitions, largest = _count_for(unique, requested, cap, durations, sizes)
    slots = min(requested, partitions, available // footprint_mib(largest, knobs))
    return MemoryPlan(available, sizing, cap, partitions, largest, slots)


def describe(plan: MemoryPlan, files: int, requested: int, knobs: PartitionMemory) -> str:
    """The decision on one line, with every number it was made from."""
    planned = footprint_mib(plan.largest_files, knobs)
    return (f"partition memory: {plan.available_mib} MiB available, sized for {plan.sizing_slots} slot(s) -> at most "
            f"{plan.files_cap} file(s) per partition ({knobs.base_mib} MiB base + {knobs.mib_per_file} MiB/file); "
            f"{files} file(s) -> {plan.partitions} partition(s) (requested {requested}), the largest "
            f"{plan.largest_files} file(s) = {planned} MiB planned; {plan.slots} at once")


def oom_kills(vmstat: Path = Path("/proc/vmstat")) -> int | str | None:
    """The kernel's count of OOM kills since boot; on Linux without one, why; ``None`` on a host that has no such file.

    World-readable, so it proves or refutes an OOM kill even where the kernel log needs a privilege.
    """
    try:
        rows = [line.split() for line in vmstat.read_text(encoding="utf-8").splitlines()]
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) and not sys.platform.startswith("linux"):
            return None
        return f"cannot read {vmstat}: {exc}"
    count = next((int(row[1]) for row in rows if len(row) == 2 and row[0] == "oom_kill" and row[1].isdigit()), None)
    return f"{vmstat} has no readable oom_kill row" if count is None else count


def peak_child_mib() -> int:
    """Peak resident memory of the largest single process this shard has started and waited for."""
    raw = int(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)
    # Linux counts it in KiB, macOS in bytes.
    return raw // _KIB_PER_MIB if sys.platform.startswith("linux") else raw // (_KIB_PER_MIB * _KIB_PER_MIB)


def report(plan: MemoryPlan, knobs: PartitionMemory, peak: int, kills_before: int | str | None,
           kills_after: int | str | None) -> list[str]:
    """What the run showed about the plan. Evidence only: no line changes an exit code."""
    planned = footprint_mib(plan.largest_files, knobs)
    lines = [f"ci_lane_execute: partition memory: the largest process peaked at {peak} MiB resident "
             f"({planned} MiB planned for the largest partition)"]
    if peak > planned:
        lines.append(f"::warning title=pytest partition over its memory plan::a process of this shard peaked at "
                     f"{peak} MiB resident, over the {planned} MiB planned; raise pytest.partition_memory.mib_per_file")
    unread = next((why for why in (kills_before, kills_after) if isinstance(why, str)), None)
    if unread:
        lines.append(f"::warning title=OOM evidence unavailable::{unread}; whether the kernel killed a process of this "
                     "shard for lack of memory is unknown")
    if isinstance(kills_before, int) and isinstance(kills_after, int) and kills_after > kills_before:
        lines.append(f"::warning title=kernel OOM killer::the kernel killed {kills_after - kills_before} process(es) "
                     "for lack of memory on this box while the partitions ran; raise pytest.partition_memory")
    return lines
