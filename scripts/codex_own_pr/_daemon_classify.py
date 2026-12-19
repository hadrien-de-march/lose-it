"""Blocker classification for the codex own-pr daemon.

Pure helpers + constants extracted from ``daemon.py`` so the orchestration
loop stays readable. Public symbols are re-exported from
``codex_own_pr.daemon`` for backward compatibility — tests and the cli
status path keep importing them from there.
"""

from __future__ import annotations

from codex_own_pr.snapshots import PRSnapshot

_MERGE_STATE_BLOCKED = {"DIRTY", "CONFLICTING"}

# Blocker classes surfaced by ``classify_pr_blockers`` (hstack#343).
# Each PR can carry multiple blocker classes simultaneously; the
# operator-facing summary enumerates them per class so a PR with no
# user-decision blocker but failing checks is still surfaced as
# blocked in the appropriate class. Order is significant only for
# rendering: ``user_decision`` comes first because it is the most
# operator-actionable; ``daemon`` comes last because it usually
# indicates a budget the daemon will retire on its own.
BLOCKER_USER_DECISION = "user_decision"
BLOCKER_REVIEW = "review"
BLOCKER_CHECKS = "checks"
BLOCKER_MERGE_STATE = "merge_state"
BLOCKER_DAEMON = "daemon"

BLOCKER_CLASSES_ORDERED: tuple[str, ...] = (
    BLOCKER_USER_DECISION,
    BLOCKER_REVIEW,
    BLOCKER_CHECKS,
    BLOCKER_MERGE_STATE,
    BLOCKER_DAEMON,
)
_CHECK_PENDING_STATUSES = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"}
# StatusContext (legacy commit statuses) normalize to
# ``status="COMPLETED"`` with the actual GitHub state landing in
# ``conclusion`` (see ``snapshots._parse_checks``). The state-machine
# is ``EXPECTED|ERROR|FAILURE|PENDING|SUCCESS``; the pending side is
# split between ``EXPECTED`` (the check is configured but the runner
# hasn't reported yet) and ``PENDING`` (running). Both should
# count as a checks-blocker. Without this set the per-class
# taxonomy missed any branch-protection context that hadn't reported
# yet, leaving a PR claimed unblocked while a required legacy
# status was still running. hstack#343 round-2 MEDIUM (#351).
_CHECK_PENDING_CONCLUSIONS = {"PENDING", "EXPECTED"}
_CHECK_FAIL_CONCLUSIONS = {
    "FAILURE",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
    "ERROR",
}
_DAEMON_BLOCKED_REASONS = (
    "cross_agent_probe_failed",
    "max_runs_exhausted",
    "max_runs",
    "max_launch_failures",
    "max_preflight_refusals",
    "runtime_integrity_error",
    "snapshot_unavailable",
)


class _ProbeDegraded:
    """Singleton sentinel used by ``classify_pr_blockers`` to signal
    that the required-check probe could not return a clean answer
    (gh missing, timeout, exit code, parse error, or partially
    malformed payload). When this sentinel is passed as
    ``required_check_names``, the classifier SKIPS the checks
    branch entirely — the cli status path emits a separate
    daemon-level entry naming the degradation so the operator
    knows the checks-class footer for that PR is incomplete
    rather than authoritative.

    Pre-#351 round-5, ``None`` was overloaded for both "no list
    available, treat all as required" (the test-friendly default)
    and "probe failed" (the cli status path). The first semantic
    is a false negative for real failing required checks; the
    second produces false positives by classifying optional
    failing checks as merge blockers. Splitting the two states
    into ``None`` (default — all required) vs ``PROBE_DEGRADED``
    (skip checks branch + emit daemon entry) removes both bugs.
    hstack#351 round-5 MEDIUMs.
    """

    __slots__ = ()

    def __repr__(self) -> str:
        return "PROBE_DEGRADED"


PROBE_DEGRADED: _ProbeDegraded = _ProbeDegraded()


def _has_blocking_required_check(
    snapshot: PRSnapshot, required_check_names: set[str] | None
) -> bool:
    """True when a required check (every check, for ``None``) is pending or failing.

    Split out of ``classify_pr_blockers``; the caller already excluded ``PROBE_DEGRADED``.
    """
    for check in snapshot.checks:
        check_name = check.get("name") or ""
        if (
            required_check_names is not None
            and check_name not in required_check_names
        ):
            # Non-required check — not a merge gate. Skip per
            # hstack#351 round-3 MEDIUM (an advisory Codecov job
            # failing should not block).
            continue
        status = (check.get("status") or "").upper()
        conclusion = (check.get("conclusion") or "").upper()
        if status in _CHECK_PENDING_STATUSES:
            return True
        if status == "COMPLETED" and conclusion in _CHECK_PENDING_CONCLUSIONS:
            # StatusContext (legacy) checks land here: their
            # ``status`` is always COMPLETED and the actual
            # GitHub state is in ``conclusion``. PENDING /
            # EXPECTED conclusions mean the check is still
            # running or hasn't reported yet. hstack#351 round-2
            # MEDIUM.
            return True
        if status == "COMPLETED" and conclusion in _CHECK_FAIL_CONCLUSIONS:
            return True
    return False


