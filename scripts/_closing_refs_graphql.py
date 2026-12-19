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
    "closedByPullRequestsReferences(first:100){totalCount nodes{number repository{name owner{login}}}}}}}"
)


class ClosingRefsError(RuntimeError):
    """The closing PRs of an issue could not be read; the message names the issue."""


def closing_refs(run_gh: GhRunner, *, repo: str, number: int) -> list[dict[str, object]]:
    """The PRs GitHub links as closing ``repo#number``, in ``gh --json`` shape (``number``, ``repository``).

    A failed call, an unreadable answer or a truncated list raises :class:`ClosingRefsError`: an unreadable
    list is never an empty one (an empty one reads as a manual close)."""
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
    node: object = answer
    for key in ("data", "repository", "issue", FIELD):
        node = node.get(key) if isinstance(node, dict) else None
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
    return refs


def with_closing_refs(run_gh: GhRunner, row: Mapping[str, object], *, repo: str, number: int) -> dict[str, object]:
    """*row* (an issue read with ``--json`` WITHOUT the field) plus its :data:`FIELD`, read through GraphQL."""
    return {**row, FIELD: closing_refs(run_gh, repo=repo, number=number)}
