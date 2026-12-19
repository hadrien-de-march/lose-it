"""Classify completion head telemetry without changing daemon state."""

from __future__ import annotations

from dataclasses import dataclass

from codex_own_pr.child import ChildOutcome
from codex_own_pr.snapshots import PRSnapshot


@dataclass(frozen=True)
class HeadDisposition:
    post_head_oid: str
    missing_final_head_for_user_decision: bool
    ambiguous_user_decision_after_head_change: bool
    superseded_by_head_change: bool


def _head_matches(outcome: ChildOutcome, post_snapshot: PRSnapshot | None) -> tuple[str, bool, bool, bool]:
    post_head_oid = post_snapshot.head_oid if post_snapshot is not None else ""
    launch_post_head_mismatch = (
        bool(outcome.launch_head_oid)
        and bool(post_head_oid)
        and outcome.launch_head_oid != post_head_oid
    )
    child_finished_on_post_head = (
        bool(outcome.final_local_head_oid)
        and bool(post_head_oid)
        and outcome.final_local_head_oid == post_head_oid
    )
    child_finished_on_different_head = (
        bool(outcome.final_local_head_oid)
        and bool(outcome.launch_head_oid)
        and outcome.final_local_head_oid != outcome.launch_head_oid
    )
    return post_head_oid, launch_post_head_mismatch, child_finished_on_post_head, child_finished_on_different_head


def _decision_ambiguity(
    outcome: ChildOutcome, post_snapshot: PRSnapshot | None, launch_post_head_mismatch: bool,
    explicit_supersession: bool, child_finished_on_different_head: bool,
) -> tuple[bool, bool]:
    missing_final_head_for_user_decision = (
        launch_post_head_mismatch
        and outcome.exit_code == 23
        and not outcome.final_local_head_oid
    )
    missing_post_snapshot_for_user_decision = (
        outcome.exit_code == 23
        and post_snapshot is None
        and (explicit_supersession or child_finished_on_different_head)
    )
    ambiguous_user_decision_after_head_change = (
        missing_final_head_for_user_decision
        or missing_post_snapshot_for_user_decision
    )
    return missing_final_head_for_user_decision, ambiguous_user_decision_after_head_change


def classify_head_change(outcome: ChildOutcome, post_snapshot: PRSnapshot | None) -> HeadDisposition:
    post_head_oid, launch_post_head_mismatch, child_finished_on_post_head, child_finished_on_different_head = (
        _head_matches(outcome, post_snapshot)
    )
    explicit_supersession = (
        bool(outcome.superseded_by_head_oid)
        or outcome.terminated_reason == "superseded_by_head_change"
    )
    missing_final_head_for_user_decision, ambiguous_user_decision_after_head_change = _decision_ambiguity(
        outcome, post_snapshot, launch_post_head_mismatch, explicit_supersession, child_finished_on_different_head,
    )
    # Finishing on the observed head attributes the exit to that head, even if launch was older.
    launch_post_mismatch_is_supersession = launch_post_head_mismatch and not child_finished_on_post_head
    superseded_by_head_change = (
        not ambiguous_user_decision_after_head_change
        and (
            (explicit_supersession and not child_finished_on_post_head)
            or launch_post_mismatch_is_supersession
        )
    )
    return HeadDisposition(
        post_head_oid, missing_final_head_for_user_decision,
        ambiguous_user_decision_after_head_change, superseded_by_head_change,
    )
