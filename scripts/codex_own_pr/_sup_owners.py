"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
from types import ModuleType
from typing import Any

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr._sup_core import (
    _SUPERVISOR_GH_TIMEOUT_SECONDS,
)
from codex_own_pr.state import (
    followup_parent_pr_number_from_head_ref,
    read_excluded_watch_refs,
    write_excluded_watch_refs,
    write_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def enumerate_open_pr_owners(
    *,
    repo_root: str | None = None,
    include_refs: set[int] | None = None,
    run_subprocess: object = None,
) -> tuple[dict[str, list[int]], list[tuple[int, str]]]:
    """Group open PRs by resolved branch-owner agent identity.

    Returns ``(by_owner, unowned)`` where ``by_owner`` maps the
    normalized agent slug to the sorted list of PR numbers it owns,
    and ``unowned`` lists ``(pr_number, head_ref)`` pairs whose
    branch prefix did not resolve to a CONFIGURED agent identity (or
    whose follow-up parent lookup degraded). The supervisor leaves
    ``unowned`` PRs to be handled by an existing daemon if the
    operator has one running, or surfaces them to the operator via
    status output — it never spawns a "catch-all" child for them
    because doing so would defeat the cross-agent guard.

    When ``repo_root`` is provided, the resolved owner MUST appear in
    the configured agent roster (``.hstack.yaml`` ``agents:`` block,
    canonicalized via ``AGENTS.md``) before a child daemon is spawned
    for it. Without this gate, branches like ``fix/foo`` resolve to
    owner ``"fix"`` and the supervisor would happily spawn
    ``OWN_PR_DAEMON_AGENT=fix`` — making the cross-agent guard pass
    inside the child and letting external/non-agent branches be
    mutated. The roster filter is the supervisor-side defense; the
    cross-agent guard inside the child is the second layer
    (#425 review HIGH).

    Fails LOUDLY with a clear stderr message if ``gh pr list`` is
    unavailable / errors / returns unparseable JSON. The supervisor
    refuses to start half-blind: a partial enumeration would silently
    leave entire agent groups uncovered.
    """
    prs = _list_open_prs(run_subprocess or subprocess.run)
    canonical_roster = _canonical_agent_roster(repo_root)
    by_owner: dict[str, list[int]] = {}
    unowned: list[tuple[int, str]] = []
    for entry in prs:
        number, head_ref, is_cross_repository, is_draft = _open_pr_fields(entry)
        if include_refs is not None and number not in include_refs:
            continue
        if is_cross_repository or is_draft:
            continue
        owner = _rostered_owner(head_ref, repo_root=repo_root, canonical_roster=canonical_roster)
        if owner is None:
            unowned.append((number, head_ref))
            continue
        by_owner.setdefault(owner, []).append(number)
    for owner_slug in by_owner:
        by_owner[owner_slug].sort()
    return by_owner, unowned


def _list_open_prs(runner: object) -> list[Any]:
    """``gh pr list`` (open PRs, up to 1000) as a JSON list; any failure is a loud ``RuntimeError``."""
    cmd = [
        gh_executable(), "pr", "list",
        "--state", "open",
        "--json", "number,headRefName,isCrossRepository,isDraft",
        "--limit", "1000",
    ]
    try:
        result = runner(  # type: ignore[operator]
            cmd, capture_output=True, text=True, check=False, timeout=_SUPERVISOR_GH_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "supervisor: 'gh' CLI not found on PATH; cannot enumerate "
            f"open PRs to group by branch-owner agent: {exc}"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "supervisor: 'gh pr list' timed out after "
            f"{_SUPERVISOR_GH_TIMEOUT_SECONDS}s; refusing to start a "
            "supervisor with a partial PR enumeration"
        ) from exc
    if result.returncode != 0:
        raise RuntimeError(
            "supervisor: 'gh pr list' exited rc="
            f"{result.returncode}; stderr={result.stderr.strip()!r}; "
            "refusing to start a supervisor with a partial PR enumeration"
        )
    return _parse_open_pr_list(result.stdout)


def _parse_open_pr_list(stdout: str | None) -> list[Any]:
    try:
        prs = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            "supervisor: 'gh pr list' returned unparseable JSON: "
            f"{exc}; stdout head={stdout[:200]!r}"
        ) from exc
    if not isinstance(prs, list):
        raise RuntimeError(
            "supervisor: 'gh pr list' returned non-list JSON "
            f"(type={type(prs).__name__})"
        )
    return prs


def _canonical_agent_roster(repo_root: str | None) -> set[str]:
    """The repo's configured agents, canonicalized; empty when no ``repo_root`` (no roster gate).

    Built ONCE per enumeration call. Without this gate,
    ``resolve_head_ref_owner_identity`` returns raw branch prefixes for
    non-agent branches (``fix/foo`` → ``"fix"``), and the supervisor would
    spawn a child daemon with ``OWN_PR_DAEMON_AGENT=fix``. The cross-agent
    guard would then pass inside that child and let external/fix/feature
    branches be mutated — exactly the failure the supervisor is supposed to
    prevent (#425 review HIGH).
    """
    canonical_roster: set[str] = set()
    if repo_root is None:
        return canonical_roster
    from codex_own_pr.state import (
        _configured_agents_for_repo,
        canonical_agent_slug,
        normalize_agent_identity,
    )
    agents_map, roster = _configured_agents_for_repo(repo_root)
    for slug in [*roster, *agents_map.values()]:
        canonical = normalize_agent_identity(
            canonical_agent_slug(repo_root, slug)
        ) or normalize_agent_identity(slug)
        if canonical:
            canonical_roster.add(canonical)
    return canonical_roster


