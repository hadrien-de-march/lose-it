#!/usr/bin/env python3
"""Collect and execute exact lane shards under one canonical host admission."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path, PurePosixPath

import ci_partition_memory_plan as memory_plan
from ci_lane_pytest_args import (
    compose_pytest_markers,
    declared_duration_source,
    partition_memory,
    validate_partitions,
    validate_pytest_args,
)
from ci_unit_shard_files import assign_shards


def actions_run(env: Mapping[str, str]) -> str:
    """``owner__name__run`` of this job's Actions run, or empty: how the orphan reaper knows whose a process is."""
    repository, run = env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    return f"{repository.replace('/', '__')}__{run}" if repository.count("/") == 1 and run.isdigit() else ""


def scratch_prefix(run: str) -> str:
    """The shard's scratch directory name; every partition carries it on its command line."""
    return f"hstack-lane-collection-{run}-" if run else "hstack-lane-collection-"


def _paths(raw: object, repo: Path) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("selected test files/roots must be a nonempty JSON list")
    result = []
    for value in raw:
        if not isinstance(value, str) or not value or "\0" in value:
            raise ValueError(f"invalid selected test path {value!r}")
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or value.startswith("-") or "::" in value:
            raise ValueError(f"selected test path must stay in the checkout: {value!r}")
        target = (repo / value).resolve()
        if not target.is_relative_to(repo) or not target.exists():
            raise ValueError(f"selected test path is absent or escapes checkout: {value!r}")
        result.append(value)
    return sorted(set(result))


def _identity(repo: Path, sha: str) -> None:
    observed = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, capture_output=True, check=True
    ).stdout.strip()
    if observed != sha or len(sha) != 40 or any(char not in "0123456789abcdef" for char in sha):
        raise ValueError(f"checkout SHA {observed!r} differs from exact requested SHA {sha!r}")


def _nodes(path: Path) -> list[str]:
    raw = json.loads(path.read_text())
    if not isinstance(raw, list) or not raw or any(not isinstance(node, str) or not node for node in raw):
        raise ValueError("collection receipt is absent/empty or contains invalid node IDs")
    if len(raw) != len(set(raw)):
        raise ValueError("collection returned duplicate node IDs")
    return raw


def _weights(nodes: list[str], repo: Path, args: argparse.Namespace) -> tuple[dict[str, float] | None,
                                                                           dict[str, float]]:
    """The declared per-file seconds (committed map, run snapshot, or ``None`` = size) and the byte sizes.

    Resolved ONCE per shard, so the shard assignment and its partition split weigh files alike.
    """
    paths = _paths(sorted({node.split("::", 1)[0] for node in nodes}), repo)
    sizes = {path: float((repo / path).stat().st_size) for path in paths}
    if args.duration_source is None and not args.duration_lane:
        # Undeclared: byte size, and the duration runtime is not even staged for this job.
        return None, sizes
    from ci_lane_durations import declared_durations

    return declared_durations(repo, args.duration_source, args.duration_lane, paths), sizes


def _shard(nodes: list[str], shard: int, total: int, durations: dict[str, float] | None,
           sizes: dict[str, float]) -> list[str]:
    """This shard's nodes: whole files, LPT-balanced on the declared weights or byte size.

    Every shard reads the same weights (one committed map at the SHA, or the run's one
    published snapshot, see ``ci_lane_durations``), so the shards still tile the selection.
    """
    assigned = set(assign_shards(sorted(sizes), total, durations, sizes, workers=1)[shard - 1])
    return [node for node in nodes if node.split("::", 1)[0] in assigned]


