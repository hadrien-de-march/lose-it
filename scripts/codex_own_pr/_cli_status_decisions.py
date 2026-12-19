"""Open-PR entries, decisions and blockers for daemon status (split out of _cli_status, which re-
exports these names; #1489).
"""

from __future__ import annotations

from codex_own_pr._cli_status_checks import (
    _blocker_label,
    _cli,
)
from codex_own_pr.child import ChildRuntimeIntegrityError, ChildRuntimeStatus
from codex_own_pr.daemon import (
    _MERGE_STATE_BLOCKED,
    BLOCKER_USER_DECISION,
    PROBE_DEGRADED,
    PRDaemon,
    classify_pr_blockers,
)
from codex_own_pr.snapshots import (
    summarize_user_decision_body,
    unanswered_escalation_for_open_pr,
)
from codex_own_pr.state import (
    DaemonConfig,
)


def _runtime_status_extras(runtime_status: ChildRuntimeStatus) -> list[str]:
    """Return the operator-facing extras list for a child runtime status."""
    extras: list[str] = [
        f"pid={runtime_status.pid}",
        f"runtime_for={runtime_status.runtime_seconds}s",
        f"idle_for={runtime_status.idle_seconds}s",
    ]
    if runtime_status.worktree_path:
        extras.append(f"worktree_path={runtime_status.worktree_path}")
    if runtime_status.claimed_slot:
        extras.append(f"claimed_slot={runtime_status.claimed_slot}")
    if runtime_status.last_stage:
        extras.append(f"last_stage={runtime_status.last_stage}")
    if runtime_status.last_stage_at:
        extras.append(f"last_stage_at={runtime_status.last_stage_at}")
    if runtime_status.last_output_at:
        extras.append(f"last_output_at={runtime_status.last_output_at}")
    if runtime_status.launch_head_oid:
        extras.append(f"launch_head_oid={runtime_status.launch_head_oid}")
    if runtime_status.current_head_oid:
        extras.append(f"current_head_oid={runtime_status.current_head_oid}")
    if runtime_status.worktree_dirty != "unknown":
        extras.append(f"worktree_dirty={runtime_status.worktree_dirty}")
    return extras


def _cached_user_decision_summary(state: object) -> str:
    """Return a status-safe summary from cached daemon state only."""
    if not getattr(state, "blocked_on_user_decision", False):
        return ""
    cached_body = getattr(state, "blocked_comment_summary", "") or ""
    if cached_body:
        summary_lines = list(summarize_user_decision_body(cached_body))
        if summary_lines:
            return summary_lines[0]
        first_line = cached_body.splitlines()[0].strip()
        if first_line.startswith("USER DECISION REQUIRED:"):
            return first_line[:200]
    published_at = getattr(state, "blocked_comment_published_at", "") or "unknown"
    return (
        "USER DECISION REQUIRED: cached daemon user_decision block "
        f"(published_at={published_at}; GitHub snapshot unavailable, see PR thread)"
    )


def _cached_top_decisions_from_unreachable(
    unreachable_entries: list[tuple[int, object, str]],
) -> list[tuple[int, str, list[str]]]:
    """Surface cached decision blocks when GitHub snapshot fetch failed.

    Live comment scans remain the authoritative status source. This is
    the loud fallback for rate limits/timeouts: if the daemon has a
    persisted user-decision block and the PR cannot be fetched, status
    should show a "verify this" decision rather than silently print
    "No user decisions pending."
    """
    decisions: list[tuple[int, str, list[str]]] = []
    for pr_number, state, error in unreachable_entries:
        summary = _cached_user_decision_summary(state)
        if not summary:
            continue
        headline = summary
        if headline.startswith("USER DECISION REQUIRED: "):
            headline = headline[len("USER DECISION REQUIRED: "):]
        if error:
            headline = f"{headline} (cached; snapshot_error={error})"
        else:
            headline = f"{headline} (cached; GitHub snapshot unavailable)"
        decisions.append((pr_number, headline, []))
    return decisions


