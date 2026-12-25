"""The decision core of ``own_pr_review_state.py``: verdict -> one state.

Split out of ``own_pr_review_state.py`` (hstack#1489), whose public
``classify`` validates ``ci_red_cause``, resolves the follow-up identity and
the CI probes, and then calls :func:`classify` here. Review facts live in
``_own_pr_review_state_facts.py``, the MEDIUM-only route in
``_own_pr_review_state_medium.py``.
"""

from __future__ import annotations

from _own_pr_review_state_bound import read_review_round
from _own_pr_review_state_ci_probe import CiProbes
from _own_pr_review_state_dirty import DIRTY_STATE, dirty_result, name_unknown_mergeability
from _own_pr_review_state_facts import ReviewFacts, counts_payload, review_facts
from _own_pr_review_state_followup import (
    ORIGINALS_STALE,
    UNRESOLVED_ORIGINAL,
    FollowupContext,
    explain,
    inventory_stale,
)
from _own_pr_review_state_locate import (
    _latest_review_and_anchor_at_head,
    _latest_review_any_sha,
    trusted_publications,
)
from _own_pr_review_state_medium import medium_only_result
from _own_pr_review_state_parse import JsonObject, _review_counts, _verdict_label
from _own_pr_review_state_round_cap import DEFAULT_ROUND_CAP, apply_round_cap, round_cap_operators

# ``medium_findings`` is deliberately absent: the strict early-return that was
# its ONLY producer is gone (see :func:`classify`), so advertising it here would
# name a state the classifier can never return and invite callers to branch on
# something unreachable. A MEDIUM-only verdict is ``medium_only_defer`` under
# BOTH policies now, matching the merge gate. ``medium_only_in_followup`` is
# RETIRED (hstack#4702): a follow-up's MEDIUM-only verdict routes like a parent's.
# ``escalate_round_cap`` is DECIDED on hstack#4783 part (c): ``_own_pr_review_state_round_cap``.
# ``dirty_no_runs`` (a head conflicting with its base, on which GitHub runs nothing) is checked FIRST:
# ``_own_pr_review_state_dirty``.
ALL_STATES: tuple[str, ...] = (
    DIRTY_STATE,
    "no_review",
    "high_findings",
    "design_conflict",
    "medium_only_defer",
    "medium_only_fix_in_parent",
    "test_only_high_defer",  # _own_pr_review_state_test_high_route
    "escalate_round_cap",
    "clean_pass",
)


