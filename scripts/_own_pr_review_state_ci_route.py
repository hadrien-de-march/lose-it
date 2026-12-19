"""How ``own_pr_review_state.py`` routes a red ``medium_only_defer`` head (hstack#1683).

Split out of ``own_pr_review_state.py`` (hstack#1489); that module re-exports
every name a caller or test reads from it.
"""

from __future__ import annotations

from _own_pr_review_state_ci_probe import CiProbes, tests_green_red
from _own_pr_review_state_parse import JsonObject

#: WHERE a red the tests-green gate refuses lives (hstack#1683). The cause is
#: evidence only the caller can gather -- the failing log, the PR diff, and the
#: base branch's own CI -- so the classifier takes it as an explicit input
#: (``--ci-red-cause``) and maps each value to the ONE action the documented
#: contract sanctions on a ``medium_only_defer`` head:
#:
#: * ``branch`` -- this PR's diff broke it (own-pr-ci-failed.md Bucket A).
#: * ``main_fixed`` -- the same rows fail on the base, and the base has since
#:   been repaired (Bucket B): CLAUDE.md allows a base merge exactly when the PR
#:   "genuinely needs a fix that landed on main".
#: * ``main_broken`` -- the base is STILL red with the same signature (Bucket D
#:   Step D.0): no push to this parent can repair it.
#: * ``flake`` -- an infrastructure flake (Bucket C): the exact-job rerun keeps
#:   the head, so the review verdict and the deferral stay valid.
CI_RED_CAUSES: tuple[str, ...] = ("branch", "main_fixed", "main_broken", "flake")

_CI_RED_ACTIONS: dict[str, tuple[str, str]] = {
    "branch": (
        "push_branch_fix_only",
        "the red is THIS branch's own: push ONLY the fix for the refusing rows. "
        "Do NOT fold the deferred MEDIUM fix into that push (the pre-push "
        "CI-RED-CAUSE exception, hstack#1945, is the one sanctioned case, and "
        "only when that MEDIUM IS the red).",
    ),
    "main_fixed": (
        "merge_base_only",
        "the red is INHERITED from the base, which now carries the repair: push "
        "ONLY a merge of origin/<base> -- no fix, no MEDIUM, nothing else in "
        "that push (CLAUDE.md: a base merge is for a PR that genuinely needs a "
        "fix that landed on main).",
    ),
    "main_broken": (
        "wait_for_base_fix",
        "the red is INHERITED from a base that is STILL red: push NOTHING to "
        "this parent -- neither the MEDIUM fix nor a base merge can repair it. "
        "The repair is a separate PR against the base (own-pr-ci-failed.md "
        "Bucket D Step D.0); once the base carries it, re-run with "
        "--ci-red-cause main_fixed.",
    ),
    "flake": (
        "rerun_exact_job",
        "the red is an infrastructure flake: push NOTHING; rerun ONLY the "
        "exact failed job (gh run rerun --job <job-database-id>). The "
        "head does not move, so this head's review and its deferral stay valid.",
    ),
}


def _unclassified_red_note(refusal: str) -> str:
    """The rationale for a red head whose cause the caller has not classified yet."""
    return (
        f"{refusal}, so the merge above is unreachable and ONE push (or rerun) is "
        "owed first. WHICH one depends on where the red lives: classify it with "
        "own-pr-ci-failed.md Step 2 (scope-overlap check + the base branch's own "
        "CI), then re-run this classifier with --ci-red-cause "
        f"<{'|'.join(CI_RED_CAUSES)}> for the one sanctioned action (hstack#1683)."
    )


def _restamp_after_push(ci_red_cause: str) -> str:
    """The re-stamp clause, for the two causes whose action MOVES the head."""
    if ci_red_cause in ("flake", "main_broken"):
        return ""
    return (
        " That push voids this head's review and the deferral's Source SHA: wait "
        "for the new head's review, then re-stamp the deferral at it and merge."
    )


def ci_red_route(pr_data: JsonObject, ci_red_cause: str | None, probes: CiProbes) -> JsonObject:
    """The hstack#1683 fields and rationale note for a ``medium_only_defer`` head.

    ``ci_red_action`` is null unless the gate sees red: the deferral's
    "merge the parent" is then unreachable, and the push that repairs it
    depends on WHERE the red lives. With no cause supplied the action is
    ``classify_ci_red_cause``, never a guess. A push voids this head's review
    and the deferral's Source SHA, so the note also says to re-stamp.
    """
    reading, evidence, focus_note, advisory_rows = tests_green_red(pr_data, probes)
    fields: JsonObject = {
        "ci_tests_green": reading,
        "ci_failing_rows": evidence if reading == "red" else [],
        "ci_advisory_rows": advisory_rows,
        "ci_red_cause": ci_red_cause,
        "ci_red_action": None,
        "ci_focus_waiver": focus_note,
    }
    advisory_note = _advisory_rows_note(advisory_rows)
    if reading == "unknown":
        fields["ci_probe_error"] = "; ".join(evidence)
        # Surfaced in the rationale too (the bare CLI prints only the rationale
        # and exits non-zero on it, see ``main``): the merge gate REFUSES a head
        # it cannot read, so "defer and merge" is not reachable as stated.
        unknown_note = (
            f" BUT the tests-green reading of this head is UNKNOWN ({fields['ci_probe_error']}): "
            "the merge gate refuses a head whose checks or merge_gate knobs it cannot "
            "read, so repair that before the merge above."
        )
        return {"fields": fields, "note": unknown_note + advisory_note}
    if reading != "red":
        return {"fields": fields, "note": advisory_note}
    refusal = f" BUT the tests-green merge gate REFUSES this head (failing rows: {', '.join(evidence)})"
    if ci_red_cause is None:
        fields["ci_red_action"] = "classify_ci_red_cause"
        return {"fields": fields, "note": _unclassified_red_note(refusal) + advisory_note}
    action, text = _CI_RED_ACTIONS[ci_red_cause]
    fields["ci_red_action"] = action
    note = f"{refusal}; --ci-red-cause {ci_red_cause}: {text}{_restamp_after_push(ci_red_cause)} (hstack#1683)"
    return {"fields": fields, "note": note + advisory_note}


def _advisory_rows_note(advisory_rows: list[str]) -> str:
    """The record of non-green ADVISORY rows: named, never a reason to push or rerun."""
    if not advisory_rows:
        return ""
    return (
        f" ADVISORY rows not green (base merge_gate.advisory_check_patterns): {', '.join(advisory_rows)}"
        " -- the merge gate never refuses them, so they drive NO push and NO rerun on this head;"
        " a red advisory lane is still a real failure of this code, fixed through the cadence run"
        " or a follow-up, not by moving this head."
    )



def check_ci_red_cause(ci_red_cause: str | None) -> None:
    """Refuse a ``ci_red_cause`` outside :data:`CI_RED_CAUSES`, naming the accepted ones."""
    if ci_red_cause is not None and ci_red_cause not in CI_RED_CAUSES:
        raise ValueError(
            f"ci_red_cause {ci_red_cause!r} is not one of {', '.join(CI_RED_CAUSES)}"
        )