def classify_pr_blockers(
    snapshot: PRSnapshot | None,
    phase: str,
    reason: str,
    required_check_names: set[str] | None | _ProbeDegraded = None,
) -> list[str]:
    """Return all blocker classes that apply to a PR (may be empty).

    A PR can be blocked by several classes simultaneously — e.g. a
    ``user_decision`` blocker AND failing required checks. The operator
    summary needs to surface each class independently, so a PR whose
    ``user_decision`` is resolved isn't reported as "no blockers" while
    its checks are still queued (the false-negative hstack#343 was
    filed to eliminate). Returns the classes in
    ``BLOCKER_CLASSES_ORDERED`` order.

    Inputs:
      - ``snapshot``: live PRSnapshot, or None if the snapshot fetch
        failed (the daemon-local "unreachable" case is treated as a
        ``daemon`` blocker — operator can't act on missing data).
      - ``phase``/``reason``: output of
        ``PRDaemon._classify_pr_status``.
      - ``required_check_names``: three states:
          * ``set[str]`` (possibly empty) — branch protection's
            required-check names. The ``checks`` class only fires
            for checks whose name is in this set. Empty set means
            "no required checks at all" → no checks blocker.
          * ``None`` — the caller has no list available (e.g. unit
            tests that don't care about required-vs-optional).
            Treats every check as required for backward
            compatibility. Used by tests/callers that aren't the
            cli status path.
          * ``PROBE_DEGRADED`` — the caller TRIED to fetch the
            list but the probe failed (gh missing, auth, parse
            error). The classifier SKIPS the checks branch
            entirely and the cli status path emits a separate
            DAEMON-LOCAL entry naming the degradation, so the
            checks-class footer doesn't carry false positives or
            false negatives for that PR. hstack#351 round-5
            MEDIUMs.
    """
    blockers: list[str] = []

    # 1. user_decision — explicit operator gate.
    if "user_decision" in reason:
        blockers.append(BLOCKER_USER_DECISION)

    # 2. review — GitHub reviewDecision is CHANGES_REQUESTED, OR an
    # agent-review FAIL is the latest review event. Conservative: we
    # use only ``review_decision`` (which GitHub computes from latest
    # human + bot reviews) here; agent-review FAIL detection from
    # comment bodies belongs to a separate signal not surfaced via
    # snapshot.review_decision.
    if snapshot is not None and snapshot.review_decision == "CHANGES_REQUESTED":
        blockers.append(BLOCKER_REVIEW)

    # 3. checks — required checks pending/failing. ``snapshot.checks``
    # is the normalized statusCheckRollup (CheckRun + StatusContext).
    # Skipped entirely when the caller signalled PROBE_DEGRADED: a
    # degraded probe means we can't tell which checks are required,
    # so any classification here would carry false positives or
    # false negatives. The cli status path emits a daemon-level
    # entry separately when the probe degrades. hstack#351 round-5.
    if snapshot is not None and not isinstance(
        required_check_names, _ProbeDegraded
    ):
        if _has_blocking_required_check(snapshot, required_check_names):
            blockers.append(BLOCKER_CHECKS)

    # 4. merge_state — DIRTY/CONFLICTING is the canonical blocked
    # mergeability state. BEHIND alone is not a blocker (the daemon
    # rebases as part of normal work) but a merge-state blocker
    # signals the daemon needs the operator's input on conflicts.
    if (
        snapshot is not None
        and snapshot.merge_state_status.upper() in _MERGE_STATE_BLOCKED
    ):
        blockers.append(BLOCKER_MERGE_STATE)

    # 5. daemon — daemon-local execution problem (budget exhaustion,
    # runtime integrity error, unreachable snapshot). These are not
    # operator-actionable directly; they signal the daemon needs
    # human intervention (manual reset, log review, etc.).
    if any(reason.startswith(token) for token in _DAEMON_BLOCKED_REASONS):
        blockers.append(BLOCKER_DAEMON)
    elif phase == "blocked" and reason.startswith("not_launchable"):
        blockers.append(BLOCKER_DAEMON)

    # Preserve the documented class ordering regardless of detection
    # order above (defensive: future edits can append in any order).
    blockers.sort(key=BLOCKER_CLASSES_ORDERED.index)
    return blockers
