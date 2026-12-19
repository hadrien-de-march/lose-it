"""Current-head verdict and defer-comment classification for try-launch (split out of
_daemon_try_launch, which re-exports these names; #1489).
"""

from __future__ import annotations

import re

from codex_own_pr.state import (
    PRState,
)

# Canonical defer-comment first-line per orchestration mode. The
# recovery path (``pr-finish-deferred-merge.sh``) and
# ``detect_orchestration_mode``'s existing-defer-comment guard both
# key on these prefixes. The prefix STOPS before the target token so it
# matches BOTH the canonical issue form (``MEDIUMs deferred to issue #N``)
# and the legacy PR form (``MEDIUMs deferred to #N``) — the only safe way
# to keep recognizing an in-flight PR-form defer (backward-compatible) now
# that producers emit the issue form (A1b, hstack#1102). No other comment
# type begins with ``<SEV> deferred [(ultramerge) ]to `` so the shorter
# prefix stays unambiguous.
_DEFER_COMMENT_PREFIX_BY_MODE: dict[str, str] = {
    "medium-only": "MEDIUMs deferred to ",
    "high-ultramerge": "HIGHs deferred (ultramerge) to ",
    "mixed-ultramerge": "findings deferred (ultramerge) to ",
}


def _current_sha_ultramerge_defer_comment_present(
    *, snapshot_comments: list[dict[str, str]], head_oid: str
) -> bool:
    """Return True iff a current-SHA defer comment of ultramerge shape
    is present (``HIGHs deferred (ultramerge) to #...`` or
    ``findings deferred (ultramerge) to #...``).

    Used by :func:`_classify_current_sha_verdict_mode` as authoritative
    ground truth that ultramerge WAS active when a previous run posted
    the defer. The label probe (``_pr_has_ultramerge_label``) returns
    False on transient gh failure, indistinguishably from "label truly
    absent" — without this fallback, a transient gh outage on the
    recovery path mis-classifies a HIGH+ultramerge verdict as non-
    deferrable and falls through to ``launch_for_pr`` (parent-LLM on
    a deferred PR — the failure mode #790 exists to close). The defer
    comment itself is durable on-PR evidence; trust it. (hstack#790
    round-14+ HIGH).
    """
    if not head_oid:
        return False
    high_um_prefix = _DEFER_COMMENT_PREFIX_BY_MODE["high-ultramerge"]
    mixed_um_prefix = _DEFER_COMMENT_PREFIX_BY_MODE["mixed-ultramerge"]
    for comment in snapshot_comments:
        body = comment.get("body", "")
        if head_oid not in body:
            continue
        if body.startswith(high_um_prefix) or body.startswith(mixed_um_prefix):
            return True
    return False


def _classify_current_sha_verdict_mode(
    *,
    snapshot_comments: list[dict[str, str]],
    head_oid: str,
    has_ultramerge_label: bool,
) -> str | None:
    """Classify the LATEST ``## Agent Review`` verdict for ``head_oid``
    into the orchestration mode it implies — or ``None`` when the
    verdict is not auto-deferrable (or absent).

    The findings→mode logic is behaviorally identical to
    ``detect_orchestration_mode``'s, EXCEPT it ignores the
    existing-defer-comment guard: this helper answers "what mode does
    the verdict ITSELF imply", independent of whether a defer comment
    has already been posted. ``detect_orchestration_mode`` returns
    ``None`` once a defer comment exists (so the daemon doesn't
    re-dispatch), which is exactly why the recovery branch needs an
    INDEPENDENT re-derivation here.

    Parsing mirrors ``detect_orchestration_mode``'s ``_count`` — the
    ``### <SECTION> (<N>)`` headers. The LAST matching ``## Agent
    Review`` comment for the SHA wins (verdicts re-post per run).

    Ultramerge evidence: trust the ``has_ultramerge_label`` probe OR a
    current-SHA defer comment of ultramerge shape. The latter is
    durable on-PR ground truth posted by a previous run; trusting it
    closes the failure mode where a transient
    ``_pr_has_ultramerge_label`` gh outage re-classifies a deferred
    HIGH+ultramerge verdict as non-deferrable (hstack#790 round-14+
    HIGH).
    """
    if not head_oid:
        return None
    verdict_body = _latest_verdict_for_head(snapshot_comments, head_oid)
    if verdict_body is None:
        return None
    high, medium, low, design_conflict = (
        _verdict_section_count(verdict_body, section) for section in ("HIGH", "MEDIUM", "LOW", "DESIGN_CONFLICT")
    )
    if design_conflict > 0:
        return None
    # Effective ultramerge: trust the live label probe OR a durable
    # on-PR defer comment of ultramerge shape. The defer comment is
    # authoritative — only a previous run that confirmed the label
    # would have posted an ``ultramerge``-shape comment in the first
    # place. Without this fallback, a transient gh failure on the
    # label probe collapses ultramerge defers into non-deferrable
    # HIGH FAILs (the exact regression hstack#790 closes).
    effective_ultramerge = has_ultramerge_label or _current_sha_ultramerge_defer_comment_present(
        snapshot_comments=snapshot_comments, head_oid=head_oid
    )
    if high > 0 and effective_ultramerge:
        if medium > 0 or low > 0:
            return "mixed-ultramerge"
        return "high-ultramerge"
    if high > 0:  # HIGH without ultramerge — not auto-deferrable.
        return None
    # LOW alone is NOT deferrable (operator ruling 2026-09-18). ``low`` is
    # still counted above and still reported; what it no longer does is
    # manufacture a tracker and a merge gate. own_pr_review_state.classify
    # routes the same head to ``clean_pass``, and two classifiers that
    # disagree about one head is the defect this closes.
    if medium > 0:
        return "medium-only"
    return None


