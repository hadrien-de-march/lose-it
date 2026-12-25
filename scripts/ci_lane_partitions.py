"""Run one shard's files as N plain-pytest partitions under the shard's ONE host admission.

Declared with ``pytest.partitions: N`` (hstack#2745, ported from QTP's pytest-unit
``ci-run-pytest-file-partitions.sh``). The shard's files are split by the SAME
weights the shard was balanced on (committed map, run snapshot or byte size),
deterministically and by whole files, into at most N groups. Each group runs as
its own plain ``pytest`` process, concurrently, through the executor's ordinary
single-process path, each with its OWN argument, selection, call-receipt and
duration-row files, so no two partitions share a receipt, and any configured
``--basetemp`` gets a per-partition subdirectory, so no partition wipes another's.

Every partition must finish and prove it executed test bodies. A partition that
exits nonzero, dies by a signal, or returns without an execution receipt fails
the shard, and the report names it: a partition that never finished can never
pass silently. Duration rows from every partition are merged into the shard's
one rows file, so recording is unchanged.

N is a request: how many partitions there are and how many run at once is derived from the
shard's memory (``ci_partition_memory_plan.py``) unless ``pytest.partition_memory: false``. A
free slot takes the next partition no slot has started; every partition runs, whatever failed before it.

Guard test: tests/test_ci_lane_partitions.py
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

import ci_partition_memory_plan as memory_plan
from ci_lane_pytest_args import PartitionMemory
from ci_unit_shard_files import assign_shards

#: The executor's single-process runner: (cwd, command, nodes, env, workdir) -> pytest exit code.
Runner = Callable[[Path, list[str], list[str], dict[str, str], PurePosixPath], int]


def split(nodes: Sequence[str], count: int, durations: dict[str, float] | None,
          sizes: dict[str, float]) -> list[list[str]]:
    """The shard's nodes in at most ``count`` nonempty groups of whole files, LPT-balanced."""
    files = sorted({node.split("::", 1)[0] for node in nodes})
    groups = [set(group) for group in assign_shards(files, count, durations, sizes, workers=1) if group]
    return [[node for node in nodes if node.split("::", 1)[0] in group] for group in groups]


def split_within_memory(nodes: Sequence[str], requested: int, durations: dict[str, float] | None,
                        sizes: dict[str, float], admitted_mib: int, knobs: PartitionMemory,
                        ) -> tuple[list[list[str]], memory_plan.MemoryPlan]:
    """The groups of the memory plan and the plan, both from the one balancer :func:`split` uses."""
    files = sorted({node.split("::", 1)[0] for node in nodes})
    available = memory_plan.available_mib(admitted_mib, memory_plan.host_memory_mib(), knobs)
    plan = memory_plan.build_plan(files, requested, available, knobs, durations, sizes)
    print(f"ci_lane_execute: {memory_plan.describe(plan, len(files), requested, knobs)}", flush=True)
    return split(nodes, plan.partitions, durations, sizes), plan


def _partition_env(env: dict[str, str], index: int, duration_env: str) -> dict[str, str]:
    base = Path(env["HSTACK_EXECUTION_ARGUMENT_FILE"]).parent / f"partition-{index}"
    base.mkdir()
    own = dict(env)
    own["HSTACK_EXECUTION_ARGUMENT_FILE"] = str(base / "selection.args")
    own["HSTACK_EXECUTION_CALL_FILE"] = str(base / "calls.jsonl")
    if duration_env in env:
        own[duration_env] = str(base / "durations.jsonl")
    return own


def _partition_command(command: list[str], index: int) -> list[str]:
    """``command`` with any ``--basetemp`` moved to a per-partition subdirectory.

    pytest wipes its basetemp on start, so two partitions sharing one would delete
    each other's live tmp files. Without ``--basetemp`` pytest's numbered, locked
    tmp dirs are already safe for concurrent processes, so nothing is added.
    """
    own: list[str] = []
    rewrite_next = False
    for arg in command:
        if rewrite_next:
            own.append(f"{arg.rstrip('/')}/partition-{index}")
            rewrite_next = False
        elif arg == "--basetemp":
            own.append(arg)
            rewrite_next = True
        elif arg.startswith("--basetemp="):
            own.append(f"--basetemp={arg.split('=', 1)[1].rstrip('/')}/partition-{index}")
        else:
            own.append(arg)
    return own


def _one(run: Runner, cwd: Path, command: list[str], nodes: list[str], env: dict[str, str],
         workdir: PurePosixPath) -> tuple[int, str]:
    try:
        return run(cwd, command, nodes, env, workdir), ""
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        return 2, str(exc)


def _verdict(index: int, total: int, nodes: list[str], outcome: tuple[int, str]) -> str:
    returncode, error = outcome
    files = len({node.split("::", 1)[0] for node in nodes})
    state = ("passed" if returncode == 0 else error or
             (f"terminated by signal {-returncode}" if returncode < 0 else f"exit {returncode}"))
    return f"partition {index}/{total}: {files} files, {len(nodes)} nodes: {state}"


def _merge_rows(env: dict[str, str], partition_envs: list[dict[str, str]], duration_env: str) -> None:
    if duration_env not in env:
        return
    rows = [Path(own[duration_env]) for own in partition_envs]
    Path(env[duration_env]).write_text("".join(path.read_text(encoding="utf-8") for path in rows if path.is_file()),
                                       encoding="utf-8")


def run_partitions(run: Runner, cwd: Path, command: list[str], groups: list[list[str]], env: dict[str, str],
                   workdir: PurePosixPath, duration_env: str, slots: int | None = None) -> int:
    """Run every group, ``slots`` at once (``None``: all of them).

    0 only when every partition finished, passed and executed bodies.
    """
    envs = [_partition_env(env, index, duration_env) for index in range(1, len(groups) + 1)]
    with ThreadPoolExecutor(max_workers=len(groups) if slots is None else slots) as pool:
        futures = [pool.submit(_one, run, cwd, _partition_command(command, index), group, own, workdir)
                   for index, (group, own) in enumerate(zip(groups, envs), start=1)]
        outcomes = [future.result() for future in futures]
    _merge_rows(env, envs, duration_env)
    for index, (group, outcome) in enumerate(zip(groups, outcomes), start=1):
        print(f"ci_lane_execute: {_verdict(index, len(groups), group, outcome)}", flush=True)
    failed = [(index, outcome) for index, outcome in enumerate(outcomes, start=1) if outcome[0] != 0]
    if not failed:
        return 0
    names = ", ".join(f"{index}/{len(groups)}" for index, _ in failed)
    print(f"::error title=pytest partitions failed::partition(s) {names} did not finish with a passing, "
          f"executed run", flush=True)
    first = failed[0][1][0]
    return first if first > 0 else 1
