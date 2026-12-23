"""Issue reads through GraphQL, one query per page of 100: nothing here touches the REST quota, nothing writes.

The listing carries each issue's body, labels, close events and comment COUNT; comment bodies are read only for the
issues the remaining-scope rule needs (:func:`with_comments`), several issues to a query. Every query goes through
``gh_backoff.run_gh``, the shared throttle-aware runner. The cached REST readers do not fit: they hold no close
event, and a listing with bodies would cost the REST quota they protect.

A failed, partial or unknown answer raises :class:`IssueReadError`; it is never read as "no issue" or a small count.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Final

from gh_backoff import run_gh

from .model import CloseEvent, Comment, Issue, IssueReadError

JsonObject = dict[str, object]
#: ``(query, variables)`` -> the answer's ``data`` object; raises :class:`IssueReadError`.
GraphQL = Callable[[str, dict[str, str]], JsonObject]

PAGE_SIZE: Final = 100
#: Pages one listing may read; past it the read is refused as partial, never cut.
MAX_PAGES: Final = 50
#: Newest comments read per issue, and issues per comment query.
COMMENT_TAIL: Final = 50
COMMENT_BATCH: Final = 10
#: Close events read with each issue; an issue closed more often is paged on its own.
CLOSE_TAIL: Final = 5
GH_TIMEOUT_SECONDS: Final = 60
_EVENT: Final = "createdAt actor{login} closer{__typename ... on PullRequest{title}}"
_COMMENT: Final = "createdAt url body author{login}"
_PAGE_INFO: Final = "pageInfo{hasNextPage endCursor}"
#: GitHub allows 100 labels on an issue, so ``first:100`` is never a cut list.
_NODE: Final = (
    "number title createdAt author{login} labels(first:100){nodes{name}} body comments{totalCount}"
    f" timelineItems(last:{CLOSE_TAIL},itemTypes:[CLOSED_EVENT]){{totalCount nodes{{... on ClosedEvent{{{_EVENT}}}}}}}"
)
_LISTING: Final = (
    "query($owner:String!,$name:String!,$cursor:String%s){rateLimit{cost} repository(owner:$owner,name:$name){"
    f"issues(first:{PAGE_SIZE},after:$cursor,%s){{totalCount {_PAGE_INFO} nodes{{{_NODE}}}}}}}}}"
)
OPEN_QUERY: Final = _LISTING % ("", "states:OPEN,orderBy:{field:CREATED_AT,direction:ASC}")
SINCE_QUERY: Final = _LISTING % (",$since:DateTime!",
                                 "filterBy:{since:$since},orderBy:{field:UPDATED_AT,direction:DESC}")
#: One connection of ONE issue, paged from its first node: (issue number, connection, node fields).
_ISSUE_PAGES: Final = (
    "query($owner:String!,$name:String!,$cursor:String){rateLimit{cost} repository(owner:$owner,name:$name){"
    f"issue(number:%d){{%s(first:{PAGE_SIZE},after:$cursor%s){{{_PAGE_INFO} nodes{{%s}}}}}}}}}}"
)


@dataclass
class GhGraphQL:
    """The real reader: ``gh api graphql`` with the shared backoff, counting its calls and the points they cost."""

    calls: int = 0
    points: int = 0

    def __call__(self, query: str, variables: dict[str, str]) -> JsonObject:
        argv = ["gh", "api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            argv += ["-f", f"{name}={value}"]
        self.calls += 1
        try:
            done = run_gh(argv, timeout=GH_TIMEOUT_SECONDS, what="gh api graphql (issue flow)")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise IssueReadError(f"`gh api graphql` did not run to its end: {type(exc).__name__}") from exc
        if done.returncode != 0:
            raise IssueReadError(f"`gh api graphql` exited {done.returncode}: {done.stderr.strip()[-400:]}")
        data = _data(done.stdout)
        cost = _object(data.get("rateLimit"), "rateLimit").get("cost")
        self.points += cost if isinstance(cost, int) else 0
        return data


def _data(stdout: str) -> JsonObject:
    try:
        answer: object = json.loads(stdout)
    except ValueError as exc:
        raise IssueReadError(f"`gh api graphql` printed no JSON: {stdout[:200]!r}") from exc
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(answer, dict) or not isinstance(data, dict) or answer.get("errors"):
        raise IssueReadError(f"GraphQL answered without usable data: {str(answer)[:400]}")
    return data


def _object(value: object, what: str) -> JsonObject:
    if not isinstance(value, dict):
        raise IssueReadError(f"{what}: expected an object, got {type(value).__name__}")
    return value


def _nodes(value: object, what: str) -> list[JsonObject]:
    nodes = _object(value, what).get("nodes")
    if not isinstance(nodes, list):
        raise IssueReadError(f"{what}: `nodes` is {type(nodes).__name__}, not a list")
    return [_object(node, f"{what} node") for node in nodes]


def _whole(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise IssueReadError(f"{what}: expected an integer, got {value!r}")
    return value


def _login(value: object) -> str:
    """A deleted account reads ``null``: the empty login, which matches no channel."""
    return str(value.get("login") or "") if isinstance(value, dict) else ""


def _instant(value: object, what: str) -> datetime:
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00")) if isinstance(value, str) else None
    except ValueError as exc:
        raise IssueReadError(f"{what}: {value!r} is not an ISO instant") from exc
    if instant is None or instant.tzinfo is None:
        raise IssueReadError(f"{what}: expected an ISO instant with its UTC offset, got {value!r}")
    return instant


def _close_event(node: JsonObject, what: str) -> CloseEvent:
    closer, kind = node.get("closer"), None
    if isinstance(closer, dict):
        kind = closer.get("__typename")
        if kind == "PullRequest":
            return CloseEvent(_instant(node.get("createdAt"), what), f"pr:{closer.get('title') or ''}")
    how = "commit" if kind == "Commit" else f"actor:{_login(node.get('actor'))}"
    return CloseEvent(_instant(node.get("createdAt"), what), how)


def _comment(node: JsonObject, what: str) -> Comment:
    return Comment(author=_login(node.get("author")), created_at=_instant(node.get("createdAt"), what),
                   body=str(node.get("body") or ""), url=str(node.get("url") or ""))


def _repo_vars(repo: str) -> dict[str, str]:
    owner, _, name = repo.partition("/")
    return {"owner": owner, "name": name}


def _pages(what: str, read: Callable[[dict[str, str]], object]) -> Iterator[JsonObject]:
    """Each page of one connection, to its last; a page past :data:`MAX_PAGES` or without a cursor is refused."""
    cursor: dict[str, str] = {}
    for _page in range(MAX_PAGES):
        page = _object(read(cursor), what)
        yield page
        info = _object(page.get("pageInfo"), f"{what} pageInfo")
        more, after = info.get("hasNextPage"), info.get("endCursor")
        if more is False:
            return
        if more is not True or not isinstance(after, str) or not after:
            raise IssueReadError(f"{what}: unreadable pageInfo {info!r}; refusing a partial read")
        cursor = {"cursor": after}
    raise IssueReadError(f"{what}: more than {MAX_PAGES} pages of {PAGE_SIZE}; refusing a partial read")


def _issue_nodes(graphql: GraphQL, repo: str, number: int, connection: str, extra: str,
                 fields: str) -> list[JsonObject]:
    """Every node of ONE issue's connection, from its first page."""
    what = f"issue #{number} {connection}"
    query = _ISSUE_PAGES % (number, connection, extra, fields)

    def read(cursor: dict[str, str]) -> object:
        repository = _object(graphql(query, {**_repo_vars(repo), **cursor}).get("repository"), "repository")
        return _object(repository.get("issue"), f"issue #{number}").get(connection)

    return [node for page in _pages(what, read) for node in _nodes(page, what)]