def classify(
    pr_data: JsonObject,
    *,
    is_followup: bool,
    followup: FollowupContext = FollowupContext(),
    medium_blocks_merge: bool,
    fix_mediums_with_high: bool = True,
    ci_red_cause: str | None,
    probes: CiProbes,
    round_cap: int = DEFAULT_ROUND_CAP, round_cap_operator_logins: frozenset[str] = frozenset(),
) -> JsonObject:
    """Pure classification on already-fetched PR data.

    A head GitHub reports conflicting with its base is ``dirty_no_runs`` before any verdict is read
    (``_own_pr_review_state_dirty``); an ``UNKNOWN`` mergeability is named in the rationale of the verdict route.

    Keeping classification pure makes the test suite hermetic — tests pass
    a synthetic ``pr_data`` dict and assert the routing rather than mocking
    ``gh``. The CLI layer in ``main`` is the only piece that touches
    the network.

    ``medium_blocks_merge`` does NOT change the route. A MEDIUM-only verdict
    (HIGH=0, DESIGN_CONFLICT=0) classifies as ``medium_only_defer`` under BOTH
    policies, matching the merge gate: strict means "MEDIUM blocks UNLESS a
    VALIDATED medium-only deferral discharges it", so the deferral is exactly
    what the automation must produce. It previously early-returned
    ``medium_findings`` under strict, which meant no automation ever built the
    cross-link the gate honours (the gate waited for a state the classifier
    could not emit) and consumers resolving the strict default were pushed onto
    the in-parent MEDIUM treadmill. The flag now only sharpens the RATIONALE:
    under strict the cross-link is mandatory and gate-validated; under the
    advisory opt-out (#1301/#1302) it is non-blocking bookkeeping. LOW stays
    informational under either setting.

    ``fix_mediums_with_high`` (``review.fix_mediums_with_high``, hstack#4295)
    only shapes the ``high_findings`` state: with it on, a head carrying a HIGH
    AND MEDIUM findings lists the MEDIUMs as in-parent fixes for the same one
    batched push and offers no deferral route. A MEDIUM-only verdict is unchanged.

    ``round_cap`` (``review.round_cap``, read from the base by the caller) turns
    one more fix round past that review round into ``escalate_round_cap``
    (DECIDED on hstack#4783, part c; ``_own_pr_review_state_round_cap``). Only a
    ``DECIDED:`` from the repository owner (the PR ``url``) or a login in
    ``round_cap_operator_logins`` (``review.round_cap_operator_logins``) clears it.

    ``ci_red_cause`` (one of ``CI_RED_CAUSES``, hstack#1683) says where a
    red the tests-green gate refuses lives. It only shapes the
    ``medium_only_defer`` route (see ``ci_red_route``); the public
    ``classify`` has already refused an unknown value with ``ValueError``.
    """
    dirty = dirty_result(pr_data, is_followup=is_followup)
    if dirty is not None:
        return dirty
    return name_unknown_mergeability(_classify_verdict(
        pr_data, is_followup=is_followup, followup=followup, medium_blocks_merge=medium_blocks_merge,
        fix_mediums_with_high=fix_mediums_with_high, ci_red_cause=ci_red_cause, probes=probes,
        round_cap=round_cap, round_cap_operator_logins=round_cap_operator_logins), pr_data)


def _classify_verdict(pr_data: JsonObject, *, is_followup: bool, followup: FollowupContext, medium_blocks_merge: bool,
                      fix_mediums_with_high: bool, ci_red_cause: str | None, probes: CiProbes, round_cap: int,
                      round_cap_operator_logins: frozenset[str]) -> JsonObject:
    """:func:`classify` on a head that does not conflict with its base: the verdict route."""
    head_sha = str(pr_data.get("headRefOid") or "")
    comments: list[JsonObject] = [c for c in (pr_data.get("comments") or []) if isinstance(c, dict)]
    # Comments AND submitted PR reviews, trusted authors only -- the ONE
    # source any tool acting on this verdict reads too (``trusted_publications``).
    publications = trusted_publications(pr_data)

    if not head_sha:
        return _no_head_result(is_followup)
    # Read before the current-head verdict is selected, so a trusted verdict that does not read surfaces on every
    # path, ``no_review`` included (hstack#5256).
    round_reading = read_review_round(publications, head_sha)

    review_at_head = _latest_review_and_anchor_at_head(publications, head_sha)
    if review_at_head is None:
        return _report_unknown_round(_no_review_result(publications, head_sha, is_followup), round_reading.unprovable)
    # The anchor is a provable LOWER BOUND on the merge gate's deferral anchor,
    # not a reproduction of it (``_latest_review_and_anchor_at_head``).
    # Under-shooting keeps the eligible cross-link set a superset of the
    # gate's, which is what makes
    # ``deferral_stale=true`` a proof of refusal rather than a guess.
    body, deferral_anchor = review_at_head
    facts = review_facts(body, comments, head_sha, deferral_anchor, is_followup=is_followup,
                         medium_blocks_merge=medium_blocks_merge, followup=followup, review_round=round_reading)
    result = _route(facts, pr_data, medium_blocks_merge=medium_blocks_merge,
                    fix_mediums_with_high=fix_mediums_with_high, ci_red_cause=ci_red_cause, probes=probes)
    result = apply_round_cap(result, round_no=round_reading.number, publications=publications, comments=comments,
                             head_sha=head_sha, cap=round_cap,
                             operators=round_cap_operators(pr_data, round_cap_operator_logins))
    return _report_unknown_round(result, round_reading.unprovable)


