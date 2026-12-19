#!/usr/bin/env python3
"""The merge gate's reading of the hstack#4702 follow-up safeguards.

Called by ``guarded-gh-pr-merge.sh`` and ``pr-merge-preflight.sh`` with the PR
payload they already fetched, which carries GitHub's structural
``closingIssuesReferences``. A PR that cannot be a deferral follow-up answers 0
with no ``gh`` call, and only when that is PROVEN: the references were fetched
and are empty, and neither the title nor the branch reads as a follow-up (a
ledger-mode ``fix-issue-<n>-*`` branch does). PR prose is never read. Otherwise
the classifier's own reader fetches the PR, and:

* an UNRESOLVED tracker original in the current-head verdict refuses the merge
  under either MEDIUM policy, as a HIGH does;
* a verdict that graded a tracker inventory other than the CURRENT one (a
  tracker edited, appended to, added or removed since) refuses under either
  MEDIUM policy, a clean PASS included: a fresh review is needed (round 5 of
  #4704); so does a verdict with NO originals section while a current tracker
  carries a manifest (one linked after the review, round 6); trackers without
  a manifest keep the clean path;
* under ``review.medium_blocks_merge: true`` the gate applies the classifier's
  WHOLE MEDIUM route (``own_pr_review_state.classify``): a follow-up the
  classifier sends to ``medium_only_fix_in_parent`` (an ungraded or incomplete
  originals section, depth >= 2 before review round 3, an unknown depth, or
  deferral round 3) cannot
  discharge its MEDIUMs by a cross-link, so the gate refuses (fix in place).

Exit status: 0 allow, 3 refuse (the reason on stdout, one line), 2 usage, a
failed read or an input that is not its documented shape (an ``owner/name``
``--repo``; a ``--pr-json`` OBJECT whose ``closingIssuesReferences``, when
present, is a list and whose ``title`` and ``headRefName`` are PRESENT strings):
loud on stderr, and the callers refuse on it. A malformed input never reads as
"this PR needs no check" (round 3 of #4704), and a missing title or branch is
never read as an ordinary one (round 5).
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import typing
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import own_pr_review_state as ors  # noqa: E402
from _deferral_original_dismissal import gh_comment_reader  # noqa: E402
from _deferral_theme_sections import ThemeSectionError, repo_permission  # noqa: E402
from _deferral_theme_tick_bound import reviewed_dismissals  # noqa: E402
from _own_pr_review_state_followup import (  # noqa: E402
    ORIGINALS_STALE,
    UNRESOLVED_ORIGINAL,
    OriginalGrades,
    explain,
    followup_inventory,
    inventory_stale,
    parse_original_grades,
)
from _theme_inventory_scope import partial_tracker_numbers  # noqa: E402

REFUSE_EXIT = 3
USAGE_EXIT = 2
_REPO_RE = re.compile(r"[^/\s]+/[^/\s]+")
#: The ``--pr-json`` keys the prefilter reads, and the type each must have when present.
_PR_JSON_SHAPE: dict[str, type] = {"closingIssuesReferences": list, "title": str, "headRefName": str, "body": str}
#: The keys the prefilter cannot do without: an absent one is never read as "".
_PR_JSON_REQUIRED = ("headRefName", "title")
#: The sentence for a follow-up the classifier routes to an in-place fix at
#: deferral round 3, when no hstack#4702 safeguard is what refused.
ROUND_LIMIT = (
    "this follow-up has used its deferral rounds (the classifier routes it to "
    "medium_only_fix_in_parent): its MEDIUMs are fixed in this PR in one batched push, and "
    "a deferral cross-link cannot discharge them"
)


def may_be_followup(pr_json: ors.JsonObject) -> bool:
    """A cheap superset of ``_is_followup`` that needs no ``gh`` call (structural, never prose).

    False only when ``closingIssuesReferences`` was fetched and is empty AND the
    title and branch rule a follow-up out AND the body names no partial theme tracker
    (``partial_tracker_numbers``, the resolver's own parser): a partial theme follow-up closes nothing yet may
    have graded originals, so its check never hangs on the acceptance line it is there to validate (hstack#6152).
    An absent or malformed key cannot prove the PR closes nothing, so it reads as "may be a follow-up".
    """
    refs = pr_json.get("closingIssuesReferences")
    if not isinstance(refs, list) or refs:
        return True
    if partial_tracker_numbers(pr_json.get("body")):
        return True
    probe = {"title": pr_json["title"], "headRefName": pr_json["headRefName"]}
    return ors._is_followup(probe)


def _medium_route_refusal(pr_data: ors.JsonObject) -> str | None:
    """The classifier's own MEDIUM route under the strict policy, as a refusal or ``None``."""
    try:
        route = ors.classify(pr_data, medium_blocks_merge=True)
    except ValueError as exc:
        return f"the current-head verdict cannot be classified ({exc}); refusing (fails closed)"
    # A route past review.round_cap (escalate_round_cap, DECIDED on hstack#4783 part c) still refuses the
    # deferral its routed state refuses: the cap stops the fix loop, it never opens a deferral.
    if "medium_only_fix_in_parent" not in (route.get("state"), route.get("routed_state")):
        return None
    block = route.get("followup_deferral_block")
    return explain(str(block)) if block else ROUND_LIMIT


#: The live re-check of a verdict's DISMISSED grades (QTP tracker re-grade U1): ``(verdict, PR body)`` -> the
#: refusal sentence, or ``None`` when every dismissal still stands.
DismissalCheck = typing.Callable[[str, str], typing.Optional[str]]  # noqa: UP045 -- runtime alias, Python 3.8


def gh_pr_diff(repo: str, pr: int) -> str:
    """``gh pr diff``; a failed read raises naming the PR (the check then refuses)."""
    cmd = ["gh", "pr", "diff", str(pr), "--repo", repo]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThemeSectionError(f"cannot read the diff of {repo}#{pr}: {exc}") from exc
    if result.returncode != 0:
        raise ThemeSectionError(f"cannot read the diff of {repo}#{pr} (rc={result.returncode}): "
                                f"{result.stderr.strip()}")
    return result.stdout


def live_dismissal_check(repo: str, pr: int) -> DismissalCheck:
    """Re-check every DISMISSED grade against the acceptance comment NOW (its text must still hash to the
    fingerprint the verdict recorded), the author's permission and the PR's ledger lines; any refusal or failed
    read refuses the merge (fails closed): the watchdog's post-merge check is never the first live one."""
    readers: dict[str, Callable[[str], str]] = {}

    def check(verdict: str, pr_body: str) -> str | None:
        try:
            _valid, problems = reviewed_dismissals(
                verdict, pr_body, lambda: gh_pr_diff(repo, pr), gh_comment_reader,
                lambda owner_repo: readers.setdefault(owner_repo, repo_permission(owner_repo)), pr_number=pr)
        except ThemeSectionError as exc:
            return f"a DISMISSED original cannot be re-checked ({exc}); refusing (fails closed)"
        if not problems:
            return None
        return "DISMISSED original(s) no longer stand: " + "; ".join(f"{i}: {why}" for i, why in problems.items())
    return check


def gate_decision(pr_data: ors.JsonObject, *, medium_blocks_merge: bool,
                  verify_dismissals: DismissalCheck | None = None) -> str | None:
    """``None`` to allow, else the refusal sentence (*pr_data* is already fetched; only *verify_dismissals*, run
    when the verdict grades an original DISMISSED, reads anything, and its absence then refuses)."""
    if not ors._is_followup(pr_data):
        return None
    head = str(pr_data.get("headRefOid") or "")
    body = ors._latest_review_at_head(ors.trusted_publications(pr_data), head) if head else None
    if body is None:
        return None  # the review gate refuses a head with no verdict on its own
    grades = parse_original_grades(body, pr_body=str(pr_data.get("body") or ""))
    inventory = followup_inventory(pr_data)
    # hstack#4737: a tracker KNOWN to be edited since makes every grade stale,
    # an UNRESOLVED one included, so the classifier's fresh review comes first;
    # an unread inventory keeps the unresolved-first answer.
    if inventory is not None and inventory_stale(grades, inventory):
        return explain(ORIGINALS_STALE)
    if grades.unresolved > 0:
        return explain(UNRESOLVED_ORIGINAL)
    if inventory_stale(grades, inventory):
        return explain(ORIGINALS_STALE)
    refusal = dismissal_refusal(grades, body, str(pr_data.get("body") or ""), verify_dismissals)
    if refusal is not None:
        return refusal
    return _medium_route_refusal(pr_data) if medium_blocks_merge else None


def dismissal_refusal(grades: OriginalGrades, verdict: str, pr_body: str,
                      verify_dismissals: DismissalCheck | None) -> str | None:
    """The gate's DISMISSED step: nothing to check without a DISMISSED grade; else the live check must run and
    pass (no check refuses, fails closed)."""
    if not grades.dismissed:
        return None
    if verify_dismissals is None:
        return "the verdict grades original(s) DISMISSED, but no live dismissal check ran; refusing (fails closed)"
    return verify_dismissals(verdict, pr_body)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument(
        "--pr-json", required=True, type=Path,
        help="the gate's gh pr view payload (title, headRefName, closingIssuesReferences)",
    )
    parser.add_argument("--medium-blocks-merge", required=True, choices=("0", "1"))
    return parser.parse_args(argv)


def shape_error(repo: str, pr_json: object, source: Path) -> str | None:
    """Why the inputs are not their documented shape, or ``None``."""
    if not _REPO_RE.fullmatch(repo):
        return f"--repo {repo!r} is not owner/name"
    if not isinstance(pr_json, dict):
        return f"--pr-json {source} holds a {type(pr_json).__name__}, not a JSON object (the gh pr view payload)"
    for key, expected in _PR_JSON_SHAPE.items():
        if key in pr_json and not isinstance(pr_json[key], expected):
            found = type(pr_json[key]).__name__
            return f"--pr-json {source}: {key} is a {found}, not a {expected.__name__}"
    for key in _PR_JSON_REQUIRED:
        if key not in pr_json:
            return f"--pr-json {source}: {key} is missing (the gh pr view payload must carry it)"
    return None


def main(
    argv: list[str] | None = None,
    *,
    fetch_pr_data: Callable[[int, str | None], ors.JsonObject] = ors._fetch_pr_data,
) -> int:
    args = _parse_args(argv)
    try:
        pr_json = json.loads(args.pr_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"followup_deferral_gate: cannot read --pr-json {args.pr_json}: {exc}", file=sys.stderr)
        return USAGE_EXIT
    error = shape_error(args.repo, pr_json, args.pr_json)
    if error is not None:
        print(f"followup_deferral_gate: refusing malformed input: {error}", file=sys.stderr)
        return USAGE_EXIT
    if not may_be_followup(pr_json):
        return 0
    pr_data = fetch_pr_data(args.pr, args.repo)
    reason = gate_decision(pr_data, medium_blocks_merge=args.medium_blocks_merge == "1",
                           verify_dismissals=live_dismissal_check(args.repo, args.pr))
    if reason is None:
        return 0
    print(f"PR #{args.pr}: {reason}")
    return REFUSE_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
