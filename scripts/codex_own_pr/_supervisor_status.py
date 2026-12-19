"""Ordered supervisor status output, preserving parent callbacks and runtime bindings."""

from __future__ import annotations

from collections.abc import Iterable
from typing import cast

from codex_own_pr import _supervisor as runtime


def cmd_supervisor_status(args: runtime.argparse.Namespace) -> None:
    """Aggregate per-child status without changing output order or failure boundaries."""
    repo_root, supervisor_path, data = _read_status()
    unowned = _unowned_banner(data)
    children = _supervisor_header(supervisor_path, data, unowned)
    _cached_decisions(repo_root, children)
    _ownership_table(children)
    for child in children:
        _child_status(repo_root, child)


def _read_status() -> tuple[str, str, dict[str, object]]:
    cli = runtime.sys.modules["codex_own_pr.cli"]
    repo_root = cli._detect_repo_root()
    supervisor_path = runtime.compute_supervisor_state_path(repo_root)
    data = runtime.read_supervisor_state(supervisor_path)
    if data is None:
        print(
            f"No supervisor state at {supervisor_path}. Use 'daemon status' for a single-agent daemon.",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(1)
    return repo_root, supervisor_path, data


def _unowned_banner(data: dict[str, object]) -> list[dict[str, object]]:
    unowned = list(cast(Iterable[dict[str, object]], data.get("unowned_prs") or []))
    unowned_assigned_to = data.get("unowned_assigned_to") or None
    unowned_refs_assigned = list(cast(Iterable[object], data.get("unowned_refs_assigned") or []))
    if unowned:
        print("=== UNOWNED PRS ===")
        if unowned_assigned_to and unowned_refs_assigned:
            print(f"covered_by: {unowned_assigned_to} (coordinator) refs={unowned_refs_assigned}")
        else:
            print("covered_by: <none> — these PRs are NOT being driven")
        for entry in unowned:
            print(f"  - PR #{entry.get('number')}  head={entry.get('head_ref')!r}")
        print()
    return unowned


def _supervisor_header(
    supervisor_path: str, data: dict[str, object], unowned: list[dict[str, object]]
) -> list[dict[str, object]]:
    print("=== supervisor (hstack#421) ===")
    print(f"supervisor_state: {supervisor_path}")
    print(f"supervisor_pid: {data.get('supervisor_start_pid', data.get('pid'))}")
    print(f"coordinator_agent: {data.get('coordinator_agent', '<unknown>')}")
    print(f"repo_root: {data.get('repo_root')}")
    print(f"all_open: {data.get('all_open')}")
    children = list(cast(Iterable[dict[str, object]], data.get("children", [])))
    labels = [runtime._child_label(str(c.get("agent") or ""), runtime._child_instance_index(c)) for c in children]
    print(f"children: {labels}")
    if unowned:
        print(f"unowned_prs: {unowned}")
    return children


def _cached_decisions(repo_root: str, children: list[dict[str, object]]) -> None:
    cached_decisions = runtime._collect_supervisor_cached_decisions(repo_root, children)
    print()
    print("=== supervisor decisions needed (cached) ===")
    if cached_decisions:
        for agent, pr_number, summary in cached_decisions:
            print(f"  - agent={agent} PR #{pr_number}: {summary}")
        print(
            "These are cached child-daemon blocks and may be stale if "
            "GitHub is unreachable; run per-child status or inspect the PR thread."
        )
    else:
        print("No cached user decisions pending in child state.")


def _ownership_table(children: list[dict[str, object]]) -> None:
    print()
    print("=== per-agent PR ownership ===")
    for child in children:
        agent = child.get("agent") or "<unknown>"
        instance_index = runtime._child_instance_index(child)
        refs = child.get("refs") or []
        pid = child.get("pid")
        alive = "running" if runtime._is_pid_running(runtime._coerce_pid(pid)) else "DEAD"
        label = runtime._child_label(str(agent), instance_index)
        print(f"  - agent={label} child_pid={pid} ({alive}) refs={refs}")


def _child_status(repo_root: str, child: dict[str, object]) -> None:
    agent = str(child.get("agent") or "")
    if not agent:
        return
    instance_index = runtime._child_instance_index(child)
    label = runtime._child_label(agent, instance_index)
    print()
    print(f"=== child agent={label} status ===")
    result = _query_status(repo_root, agent, instance_index, label)
    if result is None:
        return
    rc, stdout, stderr = result
    if stdout:
        print(stdout.rstrip())
    if rc != 0:
        print(f"(child agent={label} status exited rc={rc}; stderr={stderr.strip()!r})", file=runtime.sys.stderr)


def _query_status(repo_root: str, agent: str, instance_index: int | None, label: str) -> tuple[int, str, str] | None:
    try:
        rc, stdout, stderr = runtime.query_child_status(repo_root=repo_root, agent=agent, instance_index=instance_index)
    except runtime.subprocess.TimeoutExpired as exc:
        print(
            f"(child agent={label} status timed out after "
            f"{exc.timeout}s; cached supervisor decisions above remain visible)",
            file=runtime.sys.stderr,
        )
        return None
    except OSError as exc:
        print(
            f"(child agent={label} status unavailable: "
            f"{type(exc).__name__}: {exc}; cached supervisor decisions "
            "above remain visible)",
            file=runtime.sys.stderr,
        )
        return None
    return rc, stdout, stderr