def _planned_shard(nodes: list[str], repo: Path, args: argparse.Namespace) -> list[str]:
    """A `shard_plan` job's nodes: the planner's exact partition, so its checked budget holds."""
    from ci_lane_shard_plan import partition

    buckets, digest = partition(list(args.selection), repo, args.unmeasured_seconds, args.duration_lane, args.total,
                                committed=args.duration_source)
    if digest != args.plan_weights:
        raise ValueError(f"shard weights {digest} differ from the planned {args.plan_weights!r}: planning and "
                         "execution resolved different durations (store root, env or host); refusing an unchecked "
                         "partition")
    unplanned = sorted({node.split("::", 1)[0] for node in nodes} - {path for bucket in buckets for path in bucket})
    if unplanned:
        raise ValueError(f"collected test files the shard plan never weighed (not test_*.py/*_test.py): {unplanned[:3]}")
    assigned = set(buckets[args.shard - 1])
    return [node for node in nodes if node.split("::", 1)[0] in assigned]


def _run(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    _identity(repo, args.sha)
    specification = json.loads(args.spec)
    if not isinstance(specification, dict):
        raise ValueError("pytest specification must be an object")
    paths = _paths(json.loads(args.tests) if args.tests != "FULL_SHARDS" else specification["roots"], repo)
    binary, extra = specification["binary"], specification["args"]
    if not isinstance(binary, str) or not isinstance(extra, list) or any(not isinstance(arg, str) for arg in extra):
        raise ValueError("pytest specification binary/args must be strings")
    validate_pytest_args(extra, specification["cpu"], binary)
    command = [binary, *compose_pytest_markers(extra, args.marker, binary), "-o", "addopts="]
    args.workdir = _working_directory(repo, specification.get("working_directory", "."))
    args.selection = paths
    args.allow_empty_selection = specification.get("allow_empty_selection", False)
    if not isinstance(args.allow_empty_selection, bool):
        raise ValueError(f"pytest allow_empty_selection must be a boolean; got {args.allow_empty_selection!r}")
    args.duration_source = declared_duration_source(specification)
    args.partitions = validate_partitions(specification.get("partitions", 1), specification["cpu"], extra)
    args.partition_memory = partition_memory(specification.get("partition_memory", True))
    args.memory_mib = int(specification["memory_mib"])
    return _collect_execute(args, repo, command, paths)


def _working_directory(repo: Path, raw: object) -> PurePosixPath:
    """The declared pytest cwd: a relative directory inside the checkout (``.`` when undeclared)."""
    if not isinstance(raw, str) or not raw or "\0" in raw:
        raise ValueError(f"pytest working_directory must be nonempty text; got {raw!r}")
    relative = PurePosixPath(raw)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"pytest working_directory must stay in the checkout: {raw!r}")
    target = (repo / relative).resolve()
    if not target.is_relative_to(repo) or not target.is_dir():
        raise ValueError(f"pytest working_directory is absent, not a directory or escapes checkout: {raw!r}")
    return relative


def _cwd_paths(paths: list[str], workdir: PurePosixPath) -> list[str]:
    """Checkout-relative selections rewritten for pytest running inside ``workdir``."""
    if workdir == PurePosixPath("."):
        return paths
    outside = [path for path in paths if not PurePosixPath(path).is_relative_to(workdir)]
    if outside:
        raise ValueError(f"selected test paths lie outside pytest working_directory {workdir.as_posix()!r}: "
                         f"{outside[:3]}")
    return [PurePosixPath(path).relative_to(workdir).as_posix() for path in paths]


def _collect_execute(args: argparse.Namespace, repo: Path, command: list[str], paths: list[str]) -> int:
    with tempfile.TemporaryDirectory(prefix=scratch_prefix(args.actions_run)) as scratch:
        receipt = Path(scratch) / "nodes.json"
        env = {**os.environ, "PYTEST_ADDOPTS": ""}
        env.pop("HSTACK_EXECUTION_SELECTED_NODES_FILE", None)
        env.pop("HSTACK_EXECUTION_DURATION_FILE", None)
        env["HSTACK_EXECUTION_COLLECTION_FILE"] = str(receipt)
        env["HSTACK_EXECUTION_ARGUMENT_FILE"] = str(Path(scratch) / "selection.args")
        env["HSTACK_EXECUTION_CALL_FILE"] = str(Path(scratch) / "calls.jsonl")
        env["HSTACK_EXECUTION_REPO_ROOT"] = str(repo)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
        collected = subprocess.run(
            [*command, "-p", "ci_lane_collection", "--collect-only", "-q", "--",
             _arguments_file(env, _cwd_paths(paths, args.workdir))],
            cwd=repo / args.workdir, env=env, check=False
        )
        if collected.returncode:
            accepted = _declared_empty_selection(args, collected.returncode, receipt, len(paths))
            return 0 if accepted else collected.returncode
        return _execute_shard(args, repo, command, _nodes(receipt), env)