def _latest_verdict_for_head(snapshot_comments: list[dict[str, str]], head_oid: str) -> str | None:
    """The LAST ``## Agent Review`` comment naming ``head_oid`` (verdicts re-post per run)."""
    verdict_body: str | None = None
    for comment in snapshot_comments:
        body = comment.get("body", "")
        if body.startswith("## Agent Review") and head_oid in body:
            verdict_body = body
    return verdict_body


def _verdict_section_count(verdict_body: str, section: str) -> int:
    m = re.search(rf"^### {section} \((\d+)\)", verdict_body or "", re.MULTILINE)
    return int(m.group(1)) if m else 0


def _recovery_defer_comment_matches_current_verdict(
    *,
    snapshot_comments: list[dict[str, str]],
    head_oid: str,
    has_ultramerge_label: bool,
) -> bool:
    """Return True iff a current-SHA defer comment of the EXACT shape
    the current-SHA verdict implies is present in the snapshot.

    This is the #790-round-14 redesign (user-approved option A on the
    Step-Back escalation): it replaces the
    ``_current_sha_defer_comment_exists`` + (now-deleted)
    ``_latest_current_sha_verdict_is_blocking`` pair with ONE
    verdict-consistent check.

    Why the pair was wrong: ``_current_sha_defer_comment_exists``
    returned True for ANY of the three defer-comment shapes, and the
    recovery branch then tried to bolt verdict-awareness on with a
    second boolean. That left the genuine signal —
    *defer-comment-type ↔ current-verdict-classification consistency*
    — unrepresented, so each review round patched one cell of
    ``{verdict findings} × {which defer shape exists} × {ultramerge}``
    and a new cell surfaced next round (rounds 11/12/13 flip-flop).

    The fix: re-derive the mode the CURRENT verdict implies
    (``_classify_current_sha_verdict_mode``), look up the ONE
    canonical defer-comment first-line for that mode, and require a
    current-SHA defer comment of *exactly that shape*. A stale
    ``MEDIUMs deferred`` comment can no longer authorize recovery for
    a HIGH+ultramerge verdict, and vice versa; a non-deferrable
    verdict (DESIGN_CONFLICT, HIGH-no-ultramerge) classifies to
    ``None`` → no valid shape → recovery never fires.

    Operates on already-fetched ``snapshot_comments`` (never a fresh
    ``gh pr view`` — a transient probe failure would fail-open and
    spawn the LLM on a deferred PR). hstack#780 round-3 / #790
    round-5 + round-14.
    """
    if not head_oid:
        return False
    mode = _classify_current_sha_verdict_mode(
        snapshot_comments=snapshot_comments,
        head_oid=head_oid,
        has_ultramerge_label=has_ultramerge_label,
    )
    if mode is None:
        return False
    required_prefix = _DEFER_COMMENT_PREFIX_BY_MODE[mode]
    for comment in snapshot_comments:
        body = comment.get("body", "")
        if not body:
            continue
        if body.startswith(required_prefix) and head_oid in body:
            return True
    return False


def _preserve_synthetic_anchor_for_launch_head(
    state: PRState, launch_head_oid: str
) -> bool:
    """Return true only when the synthetic anchor belongs to this launch head."""
    return (
        bool(launch_head_oid)
        and state.blocked_head_oid == launch_head_oid
        and state.blocked_on_user_decision
        and state.blocked_comment_anchor_is_synthetic
        and bool(state.blocked_comment_published_at)
    )


def _advance_floor_to_pre_run_escalation(
    state: PRState, pre_run_escalation_comment_published_at: str
) -> None:
    """Record visible pre-run escalations as the completion floor."""
    if pre_run_escalation_comment_published_at and (
        not state.blocked_comment_floor_published_at
        or pre_run_escalation_comment_published_at
        > state.blocked_comment_floor_published_at
    ):
        state.blocked_comment_floor_published_at = (
            pre_run_escalation_comment_published_at
        )


def _infra_gate_state_signature(state: PRState) -> tuple[object, ...]:
    return (
        state.ci_infra_retry_count,
        state.ci_infra_cap_comment_posted,
        state.blocked_on_user_decision,
        state.blocked_comment_published_at,
        state.blocked_comment_floor_published_at,
        state.blocked_comment_anchor_is_synthetic,
        state.blocked_comment_summary,
        state.blocked_head_oid,
    )
