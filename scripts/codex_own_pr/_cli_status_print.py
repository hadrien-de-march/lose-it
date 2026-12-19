"""Header, pid, tracked-bucket and pulse printing for daemon status (split out of _cli_status, which
re-exports these names; #1489).
"""

from __future__ import annotations

import dataclasses
import json
import os
from types import ModuleType

from codex_own_pr._cli_status_decisions import (
    _cached_top_decisions_from_unreachable,
    _cached_user_decision_summary,
    _collect_top_decisions,
    _render_open_pr_entry,
)
from codex_own_pr._cli_status_sections import (
    _collect_child_runtime_refs,
    _print_codex_peers,
    _render_all_open_discovery_degraded,
)
from codex_own_pr.daemon import (
    BLOCKER_CLASSES_ORDERED,
    BLOCKER_DAEMON,
    PRDaemon,
)
from codex_own_pr.state import (
    DaemonConfig,
    read_excluded_watch_refs,
    read_pr_state,
    read_watch_override_refs,
    read_watch_refs,
)


def _print_watch_sets(state_dir: str) -> tuple[list[int], list[int], set[int]]:
    refs = read_watch_refs(state_dir)
    print(f"watch_refs: {refs}")
    excluded_refs = read_excluded_watch_refs(state_dir)
    print(f"excluded_refs: {excluded_refs}")
    override_refs = set(read_watch_override_refs(state_dir))
    print(f"override_refs: {sorted(override_refs)}")
    return refs, excluded_refs, override_refs


def _print_status_header(cli: ModuleType, state_dir: str, config: DaemonConfig) -> int:
    """Print the config/capacity/pid/peers header; the daemon pid read from daemon.pid (0 when none)."""
    print(f"state_dir: {state_dir}")
    print(f"repo_root: {config.repo_root}")
    print(f"interval: {config.interval}s")
    print(f"max_runs_per_pr: {config.max_runs_per_pr}")
    print(f"max_concurrent: {config.max_concurrent_children}")
    # hstack#663 capacity visibility: show the validated live child-runtime
    # set the degraded-discovery path already exposes, plus an ``active/max``
    # summary so the operator can see whether the daemon is at capacity without
    # counting per-PR scheduler lines. Historical ``children/pr-*`` log dirs do
    # not consume capacity (hstack#1187).
    active_child_prs = _collect_child_runtime_refs(state_dir)
    print(f"active_child_prs: {active_child_prs}")
    print(
        f"capacity: {len(active_child_prs)}/{config.max_concurrent_children} "
        f"active children"
    )
    print(f"all_open: {config.all_open}")
    print(f"codex_model: {config.codex_model or 'default'}")
    print(f"engine: {config.engine or 'codex'}")
    self_pid = _print_daemon_pid(cli, state_dir)
    _print_codex_peers(
        executor="codex",
        repo_prefix=(getattr(config, "repo_env_prefix", "") or "").lower(),
        instance=getattr(config, "agent", "") or "",
        exclude_pid=self_pid,
    )
    return self_pid


def _print_daemon_pid(cli: ModuleType, state_dir: str) -> int:
    pid_path = os.path.join(state_dir, "daemon.pid")
    try:
        with open(pid_path) as f:
            pid = int(f.read().strip())
    except (FileNotFoundError, ValueError):
        print("daemon_pid: none")
        return 0
    if cli._pid_is_running(pid, state_dir):
        print(f"daemon_pid: {pid} (running)")
    else:
        print(f"daemon_pid: {pid} (not running)")
    return pid


def _status_tracked_refs(daemon: PRDaemon, config: DaemonConfig, state_dir: str, refs: list[int]) -> list[int]:
    # Use the read-only collector so ``daemon status`` never retires
    # exhausted PRs as a side effect of the status query. Retirement
    # belongs to the run-loop path only (hstack#187 review round 3).
    try:
        tracked_refs = daemon._collect_watch_refs()
    except RuntimeError as exc:
        print(f"tracked_refs_error: {exc}")
        if not config.all_open:
            return refs
        tracked_refs = _render_all_open_discovery_degraded(
            state_dir=state_dir,
            fallback_watch_refs=refs,
            discovery_error=str(exc),
        )
    print(f"tracked_refs: {tracked_refs}")
    return tracked_refs