def _close_events(graphql: GraphQL, repo: str, number: int, listing: object) -> tuple[CloseEvent, ...]:
    """Every close event of the issue: the listing's own when it holds them all, else the whole history paged."""
    what = f"issue #{number} close events"
    nodes, total = _nodes(listing, what), _whole(_object(listing, what).get("totalCount"), f"{what} totalCount")
    if total > len(nodes):
        nodes = _issue_nodes(graphql, repo, number, "timelineItems", ",itemTypes:[CLOSED_EVENT]",
                             f"... on ClosedEvent{{{_EVENT}}}")
    if len(nodes) < total:
        raise IssueReadError(f"{what}: {len(nodes)} read, GitHub counts {total}; refusing a partial history")
    return tuple(_close_event(node, what) for node in nodes)


def _issue(graphql: GraphQL, repo: str, node: JsonObject) -> Issue:
    number = _whole(node.get("number"), "issue number")
    what = f"issue #{number}"
    comments = _object(node.get("comments"), f"{what} comments")
    return Issue(
        number=number, title=str(node.get("title") or ""), author=_login(node.get("author")),
        labels=frozenset(str(row.get("name")) for row in _nodes(node.get("labels"), f"{what} labels")),
        body=str(node.get("body") or ""), created_at=_instant(node.get("createdAt"), f"{what} createdAt"),
        comment_count=_whole(comments.get("totalCount"), f"{what} comments totalCount"),
        close_events=_close_events(graphql, repo, number, node.get("timelineItems")),
    )


