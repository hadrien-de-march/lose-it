"""The MEDIUM-only route of ``own_pr_review_state.py``: defer, re-stamp, or fix in the parent.

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
:data:`_MAX_DEFERRAL_ROUNDS`.
"""

from __future__ import annotations

from _own_pr_review_state_bound import UNMANIFESTED_DEFER_ROUND, bounded_block
from _own_pr_review_state_ci_probe import CiProbes
from _own_pr_review_state_ci_route import ci_red_route
from _own_pr_review_state_deferral import _restamp_instruction
from _own_pr_review_state_facts import FindingsComparison, ReviewFacts, deferral_names_current_head
from _own_pr_review_state_fingerprint import _moved_findings
from _own_pr_review_state_followup import MAX_FOLLOWUP_DEPTH, ROUND_UNKNOWN, TRACKER_UNMANIFESTED, explain
from _own_pr_review_state_parse import JsonObject

#: How many deferral ROUNDS one parent may take before the MEDIUMs are fixed in
#: the parent instead of deferred again.
#:
#: OPERATOR RULING 2026-09-08: a repeat medium-only deferral is handled WITHOUT
#: the operator. Rounds 1 and 2 RE-STAMP the tracker the first round opened —
#: its ``**Source SHA:**`` moves to the new head and this round's findings are
#: APPENDED under their own ``## Round`` section — and merge. The third repeat
#: stops deferring and fixes the MEDIUMs in the parent in one batched push.
#: Neither path escalates: the ``USER DECISION REQUIRED`` route this classifier
#: used to prescribe on a medium-only verdict is RETIRED, and the string is
#: deliberately absent from every medium-only rationale below (a contract test
#: pins that). ``design_conflict`` keeps it — that verdict is operator-level by
#: its own declaration and is not a medium-only path.
_MAX_DEFERRAL_ROUNDS = 3


def medium_only_result(
    facts: ReviewFacts,
    counts: JsonObject,
    pr_data: JsonObject,
    *,
    medium_blocks_merge: bool,
    ci_red_cause: str | None,
    probes: CiProbes,
) -> JsonObject:
    """The state for HIGH=0, DESIGN_CONFLICT=0, MEDIUM>=1."""
    if facts.is_followup:
        # hstack#4702 (OPERATOR RULING 2026-11-23): a follow-up defers its NEW
        # MEDIUMs like any parent, unless a safeguard refuses: an ungraded or
        # unresolved original, grades of another inventory than the current
        # trackers', or a chain at depth >= 2 (or of unknown depth). hstack#4891
        # (DECIDED 2026-11-25): from review round 3 an unmanifested tracker no
        # longer refuses on its own. Operator 2026-11-26 (hstack#4959): from
        # the same round depth >= 2 no longer refuses either; unknown still does.
        block = bounded_block(facts.originals, facts.followup, facts.review_round)
        if block is not None:
            return _followup_fix_in_place_result(facts, counts, block)
    if facts.scan.prior_round >= _MAX_DEFERRAL_ROUNDS:
        # OPERATOR RULING 2026-09-08. The round counter is a BUDGET, not a
        # tripwire that hands the parent to a human: rounds 1 and 2
        # re-stamp, and the third repeat stops deferring. Returning a state
        # of its own (rather than a ``medium_only_defer`` whose rationale
        # says the opposite) is what lets the callers route it — the
        # pre-push medium gate keys on ``medium_only_defer`` and so stops
        # blocking the in-parent fix by construction, without an escalation
        # comment to unlock it.
        return _fix_in_parent_result(facts, counts)
    # hstack#5011: the bound flags record which bound LET a follow-up defer, so
    # only the deferring path carries them, never the budget's fix-in-parent.
    counts = {**counts, **_round_bounds(facts)}
    restamp = _restamp_instruction(
        list(facts.scan.restamp_issues), defer_round=facts.scan.prior_round, head_sha=facts.head_sha
    )
    instruction, whack_a_mole = _deferral_instruction(facts, restamp)
    policy_clause = _policy_clause(medium_blocks_merge)
    lead = _lead(instruction, facts)
    # hstack#1683: every instruction above ends in a merge, and the
    # tests-green gate refuses a red head whatever the deferral says. The
    # route names the one push (or rerun) that repairs it, by WHERE the red
    # lives, so "defer and merge" is never the whole answer on a red head.
    ci_route = ci_red_route(pr_data, ci_red_cause, probes)
    return {
        "state": "medium_only_defer",
        "rationale": (lead + policy_clause + whack_a_mole + ci_route["note"]),
        **counts,
        **ci_route["fields"],
    }


