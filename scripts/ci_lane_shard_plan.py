#!/usr/bin/env python3
"""Derive a declared execution job's shard count at run time and emit it as a matrix.

Rendered only for a job declaring `shard_plan` (hstack#2744). The planning job
expands the control job's test receipt (`FULL_SHARDS` = the spec's roots, else a
JSON list of files/directories) into test files, weighs each file by its recorded
seconds (the job's run snapshot when `pytest.durations` is declared, see
`ci_lane_durations.py`) or the declared `unmeasured_seconds`, and picks the
SMALLEST count in `min..max` whose LPT-packed shards each fit `target_seconds`.
A shard may exceed the target only when it holds one file: no count splits a
file. The executor of a planned job rebuilds the SAME partition through
`partition()` on the same checkout, file set and weights, so the budget this
planner checked is the one the shards run (review round 1 on #2757). The
planner also emits a digest of the weights it used; a shard whose weights differ
(another duration store, env or host) refuses loudly instead of running a
partition nobody checked (review round 3 on #2757). No fitting count within `max`, an empty selection, or a non-integer or
out-of-bounds result is a loud refusal, never a silent clamp.

Guard test: tests/test_ci_lane_shard_plan.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path, PurePosixPath

from ci_lane_pytest_args import declared_duration_source
from ci_unit_shard_files import assign_shards

PLAN_KEYS = ("min", "max", "target_seconds", "unmeasured_seconds")


def _relative(value: object, repo: Path) -> Path:
    if not isinstance(value, str) or not value or "\0" in value or "::" in value:
        raise ValueError(f"invalid selected test path {value!r}")
    path = PurePosixPath(value)
    target = (repo / value).resolve()
    if path.is_absolute() or ".." in path.parts or not target.is_relative_to(repo) or not target.exists():
        raise ValueError(f"selected test path is absent or escapes the checkout: {value!r}")
    return target


def _is_test_file(path: Path) -> bool:
    return path.suffix == ".py" and (path.name.startswith("test_") or path.stem.endswith("_test"))


def selected_test_files(selection: list[object], repo: Path) -> list[str]:
    """Repository-relative test files under every selected file or directory."""
    found: set[Path] = set()
    for value in selection:
        target = _relative(value, repo)
        found.update(sorted(item for item in target.rglob("*.py") if _is_test_file(item)) if target.is_dir()
                     else [target])
    if not found:
        raise ValueError(f"selection {selection!r} contains no test files to plan shards for")
    return sorted(path.relative_to(repo).as_posix() for path in found)


def _selection(tests: str, spec: object) -> list[object]:
    if tests == "FULL_SHARDS":
        if not isinstance(spec, dict) or not isinstance(spec.get("roots"), list):
            raise ValueError("pytest specification must carry a roots list")
        return list(spec["roots"])
    raw = json.loads(tests)
    if not isinstance(raw, list):
        raise ValueError(f"test receipt must be FULL_SHARDS or a JSON list; got {tests!r}")
    return raw


def read_plan(raw: str) -> dict[str, int]:
    """The rendered bounds; every value is a positive integer and min <= max."""
    plan = json.loads(raw)
    if not isinstance(plan, dict) or set(plan) != set(PLAN_KEYS):
        raise ValueError(f"shard plan must carry exactly {', '.join(PLAN_KEYS)}; got {raw!r}")
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 1 for value in plan.values()):
        raise ValueError(f"shard plan values must be positive integers; got {raw!r}")
    if plan["min"] > plan["max"]:
        raise ValueError(f"shard plan min {plan['min']} exceeds max {plan['max']}")
    return plan


def derive(weights: dict[str, float], plan: dict[str, int]) -> tuple[int, list[float]]:
    """Smallest count in min..max whose shards fit the target; its per-shard estimates."""
    files = sorted(weights)
    for count in range(plan["min"], plan["max"] + 1):
        buckets = _assign(files, count, weights)
        loads = [sum(weights[path] for path in bucket) for bucket in buckets]
        if all(load <= plan["target_seconds"] or len(bucket) == 1 for load, bucket in zip(loads, buckets)):
            return count, loads
    heaviest = max(sum(weights[path] for path in bucket) for bucket in _assign(files, plan["max"], weights))
    raise ValueError(
        f"no shard count in {plan['min']}..{plan['max']} fits {plan['target_seconds']}s per shard for "
        f"{len(files)} files ({sum(weights.values()):.0f}s estimated; at max={plan['max']} the heaviest shard is "
        f"{heaviest:.0f}s); raise shard_plan.max or target_seconds"
    )


def bounded(count: object, plan: dict[str, int]) -> int:
    """The emitted width, refused unless it is an integer inside the declared bounds."""
    if isinstance(count, bool) or not isinstance(count, int):
        raise ValueError(f"derived shard count must be an integer; got {count!r}")
    if not plan["min"] <= count <= plan["max"]:
        raise ValueError(f"derived shard count {count} is outside the declared {plan['min']}..{plan['max']}")
    return count


def _assign(files: list[str], count: int, weights: dict[str, float]) -> list[list[str]]:
    # The one assignment call planner and executor share: complete weights, no size fallback.
    return assign_shards(files, count, weights, {}, workers=1)


def planned_weights(files: list[str], unmeasured_seconds: int, duration_lane: str, *, repo: Path,
                    committed: object = None) -> dict[str, float]:
    """Seconds per file: the job's committed map or run snapshot where measured, else the declared estimate."""
    durations: dict[str, float] = {}
    if duration_lane or committed is not None:
        from ci_lane_durations import declared_durations

        durations = declared_durations(repo, committed, duration_lane, files) or {}
    return {path: float(durations.get(path, unmeasured_seconds)) for path in files}


