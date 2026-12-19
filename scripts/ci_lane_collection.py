"""Pytest plugin writing repository-relative node IDs for lane execution."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest


_ROOTPATH: list[Path] = []


def pytest_configure() -> None:
    if tuple(int(part) for part in pytest.__version__.split(".")[:2]) < (8, 2):
        raise pytest.UsageError("ci_lane_execute: pytest >=8.2 is required for exact file-backed argument transport")


def pytest_sessionstart(session: object) -> None:
    _ROOTPATH[:] = [Path(getattr(getattr(session, "config"), "rootpath")).resolve()]


def pytest_collection_finish(session: object) -> None:
    # Node IDs are relative to pytest's rootdir, which may be a nested backend.
    repo = Path(os.environ["HSTACK_EXECUTION_REPO_ROOT"]).resolve()
    nodes = [_node_id(item, repo) for item in getattr(session, "items")]
    selection = os.environ.get("HSTACK_EXECUTION_SELECTED_NODES_FILE")
    if selection:
        _verify_final_nodes(nodes, set(json.loads(Path(selection).read_text())))
    target = Path(os.environ["HSTACK_EXECUTION_COLLECTION_FILE"])
    target.write_text(json.dumps(nodes), encoding="utf-8")


def pytest_runtest_logreport(report: object) -> None:
    _record_duration(report)
    if getattr(report, "when") != "call":
        return
    target = Path(os.environ["HSTACK_EXECUTION_CALL_FILE"])
    with target.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"nodeid": getattr(report, "nodeid"), "outcome": getattr(report, "outcome")}) + "\n")


def _record_duration(report: object) -> None:
    """One phase's seconds keyed by its repository-relative file (only when the executor asks)."""
    target = os.environ.get("HSTACK_EXECUTION_DURATION_FILE")
    if not target:
        return
    nodeid = getattr(report, "nodeid")
    repo = Path(os.environ["HSTACK_EXECUTION_REPO_ROOT"]).resolve()
    # Report node IDs are rootdir-relative and the rootdir may be a nested backend.
    candidate = (_ROOTPATH[0] / nodeid.partition("::")[0]).resolve() if _ROOTPATH else None
    path = candidate.relative_to(repo).as_posix() if candidate and candidate.is_relative_to(repo) else None
    when = getattr(report, "when")
    row = {"nodeid": nodeid, "when": when, "duration": getattr(report, "duration"), "path": path}
    try:
        with Path(target).open("a", encoding="utf-8") as output:
            output.write(json.dumps(row) + "\n")
    except OSError as exc:
        # A lost timing degrades the next run's balance; it must never abort this run's tests.
        detail = f"cannot record {nodeid} {when} duration into {target}: {exc}"
        print(f"::warning title=shard duration not recorded::{detail}", file=sys.stderr)
        print(f"ci_lane_execute: WARNING: {detail}", file=sys.stderr)


def _node_id(item: object, repo: Path) -> str:
    path = Path(getattr(item, "path")).resolve().relative_to(repo).as_posix()
    suffix = getattr(item, "nodeid").partition("::")[2]
    return path + ("::" + suffix if suffix else "")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: object, items: list[object]) -> None:
    selection = os.environ.get("HSTACK_EXECUTION_SELECTED_NODES_FILE")
    if not selection:
        return
    raw = json.loads(Path(selection).read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw or any(not isinstance(node, str) for node in raw):
        raise pytest.UsageError("ci_lane_execute: invalid exact-node selection receipt")
    expected = set(raw)
    repo = Path(os.environ["HSTACK_EXECUTION_REPO_ROOT"]).resolve()
    indexed = [(_node_id(item, repo), item) for item in items]
    observed = {node for node, _ in indexed}
    missing = expected - observed
    if missing:
        raise pytest.UsageError(
            f"ci_lane_execute: {len(missing)} exact selected nodes are absent: {sorted(missing)[:3]}"
        )
    removed = [item for node, item in indexed if node not in expected]
    items[:] = [item for node, item in indexed if node in expected]
    getattr(config, "hook").pytest_deselected(items=removed)


def _verify_final_nodes(nodes: list[str], expected: set[str]) -> None:
    observed = set(nodes)
    missing = sorted(expected - observed)
    extra = sorted(observed - expected)
    if missing or extra or len(nodes) != len(observed):
        raise pytest.UsageError(
            "ci_lane_execute: exact selection changed after collection hooks; "
            f"{len(missing)} exact selected nodes are absent: {missing[:3]}; "
            f"{len(extra)} unexpected nodes: {extra[:3]}; duplicate nodes={len(nodes) - len(observed)}"
        )