@dataclasses.dataclass
class _StatusBuckets:
    # Bucket tracked refs by LIVE GitHub state (hstack#305): the daemon's
    # cached pr_*.json files can lag behind GitHub for several reasons —
    # daemon killed before it could retire a closed PR, transient gh
    # failure during the run-loop, etc. Bucket the refs first; then render
    # each bucket separately so the operator sees three distinct lists.
    pending_user_decisions: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    blockers_by_class: dict[str, list[tuple[int, str]]] = dataclasses.field(
        default_factory=lambda: {cls: [] for cls in BLOCKER_CLASSES_ORDERED}
    )
    probe_degraded_entries: list[tuple[int, str]] = dataclasses.field(default_factory=list)
    open_entries: list[tuple[int, object, object]] = dataclasses.field(default_factory=list)
    closed_entries: list[tuple[int, object, object]] = dataclasses.field(default_factory=list)
    unreachable_entries: list[tuple[int, object, str]] = dataclasses.field(default_factory=list)
    excluded_open_entries: list[tuple[int, object]] = dataclasses.field(default_factory=list)
    excluded_unreachable_entries: list[tuple[int, str]] = dataclasses.field(default_factory=list)


def _bucket_tracked_refs(cli: ModuleType, state_dir: str, tracked_refs: list[int], buckets: _StatusBuckets) -> None:
    for pr_number_bucket in tracked_refs:
        bucket_state = read_pr_state(state_dir, pr_number_bucket)
        bucket_snapshot = None
        bucket_error = ""
        try:
            bucket_snapshot = cli.fetch_snapshot(pr_number_bucket)
        except Exception as exc:  # noqa: BLE001 - status must stay best-effort
            bucket_error = str(exc)
        if bucket_snapshot is None:
            buckets.unreachable_entries.append(
                (pr_number_bucket, bucket_state, bucket_error)
            )
                # hstack#343 round-1 MEDIUM: route the unreachable PR
                # into the DAEMON-LOCAL blocker class so the per-class
                # footer enumerates it.
            buckets.blockers_by_class[BLOCKER_DAEMON].append(
                (
                    pr_number_bucket,
                    f"snapshot_unavailable: {bucket_error or 'unknown gh failure'}",
                )
            )
        elif bucket_snapshot.state.upper() == "OPEN":
            buckets.open_entries.append(
                (pr_number_bucket, bucket_state, bucket_snapshot)
            )
        else:
            buckets.closed_entries.append(
                (pr_number_bucket, bucket_state, bucket_snapshot)
            )


def _print_decisions_needed(daemon: PRDaemon, config: DaemonConfig, buckets: _StatusBuckets) -> None:
    # hstack#358: prominent "Decisions Needed" section at the TOP of
    # status output. Operators were missing the user-decision prompts
    # because the only enumeration lived in the footer below the
    # per-PR scheduler dump. Issue #1688: the comment-scan inside
    # ``_collect_top_decisions`` is the canonical detector — it sources
    # from the LIVE OPEN snapshots and ignores cached state, so
    # merged/closed PRs cannot produce false "decision pending"
    # entries even when their pr_*.json still has
    # ``blocked_on_user_decision=true``.
    top_decisions = _collect_top_decisions(
        daemon, buckets.open_entries, owner_login=config.owner_login
    )
    top_decisions.extend(_cached_top_decisions_from_unreachable(buckets.unreachable_entries))

    print()
    print("=== Decisions Needed ===")
    if not top_decisions:
        print("No user decisions pending.")
        return
    for pr_number_dec, headline_dec, options_dec in top_decisions:
        print(f"- PR #{pr_number_dec}: {headline_dec}")
        for option_line in options_dec:
            print(f"    {option_line}")
    print()
    print(
        "Reply on each PR's thread to unblock the daemon. Accepted "
        "reply formats: `USER DECISION: <answer>` (case-insensitive, "
        "optional markdown bold/italic), or any non-bot top-level "
        "comment that quotes the escalation. Replies are detected "
        "by the daemon on its next poll cycle."
    )


