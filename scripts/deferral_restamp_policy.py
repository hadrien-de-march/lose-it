#!/usr/bin/env python3
"""The classifier PAYLOAD and the two POLICY questions asked of it.

Split out of ``scripts/deferral_restamp_gates.py`` when the ELIGIBILITY gate
took it over the fleet's 400-line file cap. The split is by RESPONSIBILITY,
not at the count: "what does the classifier SAY about this parent, and may this
round be taken at all?" is a different question from "is this tracker usable
and what does a re-stamped body look like?", which stays in the gates module.

TWO policy questions, deliberately separate, because they have different
answers and different remedies:

* :func:`require_round_budget` — may ANOTHER round be taken? (exit 4: fix the
  MEDIUMs in the parent.)
* :func:`require_medium_only_eligibility` — is this round a medium-only
  deferral AT ALL? (exit 6: this verdict is not deferrable, and the remedy
  depends on WHY.)

The second did not exist, and the first returns early for every state that is
under budget and not ``medium_only_fix_in_parent`` — so a current-head verdict
carrying DESIGN_CONFLICT plus MEDIUM at ``defer_round=1`` was re-stamped as a
sanctioned medium-only deferral with the conflict dropped from the tracker AND
from the cross-link.

PURE: everything here reads an already-captured ``own_pr_review_state.py``
stdout, so every refusal is reachable in a unit test without a single ``gh``
call, and all of them run BEFORE the tool's two writes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from deferral_restamp_gates import (
    NotDeferrableError,
    RestampError,
    RoundBudgetExceededError,
    TrackerUnusableError,
    load_script_module,
)

_CLASSIFIER = load_script_module("_restamp_own_pr_review_state", "own_pr_review_state.py")

#: The state ``own_pr_review_state.py`` returns once the budget is spent. A
#: parent in this state does NOT defer again — it fixes the MEDIUMs in place.
FIX_IN_PARENT_STATE = "medium_only_fix_in_parent"

#: The ONLY classifier state a re-stamp may act on. Everything this tool
#: writes — a moved ``**Source SHA:**``, a ``MEDIUMs deferred to issue #<n>``
#: cross-link — asserts that the round IS a sanctioned medium-only deferral,
#: so the state that says so is the state that must be observed.
DEFERRABLE_STATE = "medium_only_defer"

#: A verdict whose every HIGH lies in declared test files (``review.test_only_high``, founders' decision 2026-12-23)
#: defers the same way: the re-stamp then reads it through ``deferrable_pr_data``, HIGHs in the MEDIUM section.
TEST_ONLY_HIGH_STATE = "test_only_high_defer"

#: Why each OTHER state may not be re-stamped, and what to do instead. An
#: explicit map rather than a catch-all: the remedies genuinely differ, and a
#: single "not deferrable" line would send a DESIGN_CONFLICT down the
#: fix-in-the-parent path the operator ruling reserves for itself.
#:
#: ``FIX_IN_PARENT_STATE`` is deliberately ABSENT — :func:`require_round_budget`
#: owns it and gives it exit 4 with the prior trackers named. A state this map
#: does not know refuses too, naming itself (fail CLOSED); the exhaustiveness
#: over ``ALL_STATES`` is asserted by a contract TEST rather than at import, so
#: an upstream classifier growing a state fails a lane instead of bricking the
#: tool for every caller.
_INELIGIBLE_REMEDY: dict[str, str] = {
    "design_conflict": (
        "a DESIGN_CONFLICT verdict is OPERATOR-LEVEL by its own declaration "
        "(CLAUDE.md): prompt the operator with AskUserQuestion and implement the "
        "answer. Re-stamping would extract the MEDIUM sections ONLY, so the "
        "conflict would be silently dropped from both the tracker and the "
        "cross-link while the parent read as a sanctioned medium-only deferral."
    ),
    "high_findings": (
        "a HIGH verdict is not deferrable: fix EVERY HIGH and EVERY MEDIUM in "
        "the parent before merge. Re-stamping would defer the MEDIUMs and lose "
        "the HIGH entirely."
    ),
    "escalate_round_cap": (
        "the PR is past review.round_cap (DECIDED on hstack#4783, part c): post "
        "the round cap escalation (own_pr_review_state.py --post-escalation) and "
        "wait for a DECIDED: comment. Re-stamping would defer a verdict the "
        "operator now owns."
    ),
    "medium_only_in_followup": (
        "an older classifier read this head as a follow-up that may not defer; "
        "the state is retired (hstack#4702), so re-run the current classifier "
        "or fix the MEDIUMs here."
    ),
    "dirty_no_runs": (
        "the parent conflicts with its base, so GitHub runs no CI and no Agent "
        "Review on it: resolve the conflict first (merge the base, keep both "
        "sides, rerun the gate, push once), then classify the new head."
    ),
    "no_review": (
        "there is no Agent Review verdict at the parent's current head, so "
        "there is nothing to defer and nothing to stamp."
    ),
    "clean_pass": (
        "the parent's current-head verdict has no deferrable findings, so a "
        "deferral artifact would claim findings that do not exist."
    ),
}

def _classifier_round_budget() -> int:
    """The deferral round budget, read from the CLASSIFIER that DEFINES it.

    Re-declaring ``3`` here would give "may this round defer?" two answers
    that drift the day one of them moves — and the classifier is the one that
    already routes the spent-budget case to :data:`FIX_IN_PARENT_STATE`. Both
    halves of that contract are asserted at import: an own_pr_review_state
    that no longer declares either is a broken contract, not a default to
    guess past, so nothing may re-stamp until it is repaired.
    """
    budget: object = getattr(_CLASSIFIER, "_MAX_DEFERRAL_ROUNDS", None)
    states: object = getattr(_CLASSIFIER, "ALL_STATES", ())
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 1:
        raise RestampError(
            "scripts/own_pr_review_state.py no longer declares a positive integer "
            f"_MAX_DEFERRAL_ROUNDS (read {budget!r}): the deferral round budget "
            "cannot be proven, so no re-stamp may run."
        )
    missing = (
        ()
        if not isinstance(states, tuple)
        else tuple(
            name
            for name in (FIX_IN_PARENT_STATE, DEFERRABLE_STATE)
            if name not in states
        )
    )
    if not isinstance(states, tuple) or missing:
        raise RestampError(
            "scripts/own_pr_review_state.py no longer declares the "
            f"{list(missing) or [FIX_IN_PARENT_STATE, DEFERRABLE_STATE]} state(s) "
            f"(ALL_STATES={states!r}): the spent-budget route and the only "
            "deferrable state this tool acts on must both exist, so no re-stamp "
            "may run."
        )
    return budget


#: How many deferral ROUNDS one parent may take before the MEDIUMs are fixed
#: in the parent instead of deferred again (operator ruling 2026-09-08).
MAX_DEFERRAL_ROUNDS: int = _classifier_round_budget()

@dataclass(frozen=True)
class ClassifierState:
    """What ``own_pr_review_state.py --json`` says about the parent right now.

    All three fields come from ONE invocation, so the round count and the
    tracker numbers cannot describe two different moments.
    """

    #: The classifier's state token, e.g. ``medium_only_defer``.
    state: str
    #: Prior-round deferrals proven by a cross-link at an EARLIER head.
    defer_round: int
    #: The trackers those cross-links cite, oldest first; the last is live.
    prior_issues: tuple[int, ...]


def _classifier_payload(stdout: str, *, parent_pr: int) -> dict[str, object]:
    """``own_pr_review_state.py --json`` stdout as an object, or RAISE."""
    try:
        payload: object = json.loads(stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RestampError(
            f"own_pr_review_state.py output for PR #{parent_pr} is not JSON: {exc}"
        ) from exc
    if not isinstance(payload, dict):
        raise RestampError(
            f"own_pr_review_state.py returned no JSON object for #{parent_pr}: "
            f"{payload!r}"
        )
    return {str(key): value for key, value in payload.items()}


def parse_classifier_state(stdout: str, *, parent_pr: int) -> ClassifierState:
    """The parent's review state, or RAISE naming the field that is wrong.

    Every field is REQUIRED. A payload missing ``defer_round`` is an
    own_pr_review_state too old to have a budget at all, and proceeding on it
    would re-stamp a parent whose rounds may already be spent — the exact
    thing the budget exists to stop.
    """
    payload = _classifier_payload(stdout, parent_pr=parent_pr)
    state: object = payload.get("state")
    rounds: object = payload.get("defer_round")
    rows: object = payload.get("prior_deferral_issues")
    if not isinstance(state, str) or not state:
        raise RestampError(
            f"own_pr_review_state.py reported no `state` for PR #{parent_pr}: "
            f"{state!r} — the deferral round cannot be routed without it."
        )
    if not isinstance(rounds, int) or isinstance(rounds, bool) or rounds < 0:
        raise RestampError(
            f"`defer_round` for PR #{parent_pr} is not a round count: {rounds!r}. "
            "Without it the deferral BUDGET cannot be proven, so no re-stamp runs."
        )
    if not isinstance(rows, list) or any(not isinstance(r, int) for r in rows):
        raise RestampError(
            f"prior_deferral_issues for PR #{parent_pr} is not a list of issue "
            f"numbers: {rows!r}"
        )
    return ClassifierState(
        state=state, defer_round=rounds, prior_issues=tuple(int(r) for r in rows)
    )


def require_round_budget(classifier: ClassifierState, *, parent_pr: int) -> None:
    """Refuse a round the parent's BUDGET no longer has (exit 4).

    Enforced on BOTH paths — the default lookup AND the ``--issue`` override —
    and BEFORE either write. ``--issue`` names WHICH tracker to re-stamp; it
    does not license a further round, and skipping the classifier for it
    produced a fourth deferral on a parent the classifier had already routed
    to ``medium_only_fix_in_parent``.

    Two independent triggers, deliberately: the round COUNT reaching the
    budget, and the classifier's own spent-budget STATE. The state alone would
    miss a parent whose current verdict is no longer medium-only, and the count
    alone would miss a classifier that spends the budget on some other ground.
    """
    over_budget = classifier.defer_round >= MAX_DEFERRAL_ROUNDS
    if not over_budget and classifier.state != FIX_IN_PARENT_STATE:
        return
    cited = ", ".join(f"#{number}" for number in classifier.prior_issues)
    raise RoundBudgetExceededError(
        f"PR #{parent_pr} has already taken defer_round={classifier.defer_round} "
        f"deferral round(s) against a budget of {MAX_DEFERRAL_ROUNDS}, and "
        f"own_pr_review_state.py reports state={classifier.state}: fix the "
        "MEDIUMs IN THE PARENT in ONE batched push — no further deferral, no "
        "escalation (operator ruling 2026-09-08). Prior tracker(s): "
        f"{cited or 'none cited'} — leave them open and close them from the "
        "fix. --issue names which tracker to re-stamp; it does not buy a round."
    )


def require_medium_only_eligibility(
    classifier: ClassifierState, *, parent_pr: int
) -> None:
    """Refuse a round whose verdict is not a medium-only deferral (exit 6).

    Without this gate the round BUDGET was the only thing this
    module asked about the classifier's verdict, and it returns early for every
    state that is under budget and not :data:`FIX_IN_PARENT_STATE`. So a
    current-head review carrying DESIGN_CONFLICT **and** MEDIUM at
    ``defer_round=1`` passed here, ``findings_block`` extracted the MEDIUM
    sections ONLY — dropping the conflict — and the tool rewrote the tracker,
    posted a ``MEDIUMs deferred to issue #<n>`` cross-link and exited 0. The
    parent then read as a sanctioned medium-only deferral (which the merge gate
    honours) while the verdict that actually blocks it had disappeared from
    every artifact.

    ELIGIBILITY is therefore asked separately from the BUDGET: the budget
    answers "may another round be taken?", this answers "is this round a
    medium-only deferral at all?". Both run before either write.

    :data:`DEFERRABLE_STATE` (or :data:`TEST_ONLY_HIGH_STATE`) is the ONLY accepted state — an allowlist, not a
    denylist of the three named shapes: a state nobody has thought about must
    refuse, not slip through.

    ORDER MATTERS, and this gate runs FIRST.
    With the budget gate ahead of it, a ``design_conflict`` parent whose rounds
    happened to be spent got exit 4 — "fix the MEDIUMs in the parent, no
    escalation" — which is the WRONG remedy for a verdict that is
    operator-level by its own declaration, and the same misrouting hit
    ``high_findings``, ``medium_only_in_followup``, ``no_review``,
    ``clean_pass`` and any unknown state at the budget limit. Eligibility asks
    "is this round deferrable AT ALL?", which is prior to "may another round be
    taken?".

    :data:`FIX_IN_PARENT_STATE` is therefore passed THROUGH rather than refused
    here: it is the BUDGET gate's own verdict and owes exit 4 with the prior
    trackers named, which is why it is absent from
    :data:`_INELIGIBLE_REMEDY`. Letting it fall through is what keeps that
    message reachable now that this gate runs first.
    """
    if classifier.state in (DEFERRABLE_STATE, TEST_ONLY_HIGH_STATE, FIX_IN_PARENT_STATE):
        return
    remedy = _INELIGIBLE_REMEDY.get(
        classifier.state,
        (
            "this tool has no remedy recorded for that state, so it cannot "
            "prove the round is a sanctioned medium-only deferral. Fail CLOSED: "
            f"route it by hand and add it to {__name__}._INELIGIBLE_REMEDY."
        ),
    )
    raise NotDeferrableError(
        f"own_pr_review_state.py reports state={classifier.state} for PR "
        f"#{parent_pr}, not {DEFERRABLE_STATE!r}: {remedy} Nothing has been "
        "written — no tracker stamp moved, no cross-link posted."
    )

def resolve_issue_number(
    classifier: ClassifierState, *, parent_pr: int, override: int | None
) -> int:
    """The tracker to re-stamp: ``--issue``, else the LAST (= live) prior one."""
    if override is not None:
        return override
    if not classifier.prior_issues:
        raise TrackerUnusableError(
            f"no cross-link on PR #{parent_pr} carried a parseable issue number: "
            "file a FRESH tracker, or name the tracker with --issue <N>."
        )
    return classifier.prior_issues[-1]

