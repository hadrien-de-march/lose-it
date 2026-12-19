"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
from types import ModuleType
from typing import Any, cast

from codex_own_pr._child_timeouts import DEFAULT_TERMINATE_CHILD_GRACE_SECONDS
from codex_own_pr.state import (
    _AGENT_SCOPE_ENV_VAR,
    _configured_agents_for_repo,
    compute_repo_lock_path,
    read_pr_state,
    register_supervisor_watch_override_refs,
)

logger = logging.getLogger("codex_own_pr.supervisor")


_SUPERVISOR_GH_TIMEOUT_SECONDS = 30


_CHILD_START_WAIT_SECONDS = 60


_CHILD_START_READY_WAIT_MARGIN_SECONDS = 5.0


_CHILD_STOP_WAIT_SECONDS = 30


_SUPERVISOR_START_READY_WAIT_SECONDS = 30.0


_SUPERVISOR_SHUTDOWN_GRACE_S = float(DEFAULT_TERMINATE_CHILD_GRACE_SECONDS) + 2.0


_DAEMON_STARTED_RE = re.compile(r"Daemon started\s+pid=(\d+)")


_DAEMON_STARTED_STATE_DIR_RE = re.compile(
    r"Daemon started\s+pid=\d+\s+state_dir=([^\r\n]+)"
)


_DAEMON_ATTACHED_RE = re.compile(r"Added watched PRs to running daemon PID (\d+)")