def _collect_top_decisions(
    daemon: PRDaemon,
    open_entries: list[tuple[int, object, object]],
    owner_login: str = "",
) -> list[tuple[int, str, list[str]]]:
    """Collect pending ``USER DECISION REQUIRED`` entries for OPEN PRs.

    Detection is done by scanning each OPEN PR snapshot's comments for
    the ``USER DECISION REQUIRED:`` marker (per CLAUDE.md the canonical
    operator-escalation prefix) and discarding escalations that already
    have an external reply, via
    :func:`unanswered_escalation_for_open_pr`. Issue #1688:

      * The scan is sourced from LIVE GitHub state (``open_entries``
        is built from successful ``fetch_snapshot`` calls returning
        ``state == "OPEN"``), so cached daemon flags
        (``state.blocked_on_user_decision``) cannot create stale
        decisions for already-merged or already-answered PRs.
      * As a safety net we still pull the daemon classifier reason
        for the same PR — when the classifier agrees the PR is in
        the user-decision phase but the comment scan returned
        nothing, a placeholder line is emitted so operators see
        SOMETHING is wrong rather than a silent drop.

    Closed/merged/unreachable PRs are intentionally ignored: the
    issue's failure mode was merged PRs being reported as active
    blockers via cached flags. Routing this list through
    ``open_entries`` only is the structural fix.
    """
    top_decisions: list[tuple[int, str, list[str]]] = []
    for pr_number_top, state_top, snapshot_top in open_entries:
        if snapshot_top is None:
            continue
        decision = _top_decision_for(daemon, pr_number_top, state_top, snapshot_top, owner_login)
        if decision is not None:
            top_decisions.append(decision)
    return top_decisions


def _top_decision_for(
    daemon: PRDaemon, pr_number_top: int, state_top: object, snapshot_top: object, owner_login: str
) -> tuple[int, str, list[str]] | None:
    escalation_top = unanswered_escalation_for_open_pr(snapshot_top, owner_login)
    if escalation_top is None:
        # Comment scan said "no pending decision". Cross-check the
        # daemon classifier so a PR the daemon is itself blocking
        # on user input is still surfaced as an explicit
        # placeholder rather than disappearing.
        phase_top, reason_top = daemon._classify_pr_status(
            pr_number_top, snapshot_top, state_top
        )
        if phase_top == "blocked" and "user_decision" in reason_top:
            return (
                pr_number_top,
                "(daemon flagged user_decision but no matching "
                "USER DECISION REQUIRED: comment found on PR; "
                "see PR thread)",
                [],
            )
        return None
    _ts_top, body_top = escalation_top
    summary_lines_top = list(summarize_user_decision_body(body_top))
    if not summary_lines_top:
        return (
            pr_number_top,
            "(escalation body did not match expected shape; see PR thread)",
            [],
        )
    headline_top = summary_lines_top[0]
    if headline_top.startswith("USER DECISION REQUIRED: "):
        headline_top = headline_top[len("USER DECISION REQUIRED: "):]
    return pr_number_top, headline_top, summary_lines_top[1:]


def _render_open_pr_entry(
    pr_number: int,
    state: object,
    snapshot: object,
    daemon: PRDaemon,
    config: DaemonConfig,
    state_dir: str,
    pending_user_decisions: list[tuple[int, str]],
    blockers_by_class: dict[str, list[tuple[int, str]]],
    probe_degraded_entries: list[tuple[int, str]],
    override_refs: set[int] | None = None,
) -> None:
    """Render the per-PR scheduler-state line + side-effects on the footer lists."""
    phase, reason, extras = _open_pr_phase(pr_number, state, snapshot, daemon, config, state_dir)
    extras.extend(_open_pr_state_extras(state, snapshot))
    if override_refs and pr_number in override_refs:
        extras.append("OVERRIDE=YES")
    print(
        f"PR #{pr_number}: phase={phase} reason={reason} "
        + " ".join(extras)
    )
    # Surface the operator-actionable USER DECISION summary inline so
    # the status output answers "what's pending?" without forcing the
    # operator to open the PR comments. Issue #1688: detection is the
    # comment scan via ``unanswered_escalation_for_open_pr`` because
    # the daemon's cached ``state.blocked_on_user_decision`` flag can
    # lag behind GitHub (the original failure mode of #1688). We still
    # cross-check the daemon classifier to surface the case where the
    # daemon thinks a decision is pending but no matching escalation
    # comment was found — that's a real bug operators need to see, not
    # a silent drop.
    if snapshot is not None:
        _record_open_pr_user_decision(pr_number, snapshot, phase, reason, config, pending_user_decisions)
    # hstack#343: enumerate every blocker class for this PR. hstack#351
    # round-10 redesign (option C): probe degradation lands in a SEPARATE
    # ``STATUS INCOMPLETE`` section, not a synthetic ``BLOCKER_DAEMON``
    # entry. Look up ``_fetch_required_check_names`` through the cli
    # module so test patches at ``cli_module._fetch_required_check_names``
    # apply.
    _record_open_pr_blockers(pr_number, state, snapshot, phase, reason, blockers_by_class, probe_degraded_entries)