def _round_bounds(facts: ReviewFacts) -> JsonObject:
    """Which round bound let this follow-up defer, for the audit.

    ``followup_unmanifested_bound``: hstack#4891 set its unmanifested tracker
    aside. ``followup_depth_bound``: it sits at depth >= 2, which refuses only
    before review round 3 (operator 2026-11-26). Empty for a parent, which no
    round bound applies to.
    """
    if not facts.is_followup:
        return {}
    depth = facts.followup.depth
    return {
        "followup_unmanifested_bound": facts.followup.block(facts.originals) == TRACKER_UNMANIFESTED,
        "followup_depth_bound": depth is not None and depth >= MAX_FOLLOWUP_DEPTH,
    }


def _followup_fix_in_place_result(facts: ReviewFacts, counts: JsonObject, block: str) -> JsonObject:
    return {
        "state": "medium_only_fix_in_parent",
        "rationale": (
            f"MEDIUM={facts.medium} LOW={facts.low} on deferral follow-up PR HEAD "
            f"{facts.head_sha[:12]} (review round {_round_label(facts)}) — {explain(block)}. Fix every "
            "MEDIUM in this PR in ONE batched push; no deferral, no escalation"
            + _block_note(facts, block)
        ),
        **counts,
        "followup_deferral_block": block,
    }


def _round_label(facts: ReviewFacts) -> str:
    return "unknown" if facts.review_round is None else str(facts.review_round)


def _block_note(facts: ReviewFacts, block: str) -> str:
    """The sentence end: the round bound for an unmanifested tracker, what stopped an unprovable round."""
    if block == TRACKER_UNMANIFESTED:
        return (
            f" (from review round {UNMANIFESTED_DEFER_ROUND} an unmanifested tracker alone no longer "
            "refuses the deferral, hstack#4891)."
        )
    if block == ROUND_UNKNOWN:
        return f" ({facts.review_round_unprovable}; hstack#4915)."
    return "."


def _fix_in_parent_result(facts: ReviewFacts, counts: JsonObject) -> JsonObject:
    restamp_issues = facts.scan.restamp_issues
    return {
        "state": "medium_only_fix_in_parent",
        "rationale": (
            f"MEDIUM={facts.medium} LOW={facts.low} on HEAD {facts.head_sha[:12]} with "
            f"defer_round={facts.scan.prior_round} "
            f"(>= {_MAX_DEFERRAL_ROUNDS}) — three deferral rounds on "
            "one parent — fix the MEDIUMs in the parent in ONE batched "
            "push; no further deferral, no escalation. Batch every "
            "outstanding MEDIUM into a SINGLE push (one more review "
            "round, not one per finding). Leave the existing tracker"
            + (
                f" (#{restamp_issues[-1]})"
                if restamp_issues
                else ""
            )
            + " open and close it from the fix."
        ),
        **counts,
    }


