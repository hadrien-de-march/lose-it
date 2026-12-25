"""The command line of ``own_pr_review_state.py``.

Split out of ``own_pr_review_state.py`` (hstack#1489). ``main`` stays there and
hands in the fetcher, the policy reader and the classifier, so a test that
patches any of them on that module is honoured here.
"""

from __future__ import annotations

import argparse
import functools
import json
import subprocess
import sys
from collections.abc import Callable
from typing import Protocol

from _own_pr_review_state_ci_route import CI_RED_CAUSES
from _own_pr_review_state_dirty import DIRTY_STATE, annotate_conflicting_files, is_dirty
from _own_pr_review_state_parse import JsonObject
from _own_pr_review_state_policy import ReviewKnobError, git_cwd
from _own_pr_review_state_round_cap import DEFAULT_ROUND_CAP, operator_logins_matter, post_escalation
from _own_pr_review_state_test_high import TestOnlyHigh
from _own_pr_review_state_test_high_route import defer_test_only_highs
from git_fetch_locked import RepoLookupError, fetch

#: ``(base_ref, pr_url)`` to ``review.round_cap_operator_logins``; *pr_url* is the PR ``url`` or ``None``.
OperatorLoginsReader = Callable[[str, str | None], frozenset[str]]

# Bare-CLI exit when the classification is printed but the head's tests-green
# reading is UNKNOWN (unreadable checks or base merge_gate knobs). Distinct
# from 2 (no classification at all).
CI_UNKNOWN_EXIT = 3


class _Classify(Protocol):
    """The shape of ``own_pr_review_state.classify`` as the CLI calls it."""

    def __call__(
        self,
        pr_data: JsonObject,
        *,
        medium_blocks_merge: bool,
        fix_mediums_with_high: bool,
        ci_red_cause: str | None,
        round_cap: int = ...,
        round_cap_operator_logins: frozenset[str] = ...,
    ) -> JsonObject: ...


def run(
    argv: list[str] | None,
    *,
    fetch_pr_data: Callable[[int, str | None], JsonObject],
    read_medium_blocks_merge: Callable[[str], bool],
    read_fix_mediums_with_high: Callable[[str], bool],
    classify: _Classify,
    read_round_cap: Callable[[str], int] | None = None,
    read_round_cap_operator_logins: OperatorLoginsReader | None = None,
    read_test_only_high: Callable[[str], TestOnlyHigh] | None = None,
    annotate_conflicts: Callable[[JsonObject], JsonObject] | None = None,
) -> int:
    """The CLI body behind ``own_pr_review_state.main``, with its collaborators handed in.

    ``main`` hands in the base-owned ``review.round_cap`` reader; a caller that
    hands in none (a test of another knob) classifies at the canonical default.
    Likewise review.round_cap_operator_logins: none handed in means only the
    repository owner clears a round cap hold, and with no ``read_test_only_high``
    every HIGH blocks. ``annotate_conflicts`` lists a
    ``dirty_no_runs`` head's conflicting files; none handed in reads the local
    checkout (:func:`_local_conflicts`).
    """
    args = _parser().parse_args(argv)

    try:
        pr_data = fetch_pr_data(args.pr, args.repo)
    except SystemExit as exc:
        sys.stderr.write(f"{exc}\n")
        return 2

    readers = (read_medium_blocks_merge, read_fix_mediums_with_high, read_round_cap, read_round_cap_operator_logins)
    try:
        classification = _classification(classify, pr_data, args, readers, read_test_only_high)
    except ReviewKnobError as exc:
        sys.stderr.write(f"own_pr_review_state: {exc}\n")
        return 2
    except ValueError as exc:
        sys.stderr.write(f"own_pr_review_state: failed to parse verdict: {exc}\n")
        return 2
    return _post_and_emit(args, (annotate_conflicts or _local_conflicts)(classification))