#: pytest's NO_TESTS_COLLECTED: collection finished without error and kept zero items.
#: A collection error exits 2 (or 4 for a bad path) even when nothing was collected.
NO_TESTS_COLLECTED = 5


def _declared_empty_selection(args: argparse.Namespace, returncode: int, receipt: Path, files: int) -> bool:
    """An explicit selection that cleanly collected zero tests passes only when the job declares it."""
    if returncode != NO_TESTS_COLLECTED or not args.allow_empty_selection or args.tests == "FULL_SHARDS":
        return False
    if not receipt.is_file() or json.loads(receipt.read_text()) != []:
        return False
    detail = (f"shard {args.shard}/{args.total}: the explicit selection of {files} file(s) collected zero tests "
              f"under marker {args.marker!r}; pytest.allow_empty_selection=true declares this a pass")
    print(f"::notice title=declared empty selection::{detail}", flush=True)
    print(f"ci_lane_execute: EMPTY SELECTION ACCEPTED: {detail}", flush=True)
    return True


def _execute_shard(args: argparse.Namespace, repo: Path, command: list[str], nodes: list[str],
                   env: dict[str, str]) -> int:
    durations, sizes = _weights(nodes, repo, args)
    mine = (_planned_shard(nodes, repo, args) if args.unmeasured_seconds
            else _shard(nodes, args.shard, args.total, durations, sizes))
    _identity(repo, args.sha)
    if not mine:
        print(f"ci_lane_execute: shard {args.shard}/{args.total} owns zero of {len(nodes)} collected nodes")
        return 0
    print(f"ci_lane_execute: shard {args.shard}/{args.total} runs {len(mine)}/{len(nodes)} nodes", flush=True)
    if not args.duration_lane:
        return _run_shard_nodes(args, repo, command, mine, env, durations, sizes)
    from ci_lane_durations import DURATION_FILE_ENV, record_shard

    rows = Path(env["HSTACK_EXECUTION_ARGUMENT_FILE"]).with_name("durations.jsonl")
    env[DURATION_FILE_ENV] = str(rows)
    try:
        return _run_shard_nodes(args, repo, command, mine, env, durations, sizes)
    finally:
        record_shard(args.duration_lane, args.shard, rows)


def _run_shard_nodes(args: argparse.Namespace, repo: Path, command: list[str], mine: list[str],
                     env: dict[str, str], durations: dict[str, float] | None, sizes: dict[str, float]) -> int:
    """One pytest process, or the declared ``pytest.partitions`` ones (hstack#2745) within the shard's memory."""
    from ci_lane_partitions import run_partitions, split, split_within_memory

    plan = None
    if args.partitions == 1:
        groups = [mine]
    elif args.partition_memory is None:
        groups = split(mine, args.partitions, durations, sizes)
    else:
        groups, plan = split_within_memory(mine, args.partitions, durations, sizes, args.memory_mib,
                                           args.partition_memory)
    kills = memory_plan.oom_kills() if plan else None
    if len(groups) == 1:
        result = _execute_nodes(repo / args.workdir, command, mine, env, args.workdir)
    else:
        print(f"ci_lane_execute: shard {args.shard}/{args.total} runs {len(groups)} pytest partitions", flush=True)
        result = run_partitions(_execute_nodes, repo / args.workdir, command, groups, env, args.workdir,
                                "HSTACK_EXECUTION_DURATION_FILE", plan.slots if plan else None)
    if plan:
        print("\n".join(memory_plan.report(plan, args.partition_memory, memory_plan.peak_child_mib(), kills,
                                           memory_plan.oom_kills())), flush=True)
    return result