def _open_pr_fields(entry: object) -> tuple[int, str, bool, bool]:
    """``(number, headRefName, isCrossRepository, isDraft)`` of one ``gh pr list`` entry, validated."""
    if not isinstance(entry, dict):
        raise RuntimeError(
            "supervisor: 'gh pr list' returned a non-object entry; "
            f"payload={entry!r}"
        )
    try:
        return (
            int(entry["number"]),
            str(entry["headRefName"] or ""),
            bool(entry["isCrossRepository"]),
            bool(entry["isDraft"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            "supervisor: 'gh pr list' returned an entry without the "
            "expected number, headRefName, isCrossRepository, and isDraft "
            f"fields; payload={entry!r}"
        ) from exc


def _rostered_owner(head_ref: str, *, repo_root: str | None, canonical_roster: set[str]) -> str | None:
    """The branch owner when it is a configured agent; ``None`` means unowned. A degraded follow-up refuses."""
    owner = _seam().resolve_head_ref_owner_identity(head_ref, repo_root=repo_root)
    if not owner:
        parent_pr = followup_parent_pr_number_from_head_ref(head_ref)
        if parent_pr is not None:
            raise RuntimeError(
                "supervisor: failed to resolve branch-owner for follow-up "
                f"head_ref={head_ref!r} parent_pr={parent_pr}; refusing to "
                "start with partial ownership. See the codex_own_pr.daemon "
                "warning log for the underlying gh pr view failure."
            )
        return None
    if repo_root is not None and owner not in canonical_roster:
        # The owner resolved to something that isn't in this
        # repo's configured agent roster (e.g. ``fix``,
        # ``feature``, an external contributor's prefix). Refuse
        # to spawn a child for it; classify as unowned so the
        # operator sees it surfaced loudly.
        return None
    return owner


def _child_log_path(supervisor_path: str, agent: str) -> str:
    base = supervisor_path[:-len(".json")] if supervisor_path.endswith(".json") else supervisor_path
    return f"{base}.{agent}.log"


def _supervisor_bootstrap_path(supervisor_path: str) -> str:
    base = supervisor_path[:-len(".json")] if supervisor_path.endswith(".json") else supervisor_path
    return f"{base}.bootstrap.json"


def _supervisor_log_path(supervisor_path: str) -> str:
    base = supervisor_path[:-len(".json")] if supervisor_path.endswith(".json") else supervisor_path
    return f"{base}.log"


def _supervisor_ready_path(supervisor_path: str) -> str:
    base = supervisor_path[:-len(".json")] if supervisor_path.endswith(".json") else supervisor_path
    return f"{base}.ready"


def _remove_runtime_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        return


def _capture_overflow_state_entry(state_dir: str) -> dict[str, Any]:
    os.makedirs(state_dir, exist_ok=True)
    return {
        "state_dir": state_dir,
        "watch_refs": _seam().read_watch_refs(state_dir),
        "excluded_refs": read_excluded_watch_refs(state_dir),
    }


def _restore_overflow_state_entry(rollback: dict[str, Any]) -> None:
    state_dir = str(rollback["state_dir"])
    os.makedirs(state_dir, exist_ok=True)
    write_watch_refs(state_dir, list(rollback["watch_refs"]))
    write_excluded_watch_refs(state_dir, list(rollback["excluded_refs"]))


def _reserve_overflow_state_entry(
    *,
    state_dir: str,
    pr: int,
    rollback: dict[str, Any],
) -> None:
    write_watch_refs(state_dir, [pr])
    write_excluded_watch_refs(
        state_dir,
        [ref for ref in rollback["excluded_refs"] if ref != pr],
    )


def _restore_initial_overflow_baseline_state(
    rollback: dict[str, Any],
) -> None:
    for overflow_rollback in reversed(
        list(rollback.get("overflow_state_rollbacks") or [])
    ):
        _restore_overflow_state_entry(overflow_rollback)
    _restore_overflow_state_entry(rollback)


def _restore_initial_overflow_baseline_states(
    rollbacks: dict[str, dict[str, Any]],
) -> list[str]:
    failures: list[str] = []
    for agent, rollback in rollbacks.items():
        try:
            _restore_initial_overflow_baseline_state(rollback)
        except (OSError, TypeError, ValueError) as exc:
            failures.append(
                "agent="
                f"{agent} state_dir={rollback.get('state_dir')!r} "
                f"restore failed: {type(exc).__name__}: {exc}"
            )
    return failures


def _reserve_planned_overflow_states(
    repo_root: str,
    agent: str,
    overflow_assignments: list[tuple[int, int]],
    overflow_state_rollbacks: list[dict[str, Any]],
) -> None:
    """Reserve each planned overflow PR in its instance state dir, recording a rollback entry first."""
    for pr, instance_index in overflow_assignments:
        overflow_state_dir = _seam()._agent_scoped_state_dir(
            repo_root,
            agent,
            instance_index=instance_index,
        )
        overflow_state_rollback = _capture_overflow_state_entry(
            overflow_state_dir
        )
        overflow_state_rollbacks.append(overflow_state_rollback)
        _reserve_overflow_state_entry(
            state_dir=overflow_state_dir,
            pr=pr,
            rollback=overflow_state_rollback,
        )


def _roll_back_failed_prime(rollback: dict[str, Any], *, agent: str, cause: BaseException) -> None:
    """Restore the pre-prime state; a failing rollback is raised chained to the original failure."""
    try:
        _restore_initial_overflow_baseline_state(rollback)
    except (OSError, TypeError, ValueError) as restore_exc:
        raise RuntimeError(
            "failed to prime initial overflow startup state for "
            f"agent={agent}, and rollback also failed: "
            f"{type(restore_exc).__name__}: {restore_exc}"
        ) from cause
