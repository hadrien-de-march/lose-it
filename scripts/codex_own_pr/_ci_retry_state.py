"""Infra-retry caps, counters and failed-run id extraction for CI failure classification (split out of
_ci_failure_classify, which re-exports these names; #1489).
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from codex_own_pr.snapshots import (
    PRSnapshot,
)
from codex_own_pr.state import PRState

if TYPE_CHECKING:
    pass


_DEFAULT_INFRA_RETRY_CAP = 5


# hstack#1251 OPTION A: a ``cancelled_no_failure`` run (cancelled, no genuine
# failure) is re-runnable infra regardless of wall-time, but gets a TIGHT
# dedicated cap so a real workflow TIMEOUT (a hung test that keeps cancelling)
# escalates to a human after a couple of re-runs instead of burning the full
# 5x infra budget. A concurrency supersede passes on the first re-run; a real
# timeout recurs and, at this cap, falls through to the CODE/escalate path.
_DEFAULT_CANCEL_RERUN_CAP = 2


# The classifier signal that selects the dedicated cancel cap above.
_CANCEL_RERUN_SIGNAL = "cancelled_no_failure"


_DETAILS_URL_RUN_RE = re.compile(r"/actions/runs/(\d+)/")


# Mirror of the bash daemon's failure-conclusion set (lowercased here
# because snapshots normalize to upper but we lower-case before
# comparing).
_FAILURE_TERMINALS: frozenset[str] = frozenset({
    "failure",
    "error",
    "timed_out",
    "cancelled",
    "action_required",
    "startup_failure",
    "stale",
})


# Mirror of the bash daemon's pre-review excluded check names so the
# Agent PR Review's OWN failure conclusion doesn't qualify as a
# pre-review failure (which it isn't by definition).
_EXCLUDED_CHECK_NAMES: frozenset[str] = frozenset({
    "Agent PR Review",
    "agent-review",
    "CI gate",
})


_INFRA_CAP_HEADLINE = "infra-class CI retry cap exhausted"


# Callback the daemon supplies so this module can emit a
# ``ci_classification`` registry event without depending on the
# Registry instance directly (the codex daemon owns the connection
# lifecycle).
RegistryEmitCallable = Callable[..., None]


def _clear_ci_infra_retry_state(
    state: PRState, *, clear_user_decision_block: bool = True
) -> None:
    state.ci_infra_retry_count = 0
    # hstack#1251 OPTION A: the dedicated cancel-rerun budget resets on the same
    # leave-the-infra-state trigger as the infra budget.
    state.ci_cancel_rerun_count = 0
    state.ci_infra_cap_comment_posted = False
    state.ci_infra_reran_run_id = 0
    state.ci_infra_reran_run_attempt = 0
    state.ci_infra_reran_at = ""
    if clear_user_decision_block and (
        state.blocked_on_user_decision
        and _INFRA_CAP_HEADLINE in state.blocked_comment_summary
    ):
        state.blocked_on_user_decision = False
        state.blocked_comment_published_at = ""
        state.blocked_comment_floor_published_at = ""
        state.blocked_comment_anchor_is_synthetic = False
        state.blocked_comment_summary = ""
        state.blocked_head_oid = ""


def _infra_retry_cap_from_env() -> int:
    raw = os.environ.get("HSTACK_DAEMON_INFRA_RETRY_CAP", "").strip()
    if not raw:
        return _DEFAULT_INFRA_RETRY_CAP
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_INFRA_RETRY_CAP
    if value < 1:
        return _DEFAULT_INFRA_RETRY_CAP
    return value


def _cancel_rerun_cap_from_env() -> int:
    raw = os.environ.get("HSTACK_DAEMON_CANCEL_RERUN_CAP", "").strip()
    if not raw:
        return _DEFAULT_CANCEL_RERUN_CAP
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_CANCEL_RERUN_CAP
    if value < 1:
        return _DEFAULT_CANCEL_RERUN_CAP
    return value


def _effective_retry_cap(matched_signal: str | None, cap: int | None) -> int:
    """Select the retry cap for this classification.

    An explicit ``cap`` (tests) wins. Otherwise a ``cancelled_no_failure`` run
    gets the dedicated low cancel cap (hstack#1251 OPTION A); every other infra
    signal gets the standard infra cap.
    """
    if cap is not None:
        return cap
    if matched_signal == _CANCEL_RERUN_SIGNAL:
        return _cancel_rerun_cap_from_env()
    return _infra_retry_cap_from_env()


def _retry_count(state: PRState, is_cancel: bool) -> int:
    """The active rerun counter — the dedicated cancel budget for a
    ``cancelled_no_failure`` run (hstack#1251 OPTION A), else the infra budget."""
    return state.ci_cancel_rerun_count if is_cancel else state.ci_infra_retry_count


def _bump_retry_count(state: PRState, is_cancel: bool) -> None:
    """Increment whichever rerun counter applies to this classification."""
    if is_cancel:
        state.ci_cancel_rerun_count += 1
    else:
        state.ci_infra_retry_count += 1


def _extract_failed_run_id(snapshot: PRSnapshot) -> int | None:
    """Return the first failing-check's GHA run-id from the snapshot.

    Walks ``snapshot.checks`` (which Phase 3d preserves ``detailsUrl``
    on, see ``snapshots._parse_checks``). Returns None if no failing
    check has a parseable ``detailsUrl``.

    Mirrors the bash daemon's ``_extract_failed_run_id`` — both daemons
    pick the FIRST failing run-id they find; multiple failing jobs
    inside the SAME run share that run-id, so re-running it covers
    everything.
    """
    for check in snapshot.checks:
        if not isinstance(check, dict):
            continue
        name = str(check.get("name") or "")
        if name in _EXCLUDED_CHECK_NAMES:
            continue
        conclusion = str(check.get("conclusion") or "").lower()
        if conclusion not in _FAILURE_TERMINALS:
            continue
        details_url = str(
            check.get("detailsUrl")
            or check.get("details_url")
            or ""
        )
        if not details_url:
            continue
        match = _DETAILS_URL_RUN_RE.search(details_url)
        if match is not None:
            return int(match.group(1))
    return None


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )
