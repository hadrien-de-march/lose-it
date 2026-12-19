#!/usr/bin/env python3
"""Validate protected caller selection and construct graph execution/aggregation receipts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from ci_lane_execution_verdict import PolicyError, decide, expected, invocation, policy_digest, read_policy


def selection(policy: object, mode: str, lane_outputs: object) -> dict[str, bool]:
    """Full/delta run declared lanes; PR preserves the selector's complete boolean receipt."""
    jobs = read_policy(policy)
    lanes = {lane for job in jobs for lane in job.lanes}
    if mode not in {"pr", "full", "delta", "focus"}:
        raise ValueError(f"unknown execution mode {mode!r}")
    if mode == "focus":
        return {lane: False for lane in sorted(lanes)}
    if mode != "pr":
        return {lane: True for lane in sorted(lanes)}
    if not isinstance(lane_outputs, dict) or not isinstance(lane_outputs.get("lanes_needed"), str):
        raise ValueError("PR execution needs protected selector lanes_needed JSON")
    selected = json.loads(lane_outputs["lanes_needed"])
    if (
        not isinstance(selected, dict)
        or set(selected) != lanes
        or any(type(flag) is not bool for flag in selected.values())
    ):
        raise ValueError("PR selector receipt must cover every lane with literal booleans")
    return selected


def _tests(mode: str, lane: str, impact: bool, source: str, lane_outputs: dict, delta: dict) -> str:
    if mode == "full" or (mode == "pr" and not impact):
        return "FULL_SHARDS"
    if mode == "pr":
        value = lane_outputs.get(f"lane_{lane}_tests")
        if value == "FULL_SHARDS":
            return value
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"selected impact lane {lane!r} lacks a complete test receipt")
        return json.dumps(value.split(), separators=(",", ":"))
    if set(delta) != {"unit", "db"}:
        raise ValueError("delta test receipt must contain unit and db arrays")
    if any(not isinstance(items, list) for items in delta.values()):
        raise ValueError("delta test receipt unit/db must be arrays")
    values = delta["unit"] if source == "unit" else delta["db"] if source == "db" else delta["unit"] + delta["db"]
    if not isinstance(values, list) or any(not isinstance(path, str) or not path for path in values):
        raise ValueError("delta test receipt contains invalid paths")
    return json.dumps(sorted(set(values)), separators=(",", ":"))


def _delta_flags(selected: dict[str, bool], specs: dict, delta: dict) -> dict[str, bool]:
    flags: dict[str, bool] = {}
    for spec in specs.values():
        if spec["lane"]:
            tests = _tests("delta", spec["lane"], spec["impact"], spec["source"], {}, delta)
            flags[spec["lane"]] = flags.get(spec["lane"], False) or tests != "[]"
    return {lane: flags.get(lane, value) for lane, value in selected.items()}