def _deferral_instruction(facts: ReviewFacts, restamp: str) -> tuple[str, str]:
    """``(instruction, clause)``: which of the FOUR instructions this state carries, and why.

    A STALE deferral and a REPEAT deferral are different defects with
    opposite actions, and the rationale is the only surface a bare-CLI
    reader sees — so it must route on the same signal the JSON exposes.
    Staleness is checked FIRST because a stale cross-link is almost always
    ALSO a prior-round one (it was built for an earlier head), so testing
    ``prior_deferral_count`` first sent every re-stamp case to the
    escalate-and-stop branch. That is precisely backwards: the findings
    did not oscillate, the pointer went stale, and the fix is to re-stamp
    and merge — see ``own-pr.md`` "Stale deferral, not a repeat one"
    (review round 5 HIGH on #1585).

    Round 26 made the instruction a boolean, which could say "defer and merge"
    or "merge as is" but had no way to say "do neither" -- so the two branches
    that STOP and escalate kept the defer-and-merge lead and each emitted a
    paragraph instructing the operator to defer, to merge, AND to stop
    (review round 27 on #1585). The clause and the lead are now derived
    from one value, so a branch cannot set one and forget the other.

    ``stop_and_escalate`` is GONE (operator ruling 2026-09-08): every
    branch that used to hand a medium-only parent to the operator now
    says ``restamp_and_merge`` instead. The three-value shape is what
    round 27 established and it still holds; only the third value changed
    from "do neither" to "re-stamp the tracker you already have".
    """
    comparison = facts.comparison
    prior_deferral_count = facts.scan.prior_round
    if deferral_names_current_head(facts.scan) and prior_deferral_count == 0:
        # hstack#5542: the first-round cross-link for THIS head is already
        # posted, so "defer ... then merge" names work already done. A REPEAT
        # round keeps its re-stamp instruction: the cross-link alone does not
        # show the prior tracker was re-stamped (its body is not read here).
        return "already_deferred_merge", " The deferral cross-link already names this head."
    if facts.deferral_stale_blocks_merge and comparison.changed:
        # Stale AND the findings MOVED. Before the 2026-09-08 ruling this
        # was the one shape that refused to re-stamp — re-stamping was read
        # as discharging a brake on findings nobody deferred. The APPEND is
        # what dissolves that objection: this round's findings go under
        # their own ``## Round`` heading rather than overwriting the
        # previous round's, so the record of what each round deferred
        # survives the re-stamp and nothing is discharged silently.
        return "restamp_and_merge", _moved_findings_clause(comparison, restamp)
    if facts.deferral_stale_blocks_merge:
        return "restamp_and_merge", _stale_pointer_clause(comparison.comparable, restamp)
    if (
        prior_deferral_count > 0
        and facts.scan.present > 0
        and not facts.scan.latest_names_current_head
        and not facts.deferral_stale_blocks_merge
        and comparison.comparable
        and not comparison.changed
    ):
        # A stale pointer on a cross-link that BLOCKS NOTHING, over findings
        # measured to be unchanged. Nothing is being deferred again, so
        # there is no repeat to escalate; the branch below fired on
        # ``prior_deferral_count`` alone and told the operator to STOP over
        # a comment that requires no action (review round 21 on #1585).
        #
        # Deliberately NOT guarded on ``medium_blocks_merge`` alone: a
        # genuine SECOND defer is the whack-a-mole shape whether or not
        # MEDIUM blocks, which is what
        # ``test_prior_deferral_marks_whack_a_mole_round`` pins.
        # The LEAD sentence has to change too, not just this clause. It
        # opens by telling the operator to file a deferral and cross-link,
        # so appending "No action" here produced a rationale that said both
        # at once, and a bare-CLI consumer got contradictory instructions
        # (review round 26 on #1585).
        return "merge_as_is", _nonblocking_stale_clause(prior_deferral_count)
    if prior_deferral_count > 0:
        # OPERATOR RULING 2026-09-08: this branch used to STOP and escalate
        # (QTP #1636: one defer after another on the same parent). A repeat medium-only
        # deferral is now handled WITHOUT the operator — the round is
        # recorded on the tracker the first round opened and the parent
        # merges. The BUDGET is what replaces the escalation: at
        # ``defer_round >= _MAX_DEFERRAL_ROUNDS`` the state above stops
        # deferring altogether and fixes the MEDIUMs in the parent.
        return "restamp_and_merge", _repeat_round_clause(prior_deferral_count, restamp)
    return "defer_and_merge", " Clean first-round deferral (the designed path; do NOT escalate)."


def _moved_findings_clause(comparison: FindingsComparison, restamp: str) -> str:
    return (
        " deferral_stale_blocks_merge=true, and the LATEST eligible "
        "cross-link deferred DIFFERENT findings than this head carries "
        f"({_moved_findings(comparison.deferred_fingerprints, comparison.current_fingerprints)}) "
        "— so this is not merely a stale pointer: the findings moved "
        "between rounds, which makes it a REPEAT medium-only deferral. "
        + restamp
        + " The APPEND is load-bearing here: keep the previous round's "
        "findings in place under their own `## Round` heading so the "
        "moved findings stay on the record. Do NOT escalate — operator "
        "escalation on a medium-only verdict is RETIRED (ruling "
        "2026-09-08)."
    )