def weights_digest(weights: dict[str, float]) -> str:
    """Identity of the weights a partition was built on; planner and shards must agree on it."""
    return hashlib.sha256(json.dumps(weights, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def partition(selection: list[object], repo: Path, unmeasured_seconds: int, duration_lane: str,
              total: int, *, committed: object = None) -> tuple[list[list[str]], str]:
    """The planned shards of ``selection`` at ``total`` and their weights digest: what a planned shard runs."""
    files = selected_test_files(selection, repo)
    weights = planned_weights(files, unmeasured_seconds, duration_lane, repo=repo, committed=committed)
    return _assign(files, total, weights), weights_digest(weights)


def run(args: argparse.Namespace) -> dict[str, str]:
    """The `matrix` and `total` step outputs for this run's selection."""
    plan = read_plan(args.plan)
    spec = json.loads(args.spec)
    repo = args.repo.resolve()
    files = selected_test_files(_selection(args.tests, spec), repo)
    weights = planned_weights(files, plan["unmeasured_seconds"], args.duration_lane, repo=repo,
                              committed=declared_duration_source(spec) if isinstance(spec, dict) else None)
    count, loads = derive(weights, plan)
    total = bounded(count, plan)
    print(f"ci_lane_shard_plan: {len(files)} test files -> {total} shards (bounds {plan['min']}..{plan['max']}, "
          f"target {plan['target_seconds']}s, estimated {', '.join(f'{load:.0f}s' for load in loads)})")
    matrix = json.dumps(list(range(1, total + 1)), separators=(",", ":"))
    return {"total": str(total), "matrix": matrix, "weights": weights_digest(weights)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--spec", required=True)
    parser.add_argument("--tests", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--duration-lane", default="", help="weigh files on this job's run duration snapshot")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        outputs = run(args)
        with args.output.open("a", encoding="utf-8") as handle:
            handle.write("".join(f"{key}={value}\n" for key, value in outputs.items()))
        return 0
    except (KeyError, ValueError, OSError) as exc:
        print(f"ci_lane_shard_plan: REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