def _refresh_base(base_ref: str) -> None:
    """Bring the ``origin/<base_ref>`` every base-owned knob is read from up to date; a fetch that fails raises."""
    refspec = f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}"
    try:
        done = fetch(["-C", git_cwd(), "fetch", "--quiet", "--no-tags", "origin", refspec])
    except (OSError, RepoLookupError) as exc:  # a lock held too long is an OSError
        raise ReviewKnobError(f"origin/{base_ref} could not be refreshed: {exc}") from exc
    if done.returncode != 0:
        raise ReviewKnobError(f"origin/{base_ref} could not be refreshed, so its review settings may be old: git fetch "
                              f"exited {done.returncode}: {done.stderr.strip()}")


_Readers = tuple[
    Callable[[str], bool], Callable[[str], bool], Callable[[str], int] | None, OperatorLoginsReader | None
]


def _classification(
    classify: _Classify, pr_data: JsonObject, args: argparse.Namespace, readers: _Readers,
    read_test_only_high: Callable[[str], TestOnlyHigh] | None,
) -> JsonObject:
    """*classify* on *pr_data* with every base-owned knob read from the PR base branch.

    The operator logins are read from the base of the PR's own repository, on
    the host its ``url`` names (OPERATOR RULING 2026-11-30, option A, DECIDED
    on hstack#5515), and only when they can change the result
    (:func:`operator_logins_matter`): the first pass classifies without them. A head that conflicts with its base is
    classified on that alone (``dirty_no_runs``), so no knob is read for it and an unreadable one cannot hide it.
    """
    if args.refresh_base:
        _refresh_base(str(pr_data.get("baseRefName") or "main"))
    if is_dirty(pr_data):
        return classify(pr_data, medium_blocks_merge=True, fix_mediums_with_high=True, ci_red_cause=args.ci_red_cause)
    result = _with_base_knobs(classify, pr_data, args, readers)
    if read_test_only_high is None:
        return result
    return defer_test_only_highs(result, pr_data, functools.partial(_strict, classify, args, readers),
                                 read_policy=read_test_only_high)


def _strict(classify: _Classify, args: argparse.Namespace, readers: _Readers, pr_data: JsonObject) -> JsonObject:
    """*pr_data* classified as if MEDIUM blocked: a deferred HIGH needs its tracker even where a MEDIUM does not."""
    return _with_base_knobs(classify, pr_data, args, (lambda _base: True, *readers[1:]))


def _with_base_knobs(
    classify: _Classify, pr_data: JsonObject, args: argparse.Namespace, readers: _Readers
) -> JsonObject:
    read_medium_blocks_merge, read_fix_mediums_with_high, read_round_cap, read_operator_logins = readers
    base_ref = pr_data.get("baseRefName") or "main"
    knobs = functools.partial(
        classify,
        pr_data,
        medium_blocks_merge=read_medium_blocks_merge(base_ref),
        fix_mediums_with_high=read_fix_mediums_with_high(base_ref),
        ci_red_cause=args.ci_red_cause,
        round_cap=read_round_cap(base_ref) if read_round_cap is not None else DEFAULT_ROUND_CAP,
    )
    result = knobs(round_cap_operator_logins=frozenset())
    if read_operator_logins is None or not operator_logins_matter(result, pr_data):
        return result
    pr_url = pr_data.get("url")
    return knobs(round_cap_operator_logins=read_operator_logins(base_ref, pr_url if isinstance(pr_url, str) else None))


def _post_and_emit(args: argparse.Namespace, classification: JsonObject) -> int:
    """Post the round cap escalation when asked, then print *classification*; 2 when the post failed. Conflicting
    files that could not be listed are said on stderr: the bare output carries the state alone."""
    if classification.get("conflicting_files_unavailable"):
        sys.stderr.write(f"own_pr_review_state: {args.repo or 'this repository'} PR #{args.pr}: the conflicting files "
                         f"of base {classification.get('base_ref')} ({classification.get('base_sha') or 'tip unread'}) "
                         f"and head {classification.get('head_sha')} are not listed: "
                         f"{classification['conflicting_files_unavailable']}\n")
    if args.post_escalation and not _post(args, classification):
        return 2
    return _emit(args, classification)


