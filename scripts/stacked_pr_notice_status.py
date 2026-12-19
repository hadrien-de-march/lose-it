#!/usr/bin/env python3
"""Compute the loud commit-status payload for a stacked PR (base != main).

The canonical ``.github/workflows/ci.yml`` triggers only on ``pull_request:
branches: [main]``. A PR whose ``baseRefName`` is another feature branch
therefore never gets a ``ci`` or Agent Review run -- not queued, not skipped,
not failed; nothing exists to look at. The one workflow that DOES report on
every push to such a branch is ``.github/workflows/empty-pr-push-backstop.yml``,
whose generic ``pr-ci/expected`` pending stamp is indistinguishable from an
ordinary queue backlog. This module is the pure decision logic that backstop
calls to write a distinct, named-cause status instead, so a reviewer sweeping
the board sees the real reason rather than "pending forever".

Usage (called from the backstop workflow, not directly)::

    open_prs_json="$(gh pr list --head "$REF_NAME" --json number,baseRefName)"
    python3 scripts/stacked_pr_notice_status.py \\
        --ref-name "$REF_NAME" --open-prs-json "$open_prs_json"

Prints one JSON object (or the literal ``null``) to stdout and exits 0, or
exits 2 with a diagnostic on stderr if the input cannot be classified.
"""

from __future__ import annotations

import argparse
import json
import sys

#: DISTINCT from ``pr-ci/expected`` deliberately: that context is written by
#: the ``CI gate`` aggregate and merge-gating scripts key decisions off its
#: exact states. A brand-new context can never occupy -- or be mistaken for --
#: a required-check rollup slot.
STACKED_PR_NOTICE_CONTEXT = "stacked-pr/notice"

#: The only base ``ci.yml`` subscribes to (``pull_request: branches: [main]``).
CI_BASE_BRANCH = "main"

#: GitHub Statuses API hard limit on ``description``
#: (https://docs.github.com/en/rest/commits/statuses).
MAX_DESCRIPTION_LEN = 140

_FAILURE_SUFFIX = (
    f" != {CI_BASE_BRANCH}: CI/Agent Review never run. "
    f"Retarget to {CI_BASE_BRANCH}, then push or dispatch ci.yml"
)


def failure_description(number: int, base_ref: str) -> str:
    """Build the actionable description, truncated to the API limit.

    The PR number comes first so it always survives truncation; the branch
    name is the only unbounded part, so it is the part that gets cut, and the
    cut is marked with ``...`` so a partial name never reads as complete.
    """
    prefix = f"PR #{number} base='"
    description = f"{prefix}{base_ref}'{_FAILURE_SUFFIX}"
    if len(description) <= MAX_DESCRIPTION_LEN:
        return description
    budget = MAX_DESCRIPTION_LEN - len(prefix) - len("...'") - len(_FAILURE_SUFFIX)
    if budget < 1:
        # An absurdly large PR number ate the budget: still name the PR.
        return f"PR #{number} base != {CI_BASE_BRANCH}: CI never runs"[:MAX_DESCRIPTION_LEN]
    return f"{prefix}{base_ref[:budget]}...'{_FAILURE_SUFFIX}"


def single_open_pr(open_prs: list[dict[str, object]], ref_name: str) -> dict[str, object] | None:
    """Return the one open PR for ``ref_name``, ``None`` when there is none.

    Raises ``ValueError`` on more than one: silently picking the first would
    report the wrong base on a branch-name collision (e.g. a fork).
    """
    if not open_prs:
        return None
    if len(open_prs) > 1:
        numbers = ", ".join(f"#{pr.get('number')}" for pr in open_prs)
        raise ValueError(
            f"expected exactly one open PR for branch {ref_name!r}, got {len(open_prs)}: {numbers}"
            " -- cannot decide a single stacked-PR status for an ambiguous branch"
        )
    return open_prs[0]


def _pr_number(pr: dict[str, object], ref_name: str) -> int:
    number = pr.get("number")
    if not isinstance(number, int) or isinstance(number, bool):
        raise ValueError(f"open PR on branch {ref_name!r} has no integer 'number' in the gh response: {pr!r}")
    return number


def _pr_base_ref(pr: dict[str, object], number: int, ref_name: str) -> str:
    base_ref = pr.get("baseRefName")
    if not isinstance(base_ref, str) or not base_ref:
        raise ValueError(f"PR #{number} on branch {ref_name!r} has no 'baseRefName' in the gh response: {pr!r}")
    return base_ref


def compute_status(open_prs: list[dict[str, object]], ref_name: str) -> dict[str, str] | None:
    """Return the commit-status payload for ``ref_name``'s pushed head.

    ``None`` when there is no open PR (nothing to classify). A base of
    ``main`` yields ``success`` rather than nothing: a PR that was stacked and
    then retargeted must have its earlier ``failure`` cleared on its next push.
    """
    pr = single_open_pr(open_prs, ref_name)
    if pr is None:
        return None
    number = _pr_number(pr, ref_name)
    base_ref = _pr_base_ref(pr, number, ref_name)
    if base_ref == CI_BASE_BRANCH:
        state = "success"
        description = f"PR #{number} base is {CI_BASE_BRANCH}: CI and Agent Review run normally"
    else:
        state = "failure"
        description = failure_description(number, base_ref)
    return {"context": STACKED_PR_NOTICE_CONTEXT, "state": state, "description": description}


def parse_open_prs_json(raw_json: str) -> list[dict[str, object]]:
    """Parse ``--open-prs-json``; raise ``ValueError`` naming the defect."""
    try:
        open_prs = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid --open-prs-json: {exc}") from exc
    if not isinstance(open_prs, list):
        raise ValueError(f"--open-prs-json must be a JSON array, got {type(open_prs).__name__}")
    if not all(isinstance(row, dict) for row in open_prs):
        raise ValueError("--open-prs-json must be an array of objects")
    return open_prs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ref-name", required=True, help="the pushed branch name (github.ref_name)")
    parser.add_argument("--open-prs-json", required=True, help="gh pr list --json number,baseRefName output")
    args = parser.parse_args(argv)
    try:
        status = compute_status(parse_open_prs_json(args.open_prs_json), args.ref_name)
    except ValueError as exc:
        sys.stderr.write(f"stacked_pr_notice_status: {exc}\n")
        return 2
    print(json.dumps(status))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
