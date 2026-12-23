"""What GitHub links to an issue as its fix: the closing pull requests, and what happened to the issue since.

One GraphQL query per :data:`BATCH` issues. A list GitHub cut short, or an answer of an unknown shape, is an
:class:`IssueReadError`: an unread pull request is never read as "none". The error stands for the issue it is about;
a query that failed stands for the issues it asked.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from .gh_read import GraphQL, JsonObject, as_instant, as_list, as_object, as_whole, repo_vars
from .model import IssueReadError

BATCH: Final = 10
PULLS: Final = 50
_PULL: Final = ("number title url bodyHTML state mergedAt lastEditedAt baseRefName mergeCommit{oid} "
                "repository{nameWithOwner}")
_FIELDS: Final = (
    f"closedByPullRequestsReferences(first:{PULLS},includeClosedPrs:true){{totalCount nodes{{{_PULL}}}}}"
    " timelineItems(last:1,itemTypes:[REOPENED_EVENT,RENAMED_TITLE_EVENT])"
    "{nodes{... on ReopenedEvent{createdAt} ... on RenamedTitleEvent{createdAt}}}"
    " comments(last:1){totalCount nodes{createdAt}}"
)


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    url: str
    html: str  # the description as GitHub renders it
    state: str  # OPEN, CLOSED or MERGED
    repo: str
    base: str
    merge_sha: str
    merged_at: datetime | None
    edited_at: datetime | None


@dataclass(frozen=True)
class Links:
    default_branch: str
    pulls: tuple[Pull, ...]
    #: The last time the issue was reopened or renamed.
    changed_at: datetime | None
    #: The newest comment, a workflow's included: whoever posted it after the fix merged, the issue is not settled.
    talked_at: datetime | None


def _optional(value: object, what: str) -> datetime | None:
    return None if value is None else as_instant(value, what)


def _pull(node: JsonObject, what: str) -> Pull:
    number = as_whole(node.get("number"), f"{what} number")
    what = f"{what} #{number}"
    commit = node.get("mergeCommit")
    return Pull(
        number=number, title=str(node.get("title") or ""), url=str(node.get("url") or ""),
        html=str(node.get("bodyHTML") or ""), state=str(node.get("state") or ""),
        repo=str(as_object(node.get("repository"), f"{what} repository").get("nameWithOwner") or ""),
        base=str(node.get("baseRefName") or ""),
        merge_sha=str(commit.get("oid") or "") if isinstance(commit, dict) else "",
        merged_at=_optional(node.get("mergedAt"), f"{what} mergedAt"),
        edited_at=_optional(node.get("lastEditedAt"), f"{what} lastEditedAt"),
    )


def _talked_at(value: object, what: str) -> datetime | None:
    nodes, total = as_list(value, what), as_whole(as_object(value, what).get("totalCount"), f"{what} totalCount")
    if total and not nodes:
        raise IssueReadError(f"{what}: none read, GitHub counts {total}; refusing a partial read")
    return max((as_instant(node.get("createdAt"), what) for node in nodes), default=None)


def _links(node: JsonObject, number: int, default_branch: str) -> Links:
    what = f"issue #{number} closing pull requests"
    refs = node.get("closedByPullRequestsReferences")
    pulls, total = as_list(refs, what), as_whole(as_object(refs, what).get("totalCount"), f"{what} totalCount")
    if len(pulls) < total:
        raise IssueReadError(f"{what}: {len(pulls)} read, GitHub counts {total}; refusing a partial list")
    changes = [as_instant(event.get("createdAt"), f"issue #{number} timeline")
               for event in as_list(node.get("timelineItems"), f"issue #{number} timeline")]
    return Links(default_branch, tuple(_pull(pull, what) for pull in pulls), max(changes, default=None),
                 _talked_at(node.get("comments"), f"issue #{number} comments"))


def _batch(repo: str, numbers: Sequence[int], graphql: GraphQL) -> dict[int, Links | IssueReadError]:
    fields = " ".join(f"i{number}:issue(number:{number}){{{_FIELDS}}}" for number in numbers)
    query = ("query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){"
             f"defaultBranchRef{{name}} {fields}}}}}")
    repository = as_object(graphql(query, repo_vars(repo)).get("repository"), "repository")
    branch = as_object(repository.get("defaultBranchRef"), "default branch").get("name")
    if not isinstance(branch, str) or not branch:
        raise IssueReadError(f"{repo}: the default branch has no name")
    found: dict[int, Links | IssueReadError] = {}
    for number in numbers:
        try:
            found[number] = _links(as_object(repository.get(f"i{number}"), f"issue #{number}"), number, branch)
        except IssueReadError as exc:
            found[number] = exc
    return found


def read_links(repo: str, numbers: Sequence[int], graphql: GraphQL) -> dict[int, Links | IssueReadError]:
    """The links of every issue in ``numbers``, or why that issue's could not be read."""
    found: dict[int, Links | IssueReadError] = {}
    for start in range(0, len(numbers), BATCH):
        batch = numbers[start:start + BATCH]
        try:
            found.update(_batch(repo, batch, graphql))
        except IssueReadError as exc:
            found.update(dict.fromkeys(batch, exc))
    return found
