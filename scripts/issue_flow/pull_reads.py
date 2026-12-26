"""Which pull requests carry an issue: the open ones, the ledger pull requests somebody closed unmerged, and the one
under review with the file its base commit holds.

Read as strictly as the issues (``gh_read``): a list GitHub cut short is an :class:`IssueReadError`, never "no pull
request".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from .gh_read import GraphQL, JsonObject, as_instant, as_list, as_object, as_whole, pages, repo_vars
from .model import IssueReadError

_REPOSITORY: Final = "{rateLimit{cost} repository(owner:$owner,name:$name){pullRequests("
_OPEN: Final = (
    "query($owner:String!,$name:String!,$cursor:String)" + _REPOSITORY
    + "first:50,after:$cursor,states:OPEN,orderBy:{field:CREATED_AT,direction:ASC})"
    "{totalCount pageInfo{hasNextPage endCursor} nodes{number body headRefName "
    "closingIssuesReferences(first:100){totalCount nodes{number repository{nameWithOwner}}}}}}}"
)
_CLOSED: Final = (
    "query($owner:String!,$name:String!,$cursor:String)" + _REPOSITORY
    + "first:100,after:$cursor,states:CLOSED,orderBy:{field:CREATED_AT,direction:DESC})"
    "{totalCount pageInfo{hasNextPage endCursor} nodes{number body headRefName isCrossRepository}}}}"
)
_ONE_REPOSITORY: Final = "query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){"
_MERGING: Final = _ONE_REPOSITORY + (
    "pullRequest(number:%d){createdAt baseRefOid "
    "closingIssuesReferences(first:100){totalCount nodes{number repository{nameWithOwner}}}}}}")
_FILE: Final = _ONE_REPOSITORY + 'object(expression:"%s:%s"){__typename ... on Blob{text isTruncated}}}}'
_SHA: Final = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class MergingPull:
    """A pull request under review: its base commit, and every issue GitHub closes when it merges."""

    base: str
    opened_at: datetime
    #: (repository, issue number), other repositories included.
    closing: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class CarryingPull:
    number: int
    body: str
    #: The issues of THIS repository that GitHub closes when the pull request merges.
    closing: frozenset[int] = frozenset()


def _references(node: JsonObject, what: str) -> tuple[tuple[str, int], ...]:
    """(repository, issue number) of every issue the pull request closes, whatever repository it is in."""
    refs = node.get("closingIssuesReferences")
    rows, total = as_list(refs, what), as_whole(as_object(refs, what).get("totalCount"), f"{what} totalCount")
    if len(rows) < total:
        raise IssueReadError(f"{what}: {len(rows)} read, GitHub counts {total}; refusing a partial list")
    return tuple((str(as_object(row.get("repository"), f"{what} repository").get("nameWithOwner")),
                  as_whole(row.get("number"), f"{what} issue")) for row in rows)


def _closing(node: JsonObject, repo: str, what: str) -> frozenset[int]:
    return frozenset(number for where, number in _references(node, what) if where.casefold() == repo.casefold())


def merging_pull(repo: str, number: int, graphql: GraphQL) -> MergingPull:
    what = f"pull request #{number}"
    repository = as_object(graphql(_MERGING % number, repo_vars(repo)).get("repository"), "repository")
    node = as_object(repository.get("pullRequest"), what)
    base = str(node.get("baseRefOid"))
    if _SHA.fullmatch(base) is None:
        raise IssueReadError(f"{what}: its base commit reads {base!r}, not a commit id")
    return MergingPull(base, as_instant(node.get("createdAt"), f"{what} createdAt"),
                       _references(node, f"{what} closing issues"))


def file_at(repo: str, commit: str, path: str, graphql: GraphQL) -> str | None:
    """The text of ``path`` at ``commit``; ``None`` when the commit does not hold it."""
    what = f"{path} at {commit[:10]}"
    repository = as_object(graphql(_FILE % (commit, path), repo_vars(repo)).get("repository"), "repository")
    if "object" not in repository:
        raise IssueReadError(f"{what}: GitHub's answer does not name it")
    if repository["object"] is None:
        return None
    blob = as_object(repository["object"], what)
    text = blob.get("text")
    if not isinstance(text, str) or blob.get("isTruncated") is not False:
        raise IssueReadError(f"{what}: GitHub did not give its whole text")
    return text


def _every(repo: str, query: str, what: str, graphql: GraphQL) -> list[JsonObject]:
    """Every pull request ``query`` lists, over all its pages; a list shorter than GitHub's count is refused."""
    found: dict[int, JsonObject] = {}
    total = 0

    def read(cursor: dict[str, str]) -> object:
        return as_object(graphql(query, {**repo_vars(repo), **cursor}).get("repository"), "repository").get(
            "pullRequests")

    for page in pages(what, read):
        total = as_whole(page.get("totalCount"), f"{what} totalCount")
        found.update((as_whole(node.get("number"), "pull request number"), node) for node in as_list(page, what))
    if len(found) < total:
        raise IssueReadError(f"{repo} {what}: {len(found)} read, GitHub counts {total}; refusing a partial list")
    return list(found.values())


def _pull(node: JsonObject, closing: frozenset[int] = frozenset()) -> CarryingPull:
    return CarryingPull(as_whole(node.get("number"), "pull request number"), str(node.get("body") or ""), closing)


def open_pulls(repo: str, graphql: GraphQL) -> list[CarryingPull]:
    """Every OPEN pull request with the issues it would close, oldest first."""
    return [_pull(node, _closing(node, repo, f"pull request #{node.get('number')} closing issues"))
            for node in _every(repo, _OPEN, "open pull requests", graphql)]


def closed_unmerged(repo: str, head_prefix: str, graphql: GraphQL) -> list[CarryingPull]:
    """Every closed, unmerged pull request of this repository whose branch starts with ``head_prefix``: a refusal
    holds for as long as its evidence does, so it is looked for in the whole history."""
    return [_pull(node) for node in _every(repo, _CLOSED, "closed pull requests", graphql)
            if str(node.get("headRefName") or "").startswith(head_prefix) and node.get("isCrossRepository") is False]