def _local_conflicts(classification: JsonObject) -> JsonObject:
    """A ``dirty_no_runs`` *classification* with its conflicting files, from the classifier's own checkout."""
    if classification.get("state") != DIRTY_STATE:
        return classification
    try:
        cwd = git_cwd()
    except NotADirectoryError as exc:
        return {**classification, "conflicting_files_unavailable": str(exc)}
    return annotate_conflicting_files(classification, cwd)


def _post(args: argparse.Namespace, classification: JsonObject) -> bool:
    """``--post-escalation``: post the round cap escalation once for this head; False when the post failed."""
    try:
        outcome = post_escalation(args.pr, args.repo, classification)
    except subprocess.CalledProcessError as exc:
        sys.stderr.write(f"own_pr_review_state: PR #{args.pr}: posting the round cap escalation failed "
                         f"(gh exited {exc.returncode}): {exc.stderr or '<no stderr>'}\n")
        return False
    if outcome == "posted":
        # The comment is on the PR now: the --json a caller reads must say so, not the pre-post state.
        classification["escalation_posted"] = True
    sys.stderr.write(f"own_pr_review_state: PR #{args.pr}: round cap escalation: {outcome}\n")
    return True


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Classify the latest Agent Review verdict on a PR into a "
            "deterministic state. Consumed by the Wake-up Decision Tree "
            "in own-pr.md."
        )
    )
    parser.add_argument("pr", type=int, help="PR number")
    parser.add_argument(
        "--repo",
        default=None,
        help="<owner/repo>; defaults to the current repo's gh context",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit the full classification (state + counts + rationale) as JSON",
    )
    parser.add_argument(
        "--refresh-base",
        action="store_true",
        help="Fetch the base branch first, so its review settings are read as they are now; exit 2 when that fails",
    )
    _add_ci_red_cause(parser)
    _add_post_escalation(parser)
    return parser


def _add_post_escalation(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--post-escalation",
        action="store_true",
        help=(
            "On escalate_round_cap, post the USER DECISION REQUIRED comment with the cycle table, "
            "once per head (DECIDED on hstack#4783, part c); a no-op for every other state"
        ),
    )


def _add_ci_red_cause(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--ci-red-cause",
        choices=CI_RED_CAUSES,
        default=None,
        help=(
            "Where a red the tests-green gate refuses lives (hstack#1683): "
            "branch (this PR broke it), main_fixed (inherited, base now repaired), "
            "main_broken (inherited, base still red), flake. Only shapes the "
            "medium_only_defer route; classify it with own-pr-ci-failed.md Step 2."
        ),
    )


def _emit(args: argparse.Namespace, classification: JsonObject) -> int:
    """Print *classification* in the requested shape; the exit status it carries."""
    if args.json_output:
        sys.stdout.write(json.dumps(classification, indent=2) + "\n")
        return 0
    sys.stdout.write(classification["state"] + "\n")
    sys.stderr.write(f"# rationale: {classification['rationale']}\n")
    if classification.get("review_round_unprovable"):
        # --json carries this as ``review_round_unprovable``; the bare output names it on its own line too
        # (hstack#5256). The state stays usable: where the round decides the route it already fails closed.
        # OPERATOR RULING 2026-11-27, "Keep exit 0" (DECIDED on hstack#5259, comment 7224824554): an unreadable
        # round keeps the exit status. Status 0 is not evidence that the round was read; stderr and --json say so.
        sys.stderr.write(
            f"own_pr_review_state: PR #{args.pr}: review round UNKNOWN: {classification['review_round_unprovable']}\n"
        )
    if classification.get("ci_tests_green") == "unknown":
        # --json carries this as ``ci_probe_error``; the bare token cannot, so
        # the detected failure is the exit status (the merge gate refuses too).
        sys.stderr.write(
            f"own_pr_review_state: PR #{args.pr}: tests-green reading UNKNOWN: "
            f"{classification.get('ci_probe_error', '<no cause recorded>')}\n"
        )
        return CI_UNKNOWN_EXIT
    return 0
