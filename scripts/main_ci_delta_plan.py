#!/usr/bin/env python3
"""Cumulative Main CI delta plan using a shared successful main-ci/full status.

One bounded GraphQL history read replaces the donor's host-local full stamp.
Only that exact context credits full coverage. No proof within 100 commits,
API refusal, invalid ancestry or diff failure widens to FULL with diagnostics.
The existing docs gate owns range provability; coverage selection owns tests.
JSON outputs preserve paths without shell splitting or output-line injection.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import main_ci_mode_select as selector  # noqa: E402
import main_ci_policy  # noqa: E402

QUERY = '''query($owner:String!,$name:String!,$sha:String!){
  repository(owner:$owner,name:$name){object(expression:$sha){... on Commit{
    oid history(first:100){nodes{oid status{context(name:"main-ci/full"){state}}}}
  }}}
}'''
HEX = re.compile(r"[0-9a-f]{40}")


class ProofRefused(RuntimeError):
    """No trustworthy cumulative range: run full instead."""


def _run(args: list[str], root: Path) -> bytes:
    try:
        result = subprocess.run(args, cwd=root, capture_output=True, timeout=45, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProofRefused(f"{args[0]} in {root}: {exc}") from exc
    if result.returncode:
        raise ProofRefused(f"{args[0]} in {root} exited {result.returncode}: {result.stderr.decode(errors='replace')}")
    if result.stderr:
        print(result.stderr.decode(errors="replace").rstrip(), file=sys.stderr)
    return result.stdout


def full_baseline(payload: object, head: str) -> str:
    """Return the first successful full context from exact-head history, refusing malformed proof."""
    try:
        if not isinstance(payload, dict) or payload.get("errors"):
            raise ValueError("GraphQL errors or non-object payload")
        obj = payload["data"]["repository"]["object"]
        if obj["oid"] != head:
            raise ValueError("history belongs to a different head")
        nodes = obj["history"]["nodes"]
        if not isinstance(nodes, list) or not 1 <= len(nodes) <= 100:
            raise ValueError("missing or invalid bounded history")
        for node in nodes:
            sha = node["oid"]
            if not isinstance(sha, str) or not HEX.fullmatch(sha):
                raise ValueError("invalid history SHA")
            status = node["status"]
            context = status["context"] if status is not None else None
            if context is not None:
                if context["state"] not in {"SUCCESS", "FAILURE", "ERROR", "PENDING", "EXPECTED"}:
                    raise ValueError("invalid full-context state")
                if context["state"] == "SUCCESS":
                    return sha
    except (KeyError, TypeError, ValueError) as exc:
        raise ProofRefused(f"main-ci/full history for {head}: {exc}") from exc
    raise ProofRefused(f"no successful main-ci/full context within 100 commits of {head}")


def _shared_baseline(repo: str, head: str, root: Path) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ProofRefused(f"invalid GitHub repository {repo!r}; expected owner/name")
    owner, name = repo.split("/")
    raw = _run(["gh", "api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}",
                "-f", f"name={name}", "-f", f"sha={head}"], root)
    try:
        base = full_baseline(json.loads(raw), head)
    except (ValueError, UnicodeError) as exc:
        raise ProofRefused(f"main-ci/full history for {repo}@{head} is not valid JSON: {exc}") from exc
    _run(["git", "merge-base", "--is-ancestor", base, head], root)
    return base


def _range(root: Path, base: str, head: str) -> tuple[str, list[str]]:
    with tempfile.TemporaryDirectory(prefix="main-ci-full-stamp-") as folder:
        stamp = Path(folder) / "sha"
        stamp.write_text(base + "\n", encoding="utf-8")
        gate = Path(__file__).resolve().with_name("main-ci-docs-only-gate.sh")
        raw = _run(["bash", str(gate), str(stamp), head], root).decode()
    reasons = [line.removeprefix("reason=") for line in raw.splitlines() if line.startswith("reason=")]
    if len(reasons) != 1:
        raise ProofRefused(f"docs gate for {base}..{head} returned no unique reason")
    diff = _run(["git", "diff-tree", "-r", "-z", "--name-only", "--no-renames", "--no-relative",
                 "--ignore-submodules=none", "--no-color", "--no-ext-diff", base, head], root)
    return reasons[0], [item.decode(errors="surrogateescape") for item in diff.split(b"\0") if item]


def plan(root: Path, repo: str, head: str, event: str, dispatch_full: bool) -> tuple[selector.Decision, str]:
    """Select full/skip/delta from the same policy, exact tree and cumulative full proof."""
    policy = main_ci_policy.load_policy(root / ".hstack.yaml")
    actual = _run(["git", "rev-parse", "HEAD"], root).decode().strip()
    if not HEX.fullmatch(head) or actual != head:
        raise ProofRefused(f"checkout HEAD {actual} does not equal requested full SHA {head}")
    forced = selector.decide_mode(event, dispatch_full, "not-evaluated", [], root,
                                  mode_select=policy.mode_select)
    if event != "workflow_dispatch" or dispatch_full or not policy.mode_select:
        return forced, ""
    try:
        base = _shared_baseline(repo, head, root)
        reason, changed = _range(root, base, head)
    except ProofRefused as exc:
        return ("full", [], [], [f"mode=full: {exc}; widening to the complete gate"]), ""
    return selector.decide_mode(event, False, reason, changed, root, mode_select=True), base


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--repo", required=True)
    parser.add_argument("--sha", required=True)
    parser.add_argument("--event-name", required=True)
    parser.add_argument("--dispatch-full", choices=("true", "false"), required=True)
    args = parser.parse_args()
    try:
        (mode, unit, db, log), base = plan(args.repo_root.resolve(), args.repo, args.sha,
                                          args.event_name, args.dispatch_full == "true")
    except (ProofRefused, main_ci_policy.PolicyError) as exc:
        print(f"main_ci_delta_plan: refused: {exc}", file=sys.stderr)
        return 2
    for line in log:
        print(line, file=sys.stderr)
    print(f"mode={mode}\nbase_sha={base}")
    print(f"unit_tests_json={json.dumps(unit, ensure_ascii=True)}")
    print(f"db_tests_json={json.dumps(db, ensure_ascii=True)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
