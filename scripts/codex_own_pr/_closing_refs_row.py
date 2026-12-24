"""An issue row plus its closing PRs read through GraphQL, refused as the watchdog refuses (hstack#6193).

``gh issue view --json ...,closedByPullRequestsReferences`` fails with ``Unknown JSON field`` on the pool boxes' ``gh``,
so the field is never asked of ``--json``: the row is read without it and the field is added from GraphQL.
"""

from __future__ import annotations

from collections.abc import Mapping

from _closing_refs_graphql import ClosingRefsError, GhRunner, with_closing_refs

from codex_own_pr import deferral_tracker_key as dtk
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError

#: A tracker's fields for the theme-tracker pickup; the closing PRs are added by :func:`view_with_closing_refs`.
VIEW_FIELDS = "number,state,title,labels,body,comments"


def view_with_closing_refs(
    run_gh: GhRunner, row: Mapping[str, object], *, repo: str, number: int
) -> dict[str, object]:
    """*row* plus its ``closedByPullRequestsReferences`` through GraphQL; unreadable raises, naming the issue."""
    try:
        return with_closing_refs(run_gh, row, repo=repo, number=number)
    except ClosingRefsError as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def view_issue_with_closing_refs(run_gh: GhRunner, *, repo: str, number: int) -> dict[str, object]:
    """Issue ``repo#number`` as :data:`VIEW_FIELDS` plus its closing PRs; another issue's answer is refused, and so is
    a ``state`` that is neither OPEN nor CLOSED: every reader compares it with ``OPEN``, so an answer without it would
    read as a closed tracker, whose open section is then recovered on a second one."""
    row = dtk._parsed_json(run_gh, ["issue", "view", str(number), "--repo", repo, "--json", VIEW_FIELDS])
    if not isinstance(row, dict) or row.get("number") != number:
        raise OrchestrateDeferError(f"gh issue view {repo}#{number} answered {str(row)[:160]!r}, not that issue")
    if row.get("state") not in ("OPEN", "CLOSED"):
        raise OrchestrateDeferError(f"gh issue view {repo}#{number} answered state {row.get('state')!r}, neither OPEN "
                                    "nor CLOSED")
    return view_with_closing_refs(run_gh, row, repo=repo, number=number)
