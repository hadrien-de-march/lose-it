"""Open-PR sweep: name every STALE medium deferral that blocks a merge (hstack#1573).

``guarded-gh-pr-merge.sh`` refuses a medium-only PR whose gate-selected
deferral cross-link names a head other than the current one -- correctly, since
a deferral discharges only the head it was built for. But the gate speaks only
when someone runs it. Any push after the deferral was built (a review fix, a
``main`` merge to resolve a conflict) leaves the PR open with nobody told:
measured in lose-it on 2026-07-30, three of four open
``medium_only_defer`` PRs were in this state, and one merged within seconds of
a manual re-stamp.

The sweep reads each open PR through the SAME classifier the own-pr loop uses
(``own_pr_review_state.classify``) and reports every PR whose
``deferral_stale_blocks_merge`` is true. That signal is one-directional -- true
PROVES the gate refuses -- so the sweep cannot cry wolf on a PR the gate would
accept, and it does not re-derive the gate's acceptance rules.

It never re-stamps. Re-pointing a deferral at a new head is a claim about THAT
head's findings, and a watchdog that re-stamped on its own would waive the
exact currency check the gate exists to make. It reports, loudly: one
``::error::`` line per blocked PR naming the stale Source SHA, the current head
and the remedy, and a non-zero exit so a scheduled run goes red until the owner
acts.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import own_pr_review_state as review_state

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

#: ``(pr_number) -> gh pr view JSON`` as ``own_pr_review_state`` expects it.
PrFetcher = Callable[[int], dict[str, object]]
#: ``(base_ref) -> review.medium_blocks_merge`` read from that base's config.
PolicyReader = Callable[[str], bool]


@dataclass(frozen=True)
class StaleDeferral:
    """One open PR whose merge the gate refuses on a stale deferral pointer."""

    pr_number: int
    head_sha: str
    #: Source SHA of the newest deferral cross-link (the head it was built
    #: for); ``""`` when that cross-link carries no parseable Source SHA.
    stale_source_sha: str
    restamp_issues: tuple[int, ...]
    defer_round: int


def stale_deferral_for(
    pr_number: int, pr_data: dict[str, object], *, medium_blocks_merge: bool
) -> StaleDeferral | None:
    """Classify one PR; return its stale deferral, or ``None`` if not provably stale."""
    verdict = review_state.classify(pr_data, medium_blocks_merge=medium_blocks_merge)
    if verdict.get("deferral_stale_blocks_merge") is not True:
        return None
    return StaleDeferral(
        pr_number=pr_number,
        head_sha=str(pr_data.get("headRefOid") or ""),
        stale_source_sha=str(verdict.get("deferral_latest_source_sha") or ""),
        restamp_issues=tuple(verdict.get("deferral_restamp_issues") or ()),
        defer_round=int(verdict.get("defer_round") or 0),
    )


def _describe_pointer(stale: StaleDeferral) -> str:
    if not stale.stale_source_sha:
        return (
            "its newest deferral cross-link carries no parseable **Source SHA:** "
            "line, so it cannot prove it describes the current head"
        )
    if review_state._bounded_sha_matches(stale.stale_source_sha, stale.head_sha):
        return (
            f"its newest deferral cross-link names the current head "
            f"(**Source SHA:** `{stale.stale_source_sha}`) but was posted BEFORE "
            "the current-head review, so the gate never considers it"
        )
    return (
        f"its deferral was built for **Source SHA:** `{stale.stale_source_sha}`, "
        "a head this PR no longer has"
    )


def format_stale_report(stale: StaleDeferral) -> str:
    """One GitHub ``::error::`` annotation naming the PR, both SHAs and the remedy."""
    remedy = review_state._restamp_instruction(
        list(stale.restamp_issues),
        defer_round=stale.defer_round,
        head_sha=stale.head_sha,
    )
    return (
        f"::error title=Stale MEDIUM deferral blocks merge::PR #{stale.pr_number} "
        f"(head `{stale.head_sha}`) is blocked: {_describe_pointer(stale)}. "
        "guarded-gh-pr-merge.sh refuses a deferral that does not name the "
        "CURRENT head and will keep refusing until it is re-stamped. "
        f"Remedy: {remedy} Merge with `bash scripts/guarded-gh-pr-merge.sh "
        f"{stale.pr_number}` (own-pr.md \"Stale deferral, not a repeat one\")."
    )


def _base_ref(pr_data: dict[str, object]) -> str:
    return str(pr_data.get("baseRefName") or "main")


def scan_open_stale(
    targets: Sequence[int], *, fetch_pr: PrFetcher, policy_for_base: PolicyReader
) -> tuple[list[StaleDeferral], list[str]]:
    """Sweep *targets*; return the stale deferrals and one error line per unreadable PR.

    An unreadable PR is an ERROR, never "not stale": the sweep exists to notice
    something missing, so "could not look" must not read as "nothing to report".
    """
    stale: list[StaleDeferral] = []
    errors: list[str] = []
    policies: dict[str, bool] = {}
    for pr_number in targets:
        try:
            pr_data = fetch_pr(pr_number)
            base = _base_ref(pr_data)
            if base not in policies:
                policies[base] = policy_for_base(base)
            found = stale_deferral_for(
                pr_number, pr_data, medium_blocks_merge=policies[base]
            )
        except (OrchestrateDeferError, ValueError) as exc:
            errors.append(f"PR #{pr_number}: {exc}")
            continue
        if found is not None:
            stale.append(found)
    return stale, errors