def _report_unknown_round(result: JsonObject, cause: str) -> JsonObject:
    """*result*, naming in its rationale and its ``--json`` what made the review round unprovable (hstack#5256).

    The ``round_unknown`` refusal already names the cause in its rationale, so it is not repeated there.
    """
    if not cause:
        return result
    rationale = str(result["rationale"])
    if cause not in rationale:
        rationale = f"{rationale.rstrip('.')}. Review round unknown: {cause}"
    return {**result, "rationale": rationale, "review_round": None, "review_round_unprovable": cause}


def _no_head_result(is_followup: bool) -> JsonObject:
    return {
        "state": "no_review",
        "rationale": "PR has no headRefOid — cannot classify",
        "is_followup": is_followup,
    }


def _no_review_result(publications: list[JsonObject], head_sha: str, is_followup: bool) -> JsonObject:
    """``no_review``: never reviewed at all, or the latest verdict is on an OLDER head."""
    # Distinguish "never reviewed" from "STALE verdict": a latest verdict on
    # an OLDER head reads as settled even though the head advanced and a
    # re-review is pending (the misleading old-PASS case). Surface it loudly
    # in the rationale (bare stderr + JSON) and expose the structured
    # mismatch in --json for callers (own-pr loop / dashboard), mirroring the
    # --json-only prior_deferral_present signal (hstack#1141).
    stale = _latest_review_any_sha(publications)
    if stale is not None and stale[1] != head_sha:
        return _stale_verdict_result(stale, head_sha, is_followup)
    return {
        "state": "no_review",
        "rationale": (
            f"No ## Agent Review comment at HEAD {head_sha[:12]}"
        ),
        "is_followup": is_followup,
    }


def _stale_verdict_result(stale: tuple[str, str, str], head_sha: str, is_followup: bool) -> JsonObject:
    stale_body, stale_sha, stale_created = stale
    stale_label = _verdict_label(stale_body)
    stale_counts = _review_counts(stale_body)
    return {
        "state": "no_review",
        "rationale": (
            f"No ## Agent Review comment at HEAD {head_sha[:12]} — the "
            f"latest verdict is STALE: {stale_label} on {stale_sha[:12]} "
            f"(HIGH={stale_counts['high']} "
            f"DESIGN_CONFLICT={stale_counts['design_conflict']} "
            f"MEDIUM={stale_counts['medium']} LOW={stale_counts['low']}). "
            "A lingering old verdict reads as settled; re-review is "
            "pending on the new head. Do NOT act on the stale verdict — "
            "wait for the current-SHA review."
        ),
        "is_followup": is_followup,
        "latest_verdict_sha_mismatch": {
            "latest_sha": stale_sha,
            "current_head_sha": head_sha,
            "latest_verdict": stale_label,
            "latest_published_at": stale_created,
            **stale_counts,
        },
    }


def _stale(facts: ReviewFacts) -> bool:
    return inventory_stale(facts.originals, facts.followup.inventory)


