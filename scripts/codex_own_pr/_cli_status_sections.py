"""Discovery, blocker-section and peer printing for daemon status (split out of _cli_status, which re-
exports these names; #1489).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from typing import Any

from codex_own_pr._cli_status_checks import (
    _cli,
)
from codex_own_pr.daemon import (
    BLOCKER_CHECKS,
    BLOCKER_CLASSES_ORDERED,
    BLOCKER_DAEMON,
    BLOCKER_MERGE_STATE,
    BLOCKER_REVIEW,
    BLOCKER_USER_DECISION,
)

logger = logging.getLogger("codex_own_pr.cli")


def _collect_pr_state_refs(state_dir: str) -> tuple[list[int], str]:
    """Return PR numbers with persisted per-PR daemon state files."""
    try:
        names = os.listdir(state_dir)
    except OSError as exc:
        return [], str(exc)

    refs: set[int] = set()
    for name in names:
        if name.startswith("pr_") and name.endswith(".json"):
            raw_ref = name[len("pr_"):-len(".json")]
        elif name.startswith("pr-") and name.endswith(".state"):
            raw_ref = name[len("pr-"):-len(".state")]
        else:
            continue
        try:
            refs.add(int(raw_ref))
        except ValueError:
            continue
    return sorted(refs), ""


def _collect_child_runtime_refs(state_dir: str) -> list[int]:
    """Return PR numbers with persisted child-runtime directories."""
    try:
        return sorted(set(int(ref) for ref in _cli().list_child_runtime_prs(state_dir)))
    except Exception as exc:  # noqa: BLE001 - status must stay best-effort
        logger.warning("Failed to list own-pr child runtimes for status: %s", exc)
        return []


def _render_all_open_discovery_degraded(
    *,
    state_dir: str,
    fallback_watch_refs: list[int],
    discovery_error: str,
) -> list[int]:
    """Render all-open degraded-mode watch-set evidence and return inferred refs."""
    active_child_prs = _collect_child_runtime_refs(state_dir)
    state_file_prs, state_file_error = _collect_pr_state_refs(state_dir)
    inferred_watch_refs = sorted(
        set(fallback_watch_refs) | set(active_child_prs) | set(state_file_prs)
    )

    print("all_open_discovery: degraded")
    print(
        "WARNING: GitHub auth/discovery failed; all-open watch set may be "
        "partial until live discovery succeeds again."
    )
    print(f"all_open_discovery_error: {discovery_error}")
    print(f"fallback_watch_refs: {fallback_watch_refs}")
    print(f"active_child_prs: {active_child_prs}")
    if state_file_error:
        print(f"state_file_prs_error: {state_file_error}")
    print(f"state_file_prs: {state_file_prs}")
    print(f"inferred_watch_refs: {inferred_watch_refs}")
    return inferred_watch_refs


def _render_blockers_footer(
    pending_user_decisions: list[tuple[int, str]],
    blockers_by_class: dict[str, list[tuple[int, str]]],
    probe_degraded_entries: list[tuple[int, str]],
    unreachable_entries: list[tuple[int, object, str]],
) -> None:
    """Render the end-of-status blocker taxonomy footer (hstack#343).

    Issue #1688 acceptance criteria 3 + 4: the footer ALWAYS ends with
    a dedicated, operator-actionable user-decision summary —
    ``User decisions pending:`` followed by per-PR bullets when at
    least one OPEN PR has a pending decision, or the literal string
    ``No user decisions pending.`` when none. The summary is the LAST
    thing printed so it is the line a hurried operator sees first when
    they scroll to the bottom of a long status dump.
    """
    any_blocker_printed = _print_blocker_sections(pending_user_decisions, blockers_by_class)
    # hstack#351 round-10 (option C): probe-degraded PRs render in
    # a dedicated section so the blocker taxonomy stays accurate
    # (``BLOCKER_DAEMON`` would imply merge-blocked) while operators
    # still see degradation with the underlying gh cause.
    if probe_degraded_entries:
        _print_status_incomplete(probe_degraded_entries, any_blocker_printed)
    if any_blocker_printed:
        if unreachable_entries:
            print(
                "\nWARNING: this footer is incomplete because "
                f"{len(unreachable_entries)} PR snapshot fetch(es) failed above. "
                "Review/checks/merge-state classes for those PRs cannot be verified."
            )
    else:
        print("=== No blockers across user-decision, review, checks, merge-state, daemon-local ===")
    # Issue #1688 acceptance criteria 3 + 4: the END of status output
    # is always a dedicated user-decision summary. We write it AFTER
    # every other footer section so operators who scroll to the bottom
    # see the actionable line without having to parse the broader
    # blocker taxonomy. The phrasing matches the issue spec verbatim
    # so downstream tooling and operator muscle-memory have a stable
    # anchor.
    print()
    if pending_user_decisions:
        print("User decisions pending:")
        for pr_number, summary in pending_user_decisions:
            print(f"- PR #{pr_number}: {summary}")
    else:
        print("No user decisions pending.")


_BLOCKER_SECTION_TITLES = {
    BLOCKER_USER_DECISION: "USER DECISIONS PENDING",
    BLOCKER_REVIEW: "REVIEW BLOCKED",
    BLOCKER_CHECKS: "CHECKS BLOCKED",
    BLOCKER_MERGE_STATE: "MERGE-STATE BLOCKED",
    BLOCKER_DAEMON: "DAEMON-LOCAL BLOCKED",
}


def _print_blocker_sections(
    pending_user_decisions: list[tuple[int, str]], blockers_by_class: dict[str, list[tuple[int, str]]]
) -> bool:
    """Print the user-decision section and each non-empty blocker class; whether anything printed."""
    any_blocker_printed = False
    if pending_user_decisions:
        any_blocker_printed = True
        print(f"=== {_BLOCKER_SECTION_TITLES[BLOCKER_USER_DECISION]} ===")
        for pr_number, summary in pending_user_decisions:
            print(f"  - PR #{pr_number}: {summary}")
        print(
            "\nReply on each PR's thread to unblock the daemon. "
            "Status output will stop showing the PR here once the "
            "user_decision blocker is resolved."
        )
    for blocker_class in BLOCKER_CLASSES_ORDERED:
        if blocker_class == BLOCKER_USER_DECISION:
            continue  # already rendered with its inline summary
        entries = blockers_by_class.get(blocker_class, [])
        if not entries:
            continue
        any_blocker_printed = True
        if any_blocker_printed:
            print()
        print(f"=== {_BLOCKER_SECTION_TITLES[blocker_class]} ===")
        for pr_number, label in entries:
            print(f"  - PR #{pr_number}: {label}")
    return any_blocker_printed


def _print_status_incomplete(probe_degraded_entries: list[tuple[int, str]], any_blocker_printed: bool) -> None:
    if any_blocker_printed:
        print()
    print("=== STATUS INCOMPLETE ===")
    print(
        "Required-check probe degraded for the PRs below — the "
        "checks-class footer above is incomplete for them. The "
        "PR is NOT necessarily merge-blocked; this section "
        "surfaces probe failures so an operator can fix the "
        "underlying gh / auth / network issue and re-run "
        "'daemon status' to verify."
    )
    for pr_number, cause in probe_degraded_entries:
        print(f"  - PR #{pr_number}: {cause}")


def _live_registry_rows() -> tuple[list[Any], Callable[[float, float], str], float] | None:
    """``(live daemon rows, classify_liveness, now)``; ``None`` after printing why the registry is unavailable."""
    try:
        import time

        from hstack.dashboard.backend.collectors._liveness import (
            classify_liveness,
        )
        from hstack.registry import Registry
    except ImportError:
        print("  (registry unavailable)")
        return None
    try:
        rows = Registry().fetch_daemons(include_stopped=False, reconcile=True)
    except (OSError, RuntimeError) as exc:
        print(f"  (registry unavailable: {type(exc).__name__})")
        return None
    return list(rows), classify_liveness, time.time()


def _print_codex_peers(
    *,
    executor: str,
    repo_prefix: str,
    instance: str,
    exclude_pid: int,
) -> None:
    """Mirror of the bash daemon's ``peers:`` block in ``cmd_status``.

    Surfaces other live registry rows sharing this codex daemon's
    identity. Helps the operator catch accidental double-launches
    without grepping the registry by hand. Registry failures degrade
    to ``(registry unavailable)`` — peers is informational, never the
    reason daemon-status exits non-zero.
    """
    print("peers:")
    registry = _live_registry_rows()
    if registry is None:
        return
    rows, classify_liveness, now = registry
    peers = [
        row for row in rows
        if (row.executor, row.repo_prefix, row.instance) == (executor, repo_prefix, instance)
        and row.pid != exclude_pid
    ]
    for row in peers:
        age = max(0.0, now - row.last_heartbeat_at)
        liveness = classify_liveness(age, row.interval_s)
        print(
            f"  peer pid={row.pid} host={row.host} "
            f"age={int(age)}s liveness={liveness}"
        )
    if not peers:
        print("  (none)")