def prepare(
    policy: object, specs: dict, mode: str, sha: str, lane_outputs: dict, delta: dict, pr_after: str = ""
) -> dict[str, str]:
    """Closed graph obligations and JSON test receipts become GitHub step outputs."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError(f"execution requires an exact lowercase SHA, got {sha!r}")
    selected = selection(policy, mode, lane_outputs)
    jobs = read_policy(policy)
    pr_after = invocation(jobs, mode, pr_after)
    if set(specs) != {job.name for job in jobs}:
        raise ValueError("execution specs differ from the projected graph")
    if mode == "delta":
        selected = _delta_flags(selected, specs, delta)
    result = {"sha": sha, "mode": mode, "selection": json.dumps(selected, separators=(",", ":"))}
    for job in jobs:
        wanted = expected(job, mode, selected, pr_after)
        spec = specs[job.name]
        tests = (
            _tests(mode, spec["lane"], spec["impact"], spec["source"], lane_outputs, delta)
            if wanted and spec["lane"]
            else ""
        )
        result[f"wanted_{job.name}"] = "true" if wanted else "false"
        result[f"tests_{job.name}"] = tests
    # An unsupported selected delta scope must fail; the caller must choose full fallback.
    if mode == "delta" and any(
        not any(mode in job.modes and lane in job.lanes for job in jobs) for lane, flag in selected.items() if flag
    ):
        raise ValueError("selected delta lane lacks execution; full fallback required")
    return result


def aggregate(policy: object, mode: str, sha: str, selected: str, needs: object, pr_after: str = "") -> int:
    """Native outcomes are reduced without treating a missing job as a policy skip."""
    if not isinstance(needs, dict):
        raise ValueError("needs receipt must be an object")
    results = {}
    for job in read_policy(policy):
        raw = needs.get(job.name)
        if not isinstance(raw, dict) or not isinstance(raw.get("outputs"), dict):
            results[job.name] = None
            continue
        results[job.name] = dict(
            result=raw.get("result"), head_sha=raw["outputs"].get("hstack_sha"), mode=raw["outputs"].get("hstack_mode")
        )
    receipt = dict(
        mode=mode, sha=sha, selection=json.loads(selected), jobs=results, policy_sha256=policy_digest(policy)
    )
    if pr_after:
        receipt["pr_after"] = pr_after
    decision = decide(policy, receipt)
    print(json.dumps({"verdict": decision.verdict, "rows": [row.__dict__ for row in decision.rows]}, sort_keys=True))
    for row in decision.rows:
        if row.status in {"FAIL", "UNKNOWN"}:
            print(f"ci_lane_execution: {row.job}: {row.status}: {row.why}", file=sys.stderr)
    return {"PASS": 0, "FAIL": 1, "UNKNOWN": 3}[decision.verdict]


def _verify_contract() -> None:
    path = Path(".github/ci-execution-contract.json")
    raw = json.loads(path.read_text())
    encoded = json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
    observed = hashlib.sha256(encoded).hexdigest()
    expected = os.environ["HSTACK_EXECUTION_CONTRACT_SHA256"]
    if observed != expected:
        raise ValueError(
            f"{path}: compiled graph differs from requested checkout contract "
            f"(observed {observed}, expected {expected}); regenerate/sync the contract"
        )


def _pr_after(policy: object) -> str:
    """A graph that declares pr_after is compiled with the input; one that does not never receives it."""
    declared = any(job.pr_after for job in read_policy(policy))
    if declared != ("HSTACK_EXECUTION_PR_AFTER" in os.environ):
        raise ValueError(
            "HSTACK_EXECUTION_PR_AFTER presence disagrees with the compiled graph "
            f"(graph declares pr_after: {declared}); regenerate the execution workflow"
        )
    return os.environ.get("HSTACK_EXECUTION_PR_AFTER", "")


def _operation(args: argparse.Namespace) -> int:
    _verify_contract()
    policy = json.loads(os.environ["HSTACK_EXECUTION_POLICY"])
    mode, sha = os.environ["HSTACK_EXECUTION_MODE"], os.environ["HSTACK_EXECUTION_SHA"]
    pr_after = _pr_after(policy)
    if args.operation == "aggregate":
        return aggregate(
            policy,
            mode,
            sha,
            os.environ["HSTACK_EXECUTION_SELECTION"],
            json.loads(os.environ["HSTACK_EXECUTION_NEEDS"]),
            pr_after,
        )
    result = prepare(
        policy,
        json.loads(os.environ["HSTACK_EXECUTION_SPECS"]),
        mode,
        sha,
        json.loads(os.environ["HSTACK_EXECUTION_LANE_OUTPUTS"]),
        json.loads(os.environ["HSTACK_EXECUTION_DELTA_TESTS"]),
        pr_after,
    )
    if args.output is None:
        raise ValueError("prepare requires --output")
    with args.output.open("a") as output:
        output.write("".join(f"{key}={value}\n" for key, value in result.items()))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "aggregate"))
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        return _operation(args)
    except (KeyError, ValueError, TypeError, OSError, PolicyError) as exc:
        print(f"ci_lane_execution: REFUSED {args.operation}: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