def _route(
    facts: ReviewFacts,
    pr_data: JsonObject,
    *,
    medium_blocks_merge: bool,
    fix_mediums_with_high: bool,
    ci_red_cause: str | None,
    probes: CiProbes,
) -> JsonObject:
    """Read-stale inventory, DESIGN_CONFLICT, HIGH, unread-stale inventory, MEDIUM, LOW, clean: in that order."""
    counts = counts_payload(facts)
    # A tracker READ and found edited since the review makes the WHOLE verdict stale, its HIGHs included (review
    # of 0223fb4fa). An UNREAD inventory proves no edit, so it keeps the HIGH-first order below.
    if facts.is_followup and facts.followup.inventory is not None and _stale(facts):
        return _stale_inventory_result(facts, counts)
    blocking = _design_conflict_or_high(facts, counts, fix_mediums_with_high=fix_mediums_with_high)
    if blocking is not None:
        return blocking
    if facts.is_followup and facts.originals.unresolved > 0:
        return _unresolved_original_result(facts, counts)
    if facts.is_followup and _stale(facts):
        return _stale_inventory_result(facts, counts)
    if facts.medium > 0:
        # OPERATOR RULING 2026-09-18 (QTP): a LOW-ONLY verdict no longer opens a
        # deferral. This branch used to read ``medium > 0 or low > 0``, so a PR
        # whose only findings were LOW was routed to ``medium_only_defer`` and
        # the automation then MANUFACTURED the full deferral ceremony for it: a
        # ``deferred-medium`` tracker issue, a parent cross-link comment and a
        # ``**Source SHA:**`` stamp, for findings this file already describes
        # two screens below as "advisory under either policy, so the cross-link
        # is bookkeeping and never blocks".
        #
        # The MERGE GATE never refused those heads, and saying it did would be
        # unverifiable in the wrong direction: ``guarded-gh-pr-merge.sh`` gates
        # both its deferral validation and its unaddressed-MEDIUM error on
        # ``medium_n > 0``, and reads ``low_n`` only in the mixed-ultramerge
        # shape selector. The cost was the tracker churn, not a blocked merge.
        #
        # The classifier said non-blocking and the gate blocked anyway, and the
        # cost was measured rather than argued. On 2026-09-18 the QTP fleet
        # closed 51 issues and opened 45 deferred-medium trackers the same day
        # — net -6 against 275 open, ~46 days to drain — and SIX of one
        # session's SEVEN new trackers were LOW-only. The backlog was being fed
        # almost entirely by advisory findings that nothing required to block.
        #
        # LOW findings are still REPORTED: ``low`` and ``low_citations`` are in
        # the returned counts, so a caller that wants to act on them can, and
        # ``clean_pass`` does not claim the PR is finding-free. What changed is
        # only that a LOW no longer manufactures a tracker and a merge gate.
        # HIGH and DESIGN_CONFLICT return above this line and are untouched;
        # MEDIUM behaviour is bit-for-bit unchanged.
        # NOTE: there is deliberately NO ``medium_blocks_merge`` early-return
        # here. It used to route strict-policy MEDIUMs to ``medium_findings``
        # ("fix in-PR, no deferral"), which made the merge gate incoherent with
        # its own classifier: the gate honours a validated medium-only deferral
        # under strict, but the classifier NEVER emitted the state that produces
        # one, so no automation could ever build the cross-link the gate waits
        # for. QTP's reference classifier has no such knob (HIGH=0 AND
        # MEDIUM>=1 -> medium_only_defer unconditionally), and QTP sets no knob,
        # so it resolved strict and its automation was told to fix MEDIUMs
        # in-parent — the exact treadmill QTP CLAUDE.md forbids.
        #
        # Strict now means what the gate implements: MEDIUM blocks UNLESS a
        # VALIDATED deferral discharges it. So the classifier must produce the
        # deferral under strict too; the policy shapes the RATIONALE, not
        # the routing.
        return medium_only_result(
            facts, counts, pr_data, medium_blocks_merge=medium_blocks_merge, ci_red_cause=ci_red_cause, probes=probes
        )
    return _low_or_clean(facts, counts)


def _design_conflict_or_high(
    facts: ReviewFacts, counts: JsonObject, *, fix_mediums_with_high: bool
) -> JsonObject | None:
    """The DESIGN_CONFLICT or HIGH state, or ``None`` when the verdict carries neither."""
    if facts.design > 0:
        return {
            "state": "design_conflict",
            "rationale": (
                f"DESIGN_CONFLICT={facts.design} on HEAD {facts.head_sha[:12]} — "
                "escalate via USER DECISION REQUIRED"
            ),
            **counts,
        }
    if facts.high > 0:
        if fix_mediums_with_high and facts.medium > 0:
            return _high_with_mediums_result(facts, counts)
        return {
            "state": "high_findings",
            "rationale": (
                f"HIGH={facts.high} on HEAD {facts.head_sha[:12]} — fix in-PR"
            ),
            **counts,
        }
    return None


