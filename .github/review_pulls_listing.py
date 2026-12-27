"""The listings of the re-run tick, each read whole or refused: one that ends short of its own total proves nothing.

:func:`read` gives the open pull requests with their comments and submitted reviews, :data:`PAGE` a GraphQL call instead
of two REST calls for each. One with more comments or reviews than its page shows comes back as its listing entry, to be
read through REST. When the answer is not the whole listing it returns ``None``, and the tick reads them one by one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence

import review_infra_rerun as rules

Gh = Callable[[Sequence[str], str | None], str]
#: UNVALIDATED: small enough for GitHub's 10-second limit on a query with long comments.
PAGE = 20
#: 500 pull requests, the bound of the listing it stands in for.
MAX_PAGES = 25
_ROWS = "totalCount nodes { author { login __typename } body "
QUERY = (
    "query($owner: String!, $name: String!, $after: String) { repository(owner: $owner, name: $name) { "
    f"pullRequests(states: OPEN, first: {PAGE}, after: $after, orderBy: {{field: CREATED_AT, direction: DESC}}) {{ "
    "totalCount pageInfo { hasNextPage endCursor } "
    "nodes { number isDraft headRefOid labels(first: 100) { nodes { name } } "
    f"comments(last: 50) {{ {_ROWS} createdAt }} }} reviews(last: 50) {{ {_ROWS} submittedAt state }} }} }} }} }} }}"
)


def json_values(text: str) -> list[object]:
    """Every JSON value in ``text`` (``gh --jq`` prints one per result, compact or not)."""
    decoder, index = json.JSONDecoder(), 0
    values: list[object] = []
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index == len(text):
            return values
        value, index = decoder.raw_decode(text, index)
        values.append(value)


def counted(gh: Gh, path: str, rows: str, fields: str) -> list[dict[str, object]]:
    """The ``rows`` of every page of the Actions listing ``path``, each with ``fields`` (a jq object that holds ``id``);
    fewer than the largest total of its pages raise: a run that comes between two pages shifts one row to the next page,
    which is then listed twice, and the new one not at all."""
    text = gh(["api", "--paginate", path, "--jq", f"{{total: .total_count}}, (.{rows}[] | {fields})"], None)
    totals: list[int] = []
    found: dict[object, dict[str, object]] = {}
    for value in json_values(text):
        if not isinstance(value, dict):
            raise ValueError(f"the listing {path} holds a {type(value).__name__} where a row was expected")
        if "total" in value:
            totals.append(int(value["total"]))
        else:
            found[value["id"]] = value
    if not totals or len(found) < max(totals):
        total = max(totals) if totals else "an unnamed total"
        raise ValueError(f"the listing {path} gave {len(found)} {rows} of {total}: cut short, it does not show that "
                         "nothing is running")
    return list(found.values())


def _pages(gh: Gh, repo: str) -> Iterator[dict[str, object]]:
    """Each open pull request's node, newest first."""
    owner, _, name = repo.partition("/")
    query = ["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}", "-f", f"name={name}"]
    after: list[str] = []
    totals: list[int] = []
    seen: set[int] = set()
    for _page in range(MAX_PAGES):
        found = json.loads(gh([*query, *after], None))["data"]["repository"]["pullRequests"]
        totals.append(int(found["totalCount"]))
        seen.update(int(node["number"]) for node in found["nodes"])
        yield from found["nodes"]
        if not found["pageInfo"]["hasNextPage"]:
            if len(seen) < min(totals):
                raise ValueError(f"it ended after {len(seen)} of {min(totals)} open pull requests")
            return
        after = ["-f", f"after={found['pageInfo']['endCursor']}"]
    raise ValueError(f"more than {MAX_PAGES * PAGE} open pull requests")


def _login(author: object) -> str:
    """The login as REST spells it: a bot carries ``[bot]``, a deleted account is ``ghost``."""
    if not isinstance(author, dict):
        return "ghost"
    return f"{author['login']}[bot]" if author["__typename"] == "Bot" else str(author["login"])


def _comments(rows: object, stamp: str) -> tuple[rules.Comment, ...] | None:
    """The published rows, or ``None`` when GitHub holds more than the page shows; a pending review is not published."""
    if not isinstance(rows, dict) or rows["totalCount"] != len(rows["nodes"]):
        return None
    return tuple(rules.Comment(_login(row["author"]), rules.parse_time(str(row[stamp])), str(row["body"] or ""))
                 for row in rows["nodes"] if row.get("state") != "PENDING")


def _pull(node: dict[str, object]) -> rules.PullRequest | dict[str, object]:
    """The pull request as the rules read it, or its listing entry when its comments or reviews did not fit."""
    labels = [{"name": row["name"]} for row in node["labels"]["nodes"]]  # type: ignore[index]
    comments, reviews = _comments(node["comments"], "createdAt"), _comments(node["reviews"], "submittedAt")
    if comments is None or reviews is None:
        return {**node, "labels": labels}
    return rules.PullRequest(int(str(node["number"])), str(node["headRefOid"]), bool(node["isDraft"]),
                             tuple(str(label["name"]) for label in labels), comments, reviews)


def read(gh: Gh, repo: str, warn: Callable[[str], None]) -> list[rules.PullRequest | dict[str, object]] | None:
    """Every open pull request, or ``None`` when the listing could not be used, having told ``warn`` why."""
    try:
        return [_pull(node) for node in _pages(gh, repo)]
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        warn(f"the one listing of every open pull request of {repo} could not be used; reading them one by one "
             f"({type(error).__name__}: {error})")
        return None