def _print_tracked_buckets(
    daemon: PRDaemon, config: DaemonConfig, state_dir: str, buckets: _StatusBuckets, override_refs: set[int]
) -> None:
    """The live-OPEN scheduler lines, then the closed-in-cache and unreachable sections."""
    if buckets.open_entries:
        print("\n--- per-pr scheduler state (live OPEN PRs) ---")
        for pr_number, state, snapshot in buckets.open_entries:
            _render_open_pr_entry(
                pr_number,
                state,
                snapshot,
                daemon,
                config,
                state_dir,
                buckets.pending_user_decisions,
                buckets.blockers_by_class,
                buckets.probe_degraded_entries,
                override_refs=override_refs,
            )
    if buckets.closed_entries:
        _print_closed_entries(buckets.closed_entries)
    if buckets.unreachable_entries:
        _print_unreachable_entries(buckets.unreachable_entries, buckets.pending_user_decisions)


def _print_closed_entries(closed_entries: list[tuple[int, object, object]]) -> None:
    # Issue #1688: name this section verbatim per the acceptance
    # criteria so operators can grep for it and so downstream
    # tooling has a stable header to anchor on. The body text
    # explicitly states "NOT current blockers" so the reader does
    # not confuse cached state with active state — this was the
    # exact misread that prompted the issue.
    print("\n--- Closed PRs still present in daemon cache ---")
    print(
        "These PRs have cached pr_*.json state but are no longer open on "
        "GitHub. The next run-loop reconcile will retire them; they are "
        "NOT current blockers."
    )
    for pr_number, state, snapshot in closed_entries:
        print(
            f"PR #{pr_number}: live_state={snapshot.state} "
            f"merge_state={snapshot.merge_state_status or 'unknown'} "
            f"cached_run_count={state.run_count} "
            f"cached_failure_count={state.failure_count}"
        )


def _print_unreachable_entries(
    unreachable_entries: list[tuple[int, object, str]], pending_user_decisions: list[tuple[int, str]]
) -> None:
    print("\n--- PRs unreachable from GitHub (snapshot fetch failed) ---")
    for pr_number, state, error in unreachable_entries:
        cached_decision_summary = _cached_user_decision_summary(state)
        if cached_decision_summary:
            pending_user_decisions.append((pr_number, cached_decision_summary))
        print(
            f"PR #{pr_number}: snapshot_error={error} "
            f"cached_run_count={state.run_count}"
            + (
                f" cached_user_decision={cached_decision_summary!r}"
                if cached_decision_summary
                else ""
            )
        )


def _status_daemon_agent(cli: ModuleType, config: DaemonConfig) -> str:
    if not config.repo_root:
        return ""
    try:
        return cli.resolve_daemon_agent(config.repo_root) or ""
    except Exception as exc:  # noqa: BLE001 — status stays best-effort
        # Surface the diagnostic so a permission/parse error
        # while reading repo identity does not silently suppress
        # every STRANDED marker (#448 review MEDIUM).
        print(
            f"NOTE: status could not resolve daemon agent for "
            f"repo_root={config.repo_root!r}: {type(exc).__name__}: "
            f"{exc}; STRANDED markers may be missing"
        )
        return ""


def _print_last_pulse(state_dir: str) -> None:
    pulse_path = os.path.join(state_dir, "last_pulse")
    try:
        with open(pulse_path) as f:
            pulse_data = json.load(f)
        print(f"last_pulse: {pulse_data.get('pulse', 'unknown')}")
    except (FileNotFoundError, json.JSONDecodeError):
        print("last_pulse: none")