def _unresolved_original_result(facts: ReviewFacts, counts: JsonObject) -> JsonObject:
    """hstack#4702 safeguard 1: an UNRESOLVED tracker original blocks exactly as a HIGH does."""
    return {
        "state": "high_findings",
        "rationale": (
            f"{facts.originals.unresolved} tracker original(s) graded UNRESOLVED on HEAD "
            f"{facts.head_sha[:12]} — {explain(UNRESOLVED_ORIGINAL)}"
        ),
        **counts,
        "followup_deferral_block": UNRESOLVED_ORIGINAL,
        "deferral_route": False,
    }


def _stale_inventory_result(facts: ReviewFacts, counts: JsonObject) -> JsonObject:
    """Round 5 of #4704: grades of another inventory than the CURRENT trackers' authorize nothing, PASS included."""
    return {
        "state": "no_review",
        "rationale": (
            f"the verdict on HEAD {facts.head_sha[:12]} graded a tracker inventory that is not the current one "
            f"— {explain(ORIGINALS_STALE)}; rerun the exact Agent Review job on this head"
        ),
        **counts,
        "followup_deferral_block": ORIGINALS_STALE,
        "deferral_route": False,
    }


def _high_with_mediums_result(facts: ReviewFacts, counts: JsonObject) -> JsonObject:
    """``high_findings`` for HIGH>=1 AND MEDIUM>=1 under ``review.fix_mediums_with_high`` (hstack#4295).

    The HIGH fix push restarts review anyway, so the MEDIUMs ride in it: one
    batched push, no ``deferred-medium`` tracker, no cross-link, no follow-up PR
    for findings the parent could have fixed in the push it had to make.
    ``mediums_to_fix`` is the same list as ``medium_citations``, named for the
    caller that acts on it; ``deferral_route`` is False so no caller builds a
    deferral for this head.
    """
    return {
        "state": "high_findings",
        "rationale": (
            f"HIGH={facts.high} MEDIUM={facts.medium} on HEAD {facts.head_sha[:12]} — fix every HIGH "
            "and every MEDIUM in-PR in ONE batched push (review.fix_mediums_with_high); "
            "do NOT defer the MEDIUMs of this head"
        ),
        **counts,
        "fix_mediums_with_high": True,
        "mediums_to_fix": list(facts.medium_citations),
        "deferral_route": False,
    }


def _low_or_clean(facts: ReviewFacts, counts: JsonObject) -> JsonObject:
    """``clean_pass``, saying so explicitly when advisory LOW findings remain."""
    if facts.low > 0:
        # Reached only when MEDIUM=0 (the branch above returns otherwise), so
        # the findings here are advisory by the same rule that branch cites.
        # Say so explicitly rather than reusing the "no MEDIUM/LOW" wording,
        # which would be a false claim about a head that DOES carry findings.
        return {
            "state": "clean_pass",
            "rationale": (
                f"HIGH=0 MEDIUM=0 LOW={facts.low} on HEAD {facts.head_sha[:12]} — LOW is "
                "advisory under either review.medium_blocks_merge policy, so "
                "no deferral tracker and no cross-link are required (operator "
                "ruling 2026-09-18). The findings are reported in "
                "`low_citations`; fix them in-PR if cheap, or let them ride. "
                "Merge parent once required checks are green."
            ),
            **counts,
        }
    return {
        "state": "clean_pass",
        "rationale": (
            f"HIGH=0, no MEDIUM/LOW on HEAD {facts.head_sha[:12]} — "
            "merge parent once required checks are green"
        ),
        **counts,
    }