def _open_pr_phase(
    pr_number: int, state: object, snapshot: object, daemon: PRDaemon, config: DaemonConfig, state_dir: str
) -> tuple[str, str, list[str]]:
    """``(phase, reason, extras)``: the classifier's view, refined by the live child runtime when running."""
    phase, reason = daemon._classify_pr_status(pr_number, snapshot, state)
    attempted = "yes" if state.run_count > 0 or state.last_exit != -1 else "no"
    extras = [
        f"attempted={attempted}",
        f"run_count={state.run_count}",
        f"failure_count={state.failure_count}",
        f"last_exit={state.last_exit}",
    ]
    if phase == "running":
        try:
            runtime_status = _cli().inspect_child_runtime_for_pr(
                state_dir,
                pr_number,
                idle_timeout=config.child_idle_timeout,
                current_head_oid=(snapshot.head_oid if snapshot is not None else ""),
            )
        except ChildRuntimeIntegrityError as exc:
            phase = "blocked"
            reason = f"runtime_integrity_error:{exc}"
        else:
            if runtime_status is not None:
                phase = runtime_status.phase
                reason = runtime_status.reason
                extras.extend(_runtime_status_extras(runtime_status))
    return phase, reason, extras


def _open_pr_state_extras(state: object, snapshot: object) -> list[str]:
    """Retry, head-change supersession and merge-state extras, in the order the line has always shown them."""
    extras: list[str] = []
    if state.next_retry_epoch > 0:
        extras.append(f"next_retry_epoch={int(state.next_retry_epoch)}")
    if getattr(state, "last_superseded_new_head_oid", ""):
        extras.append("last_superseded_by_head_change=yes")
        if getattr(state, "last_superseded_old_head_oid", ""):
            extras.append(
                f"superseded_old_head={state.last_superseded_old_head_oid}"
            )
        extras.append(f"superseded_new_head={state.last_superseded_new_head_oid}")
        if getattr(state, "last_superseded_at", ""):
            extras.append(f"superseded_at={state.last_superseded_at}")
        extras.append(f"superseded_child_exit={state.last_superseded_exit}")
    merge_state = (snapshot.merge_state_status if snapshot is not None else "").upper()
    if merge_state:
        extras.append(f"merge_state={merge_state}")
        if merge_state in _MERGE_STATE_BLOCKED:
            extras.append("merge_blocked=yes")
    return extras


def _record_open_pr_user_decision(
    pr_number: int, snapshot: object, phase: str, reason: str, config: DaemonConfig,
    pending_user_decisions: list[tuple[int, str]],
) -> None:
    escalation = unanswered_escalation_for_open_pr(
        snapshot, owner_login=config.owner_login
    )
    if escalation is not None:
        summary = (
            "USER DECISION REQUIRED: blocked on operator input "
            "(latest escalation comment missing or unparsable; see PR thread)"
        )
        _ts, body = escalation
        summary_lines = list(summarize_user_decision_body(body))
        for line in summary_lines:
            print(f"    | {line}")
        if summary_lines:
            summary = summary_lines[0]
        pending_user_decisions.append((pr_number, summary))
    elif phase == "blocked" and "user_decision" in reason:
        pending_user_decisions.append(
            (
                pr_number,
                "USER DECISION REQUIRED: daemon classifier flagged "
                "user_decision but no matching USER DECISION REQUIRED: "
                "comment was found on the PR (see PR thread)",
            )
        )


def _record_open_pr_blockers(
    pr_number: int, state: object, snapshot: object, phase: str, reason: str,
    blockers_by_class: dict[str, list[tuple[int, str]]], probe_degraded_entries: list[tuple[int, str]],
) -> None:
    fetched_required_names, probe_cause = _cli()._fetch_required_check_names(
        pr_number
    )
    if fetched_required_names is None:
        classifier_required: set[str] | None | object = PROBE_DEGRADED
        probe_degraded_entries.append((pr_number, probe_cause))
    else:
        classifier_required = fetched_required_names
    pr_blockers = classify_pr_blockers(
        snapshot,
        phase,
        reason,
        required_check_names=classifier_required,
    )
    for blocker_class in pr_blockers:
        if blocker_class == BLOCKER_USER_DECISION:
            continue  # handled above with the inline summary
        label = _blocker_label(
            blocker_class,
            snapshot,
            state,
            reason,
            required_check_names=fetched_required_names,
        )
        blockers_by_class[blocker_class].append((pr_number, label))