_DAEMON_ATTACHED_STATE_DIR_RE = re.compile(
    r"Added watched PRs to running daemon PID \d+\s+state_dir=([^\r\n]+?)\s+refs="
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _configured_supervisor_agents(repo_root: str) -> list[str]:
    """Return configured agent slugs that can host idle all-open children."""
    _agents, roster = _configured_agents_for_repo(repo_root)
    return sorted({agent for agent in roster if agent})


def _coerce_instance_index(value: Any) -> int | None:
    try:
        instance_index = int(value)
    except (TypeError, ValueError):
        return None
    if instance_index <= 0:
        return None
    return instance_index


def _agent_scoped_state_dir(repo_root: str, agent: str, *, instance_index: int | None = None) -> str:
    """Delegate state metadata while retaining original patch bindings."""
    from codex_own_pr._supervisor_metadata import _agent_scoped_state_dir as implementation

    return implementation(repo_root, agent, instance_index=instance_index)


def _child_instance_index(child: dict[str, Any]) -> int | None:
    return _coerce_instance_index(child.get("instance_index"))


def _child_label(agent: str, instance_index: int | None) -> str:
    if not agent:
        agent = "<unknown>"
    if instance_index is None:
        return agent
    return f"{agent}-instance-{instance_index}"


def _child_identity(child: dict[str, Any]) -> tuple[str, int | None]:
    agent = str(child.get("agent") or "")
    return agent, _child_instance_index(child)


def _expected_child_state_dir(
    repo_root: str | None, child: dict[str, Any]
) -> str | None:
    """Return the exact state dir a tracked child should own, when known."""
    state_dir = str(child.get("state_dir") or "").strip()
    if state_dir:
        return state_dir
    if repo_root is None:
        return None
    agent = str(child.get("agent") or "")
    if not agent:
        return None
    return _seam()._agent_scoped_state_dir(
        repo_root,
        agent,
        instance_index=_child_instance_index(child),
    )


def _child_max_concurrent(child: dict[str, Any]) -> int:
    max_concurrent = _coerce_pid(child.get("max_concurrent"))
    if max_concurrent > 0:
        return max_concurrent
    return 1


def _shutdown_grace_seconds_for_children(children_meta: list[dict[str, Any]]) -> float:
    """Return a grace budget that covers the slowest child daemon shutdown."""
    max_slots = 1
    for child in children_meta:
        max_slots = max(max_slots, _child_max_concurrent(child))
    return float(max_slots * DEFAULT_TERMINATE_CHILD_GRACE_SECONDS) + 2.0


def _supervisor_children_list(
    supervisor_state: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return the canonical mutable children list for ``supervisor_state``."""
    raw_children = supervisor_state.get("children")
    if not isinstance(raw_children, list):
        children_meta: list[dict[str, Any]] = []
        supervisor_state["children"] = children_meta
        return children_meta
    return cast(list[dict[str, Any]], raw_children)


def _cached_user_decision_summary(state: Any) -> str:
    if not getattr(state, "blocked_on_user_decision", False):
        return ""
    cached_body = getattr(state, "blocked_comment_summary", "") or ""
    if cached_body:
        first_line = cached_body.splitlines()[0].strip()
        if first_line:
            return first_line[:200]
    published_at = getattr(state, "blocked_comment_published_at", "") or "unknown"
    return (
        "USER DECISION REQUIRED: cached daemon user_decision block "
        f"(published_at={published_at}; run child status or inspect PR thread)"
    )


def _collect_supervisor_cached_decisions(
    repo_root: str, children: list[dict[str, Any]]
) -> list[tuple[str, int, str]]:
    decisions: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for child in children:
        agent = str(child.get("agent") or "")
        if not agent:
            continue
        state_dir = _seam()._agent_scoped_state_dir(
            repo_root,
            agent,
            instance_index=_child_instance_index(child),
        )
        refs = _supervisor_cached_decision_refs(
            state_dir, child.get("refs") or [], agent=agent
        )
        for pr_number in refs:
            key = (agent, pr_number)
            if key in seen:
                continue
            seen.add(key)
            state = read_pr_state(state_dir, pr_number)
            summary = _cached_user_decision_summary(state)
            if summary:
                decisions.append((agent, pr_number, summary))
    return decisions


def _supervisor_cached_decision_refs(
    state_dir: str, startup_refs: list[Any], *, agent: str = ""
) -> list[int]:
    refs: set[int] = set()
    for ref in startup_refs:
        try:
            refs.add(int(ref))
        except (TypeError, ValueError):
            continue
    refs.update(_seam().read_watch_refs(state_dir))
    refs.update(_seam().read_watch_override_refs(state_dir))
    try:
        entries = os.listdir(state_dir)
    except FileNotFoundError:
        entries = []
    except OSError as exc:
        agent_context = f" agent={agent!r}" if agent else ""
        raise RuntimeError(
            "failed to scan cached supervisor PR state files"
            f"{agent_context} state_dir={state_dir!r}: {type(exc).__name__}: {exc}"
        ) from exc
    for entry in entries:
        json_match = re.fullmatch(r"pr_(\d+)\.json", entry)
        legacy_match = re.fullmatch(r"pr-(\d+)\.state", entry)
        match = json_match or legacy_match
        if match is not None:
            refs.add(int(match.group(1)))
    return sorted(refs)


def _assign_unowned_prs_to_cover_agent(
    *,
    repo_root: str,
    cover_agent: str,
    unowned: list[tuple[int, str]],
    by_owner: dict[str, list[int]],
) -> list[int]:
    """Route unowned-prefix PRs to ``cover_agent`` (hstack#636).

    Pre-supervisor (and pre-hstack#636), unowned PRs were silently
    parked: a one-line startup warning, then four "running" children
    with ``run_count=0`` forever. Per-issue resolution: auto-cover the
    unowned set via the coordinator child. We:

    1. Append the unowned PR numbers to ``by_owner[cover_agent]`` so
       the cover child sees them in its initial ref list.
    2. Atomically seed watch, raw override, and supervisor-assignment
       provenance so the child's cross-agent boundary check (which fails closed
       for any branch_owner != ``my_agent``) lets these branches through.

    Returns the sorted list of unowned PR numbers actually assigned to
    the cover agent.
    """
    unowned_refs = sorted({pr for pr, _head in unowned})
    if not unowned_refs:
        return []
    existing = set(by_owner.get(cover_agent, []))
    by_owner[cover_agent] = sorted(existing | set(unowned_refs))
    cover_state_dir = _seam()._agent_scoped_state_dir(repo_root, cover_agent)
    os.makedirs(cover_state_dir, exist_ok=True)
    register_supervisor_watch_override_refs(cover_state_dir, unowned_refs)
    # The source-specific helper also extends the cover child's WATCH LIST.
    # by_owner only seeds the child's INITIAL refs at startup; on periodic
    # re-cover the baseline child is already running, so the durable watch is
    # required to keep a newly discovered unowned PR from being stranded.
    return unowned_refs


def _parse_daemon_start_pid(output: str) -> int | None:
    """Extract the real background daemon PID from ``daemon start`` output."""
    for pattern in (_DAEMON_STARTED_RE, _DAEMON_ATTACHED_RE):
        match = pattern.search(output)
        if match is not None:
            return int(match.group(1))
    return None


def _parse_daemon_start_state_dir(output: str) -> str | None:
    """Extract the child daemon's actual state dir from ``daemon start`` output.

    Fresh launches report ``Daemon started ... state_dir=...`` while attach-success
    reports ``Added watched PRs ... state_dir=... refs=...``. Both are valid child
    start outcomes from the supervisor's perspective and must resolve to the actual
    daemon-owned state dir rather than a supervisor-side recomputation.
    """
    for pattern in (_DAEMON_STARTED_STATE_DIR_RE, _DAEMON_ATTACHED_STATE_DIR_RE):
        match = pattern.search(output)
        if match is not None:
            return match.group(1).strip() or None
    return None


def _coerce_pid(value: object) -> int:
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        return 0


def _append_child_start_log(log_path: str, command_text: str, output: str) -> str | None:
    try:
        with open(log_path, "a", encoding="utf-8") as log_file:
            log_file.write(f"$ {command_text}\n")
            if output:
                log_file.write(output)
                if not output.endswith("\n"):
                    log_file.write("\n")
    except OSError as exc:
        return f"{type(exc).__name__}: {exc}"
    return None


def _child_start_timeout_seconds(env: dict[str, str]) -> float:
    """Return a timeout that cannot undercut the launcher's ready wait."""
    raw_ready_wait = env.get("OWN_PR_DAEMON_READY_WAIT_SECONDS", "30")
    try:
        ready_wait_seconds = float(raw_ready_wait)
    except ValueError:
        return float(_CHILD_START_WAIT_SECONDS)
    return max(
        float(_CHILD_START_WAIT_SECONDS),
        ready_wait_seconds + _CHILD_START_READY_WAIT_MARGIN_SECONDS,
    )


def _unscoped_repo_lock_path(repo_root: str) -> str:
    """Compute the legacy singleton lock path even from a scoped shell."""
    scoped_value = os.environ.pop(_AGENT_SCOPE_ENV_VAR, None)
    agent_value = os.environ.pop("OWN_PR_DAEMON_AGENT", None)
    try:
        return compute_repo_lock_path(repo_root)
    finally:
        if agent_value is not None:
            os.environ["OWN_PR_DAEMON_AGENT"] = agent_value
        if scoped_value is not None:
            os.environ[_AGENT_SCOPE_ENV_VAR] = scoped_value


def _running_unscoped_daemon_lock(
    repo_root: str,
    cli: Any,
) -> tuple[int, str, str] | None:
    """Return the active legacy daemon lock, if one exists."""
    lock_path = _unscoped_repo_lock_path(repo_root)
    lock_metadata = _seam().read_repo_lock_metadata(lock_path)
    if lock_metadata is None:
        return None
    pid = _coerce_pid(lock_metadata.get("pid"))
    state_dir = str(lock_metadata.get("state_dir") or "")
    startup_pending = (
        bool(state_dir)
        and os.path.exists(cli._startup_pending_path(state_dir))
    )
    if pid > 0 and (
        cli._pid_is_running(pid, state_dir or None)
        or (startup_pending and cli._pid_exists(pid))
    ):
        return pid, state_dir, lock_path
    return None
