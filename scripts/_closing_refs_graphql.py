"""An issue's closing PRs (``closedByPullRequestsReferences``) read through GraphQL (hstack#6193).

``gh issue view --json ...,closedByPullRequestsReferences`` fails with ``Unknown JSON field`` on a ``gh`` that
predates the field (the pool boxes: 21 of the Medium Defer Watchdog's last 30 runs, PR #6191 job 149464744560).
``gh api graphql`` works on every ``gh``, so every script that needs the field reads it here and asks ``--json``
for the other fields only.

Stdlib only: the merge gate loads this file from beside itself, never from an installed package.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Callable, List  # noqa: UP035 -- runtime alias: the review runner may run Python 3.8

#: ``run_gh(argv)`` returns gh's stdout and raises on a failed call (each caller passes its own runner).
GhRunner = Callable[[List[str]], str]  # noqa: UP006

FIELD = "closedByPullRequestsReferences"
_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){issue(number:$number){"
    "state closedByPullRequestsReferences(first:100){totalCount nodes{number repository{name owner{login}}}}}}}"
)


class ClosingRefsError(RuntimeError):
    """The closing PRs of an issue could not be read; the message names the issue."""


def closing_refs(run_gh: GhRunner, *, repo: str, number: int) -> list[dict[str, object]]:
    """The PRs GitHub links as closing ``repo#number``, in ``gh --json`` shape (``number``, ``repository``).

    A failed call, an unreadable answer or a truncated list raises :class:`ClosingRefsError`: an unreadable
    list is never an empty one (an empty one reads as a manual close)."""
    return _closing_snapshot(run_gh, repo=repo, number=number)[1]


def _closing_snapshot(run_gh: GhRunner, *, repo: str, number: int) -> tuple[object, list[dict[str, object]]]:
    """The issue's ``state`` and its closing PRs (:func:`closing_refs`), from ONE GraphQL answer."""
    where = f"the closing links of {repo}#{number}"
    owner, _, name = repo.partition("/")
    argv = ["api", "graphql", "-f", f"query={_QUERY}", "-F", f"owner={owner}", "-F", f"name={name}",
            "-F", f"number={number}"]
    try:
        raw = run_gh(argv)
    except Exception as exc:
        raise ClosingRefsError(f"{where}: the GraphQL read failed: {exc}") from exc
    try:
        answer: object = json.loads(raw)
    except ValueError as exc:
        raise ClosingRefsError(f"{where}: GraphQL answered non-JSON {raw[:160]!r}") from exc
    issue: object = answer
    for key in ("data", "repository", "issue"):
        issue = issue.get(key) if isinstance(issue, dict) else None
    node = issue.get(FIELD) if isinstance(issue, dict) else None
    nodes = node.get("nodes") if isinstance(node, dict) else None
    total = node.get("totalCount") if isinstance(node, dict) else None
    if not isinstance(nodes, list) or not isinstance(total, int) or total != len(nodes):
        raise ClosingRefsError(f"{where}: unreadable or truncated GraphQL answer {str(answer)[:160]!r}")
    refs = [n for n in nodes if isinstance(n, dict)]
    if len(refs) != len(nodes):
        raise ClosingRefsError(f"{where}: unreadable GraphQL nodes {str(nodes)[:160]!r}")
    for ref in refs:
        pr_number: object = ref.get("number")
        if not isinstance(pr_number, int) or isinstance(pr_number, bool) or pr_number <= 0:
            raise ClosingRefsError(f"{where}: invalid closing PR number in node {str(ref)[:160]!r}")
    return (issue.get("state") if isinstance(issue, dict) else None), refs


def with_closing_refs(run_gh: GhRunner, row: Mapping[str, object], *, repo: str, number: int) -> dict[str, object]:
    """*row* (an issue read with ``--json`` WITHOUT the field) plus its :data:`FIELD`, read through GraphQL.

    *row* must carry ``state``. The two reads are two moments: a tracker closed by hand between them would read OPEN
    with no closing PR, and a section counted on it would be lost. A state that differs, or that is neither ``OPEN``
    nor ``CLOSED``, raises :class:`ClosingRefsError` naming both; the newer state is never laid over the older row."""
    state, refs = _closing_snapshot(run_gh, repo=repo, number=number)
    if state not in ("OPEN", "CLOSED") or state != row.get("state"):
        raise ClosingRefsError(f"the closing links of {repo}#{number}: the issue read {row.get('state')!r} and then "
                               f"{state!r} with its closing links; it changed between the two reads, so read it again")
    return {**row, FIELD: refs}