def _listing(graphql: GraphQL, repo: str, query: str, variables: dict[str, str]) -> tuple[list[Issue], int]:
    """(the issues, one row per number, and the count GitHub gave with the last page)."""
    found: dict[int, Issue] = {}
    total = 0

    def read(cursor: dict[str, str]) -> object:
        answer = graphql(query, {**_repo_vars(repo), **variables, **cursor})
        return _object(answer.get("repository"), "repository").get("issues")

    for page in _pages("issues", read):
        total = _whole(page.get("totalCount"), "issues totalCount")
        for node in _nodes(page, "issues"):
            issue = _issue(graphql, repo, node)
            found.setdefault(issue.number, issue)
    return list(found.values()), total


def open_issues(repo: str, graphql: GraphQL) -> list[Issue]:
    """Every OPEN issue (never a pull request), oldest first; fewer than GitHub counts is refused as partial."""
    issues, total = _listing(graphql, repo, OPEN_QUERY, {})
    if len(issues) < total:
        raise IssueReadError(f"open issues: {len(issues)} read, GitHub counts {total}; refusing a partial list")
    return issues


def issues_touched_since(repo: str, since: datetime, graphql: GraphQL) -> list[Issue]:
    """Every issue updated at or after ``since``: a superset of those opened or closed since then."""
    return _listing(graphql, repo, SINCE_QUERY, {"since": since.astimezone(timezone.utc).isoformat()})[0]


def with_comments(repo: str, issues: Iterable[Issue], graphql: GraphQL) -> list[Issue]:
    """The same issues with their newest :data:`COMMENT_TAIL` comments, :data:`COMMENT_BATCH` issues to a query."""
    wanted = list(issues)
    talked = [issue.number for issue in wanted if issue.comment_count]
    read: dict[int, tuple[Comment, ...]] = {}
    for start in range(0, len(talked), COMMENT_BATCH):
        batch = talked[start:start + COMMENT_BATCH]
        fields = " ".join(f"i{number}:issue(number:{number}){{comments(last:{COMMENT_TAIL}){{nodes{{{_COMMENT}}}}}}}"
                          for number in batch)
        query = ("query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){"
                 f"{fields}}}}}")
        repository = _object(graphql(query, _repo_vars(repo)).get("repository"), "repository")
        for number in batch:
            what = f"issue #{number} comments"
            node = _object(repository.get(f"i{number}"), f"issue #{number}")
            read[number] = tuple(_comment(row, what) for row in _nodes(node.get("comments"), what))
    return [replace(issue, comments=read.get(issue.number, ())) for issue in wanted]


def with_whole_thread(repo: str, issue: Issue, graphql: GraphQL) -> Issue:
    """``issue`` with every comment it carries, paged from the first; fewer than GitHub counted is refused."""
    what = f"issue #{issue.number} comments"
    nodes = _issue_nodes(graphql, repo, issue.number, "comments", "", _COMMENT)
    comments = tuple(_comment(node, what) for node in nodes)
    if len(comments) < issue.comment_count:
        raise IssueReadError(f"{what}: {len(comments)} read, GitHub counts {issue.comment_count}; refusing a partial "
                             "thread")
    return replace(issue, comments=comments)