def _stale_pointer_clause(deferred_findings_comparable: bool, restamp: str) -> str:
    return (
        " deferral_stale_blocks_merge=true — the LATEST eligible "
        "cross-link does not name this head, so the merge gate refuses "
        "silently. "
        + restamp
        + " This is NOT a repeat-deferral brake and MUST NOT be escalated — "
        + (
            "the findings did not oscillate, the pointer went stale."
            if deferred_findings_comparable
            else "the cross-link carries no parseable finding, so whether "
            "the findings moved could NOT be determined; re-stamping is "
            "the fallback for an unreadable artifact, not a verdict that "
            "they are unchanged. Check the tracker body by hand before "
            "merging."
        )
    )


def _nonblocking_stale_clause(prior_deferral_count: int) -> str:
    return (
        " prior_deferral_present=true (defer_round="
        f"{prior_deferral_count}), but the cross-link is stale on a "
        "NON-blocking deferral and the findings are measurably unchanged "
        "— the pointer went stale, nothing is being deferred again. No "
        "action, and do NOT escalate."
    )


def _repeat_round_clause(prior_deferral_count: int, restamp: str) -> str:
    return (
        " prior_deferral_present=true (defer_round="
        f"{prior_deferral_count}) — a REPEAT medium-only defer on this "
        "parent, which is handled WITHOUT the operator. "
        + restamp
        + " Do NOT file a second tracker and do NOT escalate. Round "
        f"{_MAX_DEFERRAL_ROUNDS} is the budget: at "
        f"defer_round={_MAX_DEFERRAL_ROUNDS} the state becomes "
        "medium_only_fix_in_parent and the MEDIUMs are fixed in the "
        "parent in ONE batched push instead."
    )


def _policy_clause(medium_blocks_merge: bool) -> str:
    """How strictly the cross-link is enforced downstream.

    The base-owned policy does not change the ROUTE, only how strictly the
    cross-link is enforced downstream — name it so the operator knows
    whether a malformed deferral merely wastes a round or hard-blocks.
    """
    if not medium_blocks_merge:
        return (
            " review.medium_blocks_merge=false: MEDIUM is advisory "
            "(hstack#1301), so the cross-link is bookkeeping and never blocks."
        )
    # MEDIUM>0 is guaranteed here: the only caller is the route guard
    # ``if medium > 0:``. A LOW-only verdict never reaches this
    # function at all — it returns ``clean_pass`` from the
    # ``if low > 0:`` branch — so there is no third case to
    # distinguish and no ``medium > 0`` re-test to perform.
    return (
        " review.medium_blocks_merge=true: the deferral is MANDATORY and "
        "is validated by the merge gate (deferred-medium label + "
        "**Source SHA:** matching THIS head — no owner/auto-fixer "
        "required), so a missing, stale, or malformed cross-link blocks "
        "the parent."
    )


def _lead(instruction: str, facts: ReviewFacts) -> str:
    """ONE instruction, never two.

    The branches of :func:`_deferral_instruction` can conclude that nothing
    needs deferring at all, and a lead that always says "defer" contradicted
    them in the same paragraph.
    """
    findings = f"MEDIUM={facts.medium} LOW={facts.low} on HEAD {facts.head_sha[:12]}"
    if instruction == "already_deferred_merge":
        return f"{findings} — already deferred for this head: merge."
    if instruction == "merge_as_is":
        return (
            f"{findings} — an existing "
            "cross-link already covers these findings, so do NOT file another "
            "deferral and do NOT push another fix to the parent: merge it."
        )
    if instruction == "restamp_and_merge":
        # The default lead's "defer via a deferred-medium tracking issue"
        # is the one thing this shape must NOT do: a tracker already exists,
        # and filing a second one on the same parent is what the
        # tracking-issue idempotency gate (own-pr.md) forbids. The merge half of the
        # default lead DOES survive — the parent still merges, after the
        # re-stamp named below.
        return (
            f"{findings} — a deferral "
            "already exists on this parent: do NOT file a second tracker and "
            "do NOT push another fix to the parent; re-stamp the tracker you "
            "have to this head, then merge (steps below)."
        )
    return (
        f"{findings} — defer via "
        "a deferred-medium tracking issue + cross-link comment, then merge the "
        "parent (do NOT push another fix to the parent). For a "
        "parent-own-code finding (cited file:line inside git diff "
        "origin/main...HEAD) the issue-based path still works: merge "
        "parent FIRST, the real-fix PR is produced off post-merge main."
    )