def _arguments_file(env: dict[str, str], selection: list[str]) -> str:
    if any(value.splitlines() != [value] or "\0" in value for value in selection):
        raise ValueError("file-backed pytest selection requires one complete path/node ID per line")
    path = Path(env["HSTACK_EXECUTION_ARGUMENT_FILE"])
    # Prefix @ filenames so pytest cannot mistake a literal selector for another argument file.
    path.write_text("".join(("./" if value.startswith("@") else "") + value + "\n" for value in selection),
                    encoding="utf-8")
    return "@" + str(path)


def _execute_nodes(cwd: Path, command: list[str], mine: list[str], env: dict[str, str],
                   workdir: PurePosixPath) -> int:
    selected = Path(env["HSTACK_EXECUTION_ARGUMENT_FILE"]).with_suffix(".json")
    selected.write_text(json.dumps(mine), encoding="utf-8")
    env["HSTACK_EXECUTION_SELECTED_NODES_FILE"] = str(selected)
    files = sorted({node.split("::", 1)[0] for node in mine})
    result = subprocess.run(
        [*command, "-p", "ci_lane_collection", "--", _arguments_file(env, _cwd_paths(files, workdir))],
        cwd=cwd, env=env, check=False,
    )
    if result.returncode:
        return result.returncode
    path = Path(env["HSTACK_EXECUTION_CALL_FILE"])
    if not path.is_file() or not path.read_text().strip():
        raise ValueError("pytest returned success without a test-body execution receipt (all skipped or not executed)")
    calls = [json.loads(line) for line in path.read_text().splitlines()]
    if any(not isinstance(row, dict) or not row.get("nodeid") for row in calls):
        raise ValueError("invalid test-body execution receipt")
    return 0


def _admit(args: argparse.Namespace, argv: list[str]) -> int:
    specification = json.loads(args.spec)
    gate = Path(__file__).with_name("ci-host-semaphore.py")
    run = actions_run(os.environ)
    return subprocess.run(
        [
            sys.executable,
            str(gate),
            "run",
            "--cpu",
            str(specification["cpu"]),
            "--memory-mib",
            str(specification["memory_mib"]),
            "--label",
            "declared-lane-execution",
            "--",
            sys.executable,
            str(Path(__file__).resolve()),
            "--admitted",
            *(["--actions-run", run] if run else []),
            *argv,
        ],
        check=False,
    ).returncode


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--sha", required=True)
    parser.add_argument("--spec", required=True)
    parser.add_argument("--tests", default="FULL_SHARDS")
    parser.add_argument("--marker", default="")
    parser.add_argument("--shard", type=int, default=1)
    parser.add_argument("--total", type=int, default=1)
    parser.add_argument("--duration-lane", default="", help="balance on this lane's run-scoped duration snapshot")
    parser.add_argument("--unmeasured-seconds", type=int, default=0,
                        help="a shard_plan job: run the planner's partition, weighing unmeasured files at this")
    parser.add_argument("--plan-weights", default="", help="the planner's weights digest a planned shard must match")
    parser.add_argument("--admitted", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--actions-run", default="", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    actual = sys.argv[1:] if argv is None else argv
    args = _parser().parse_args(actual)
    try:
        if not 1 <= args.shard <= args.total:
            raise ValueError("shard must lie in 1..total")
        if args.unmeasured_seconds < 0:
            raise ValueError("--unmeasured-seconds must be >= 0 (0 = no shard plan)")
        if args.admitted and not (
            os.environ.get("HSTACK_COMPUTE_ADMISSION_ID") or os.environ.get("HSTACK_CI_HOST_SEMAPHORE_HELD")
        ):
            raise ValueError("internal execution requires inherited canonical host admission")
        return _run(args) if args.admitted else _admit(args, actual)
    except (KeyError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"ci_lane_execute: REFUSED ({args.repo}, SHA={args.sha}): {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
