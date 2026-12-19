"""Ledger reads and writes of the Claude review grants, one GitHub REST call each, over an ``Api``.

The transport and the token are ``claude_review_grants_ledger.py``; the rules are
``claude_review_grants_rules.py``. Every unexpected status raises :class:`Unprovable` naming the call, so
the caller fails closed. Listings go through the REST issue and label endpoints, never the search index,
which lags writes.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_review_grants_rules as rules  # noqa: E402
from claude_review_grants_ledger import (  # noqa: E402
    CREATED,
    TAKEN,
    Api,
    Response,
    Unprovable,
    field_int,
    to_comment,
    to_issue,
)


def expect(response: Response, statuses: Iterable[int], what: str) -> object:
    """The body of an answer whose status is one of ``statuses``; any other status is unprovable."""
    allowed = tuple(statuses)
    if response.status not in allowed:
        raise Unprovable("unexpected_status", f"{what} answered HTTP {response.status}, expected {allowed}")
    return response.body


def slot_labels(api: Api, ledger: str) -> list[str]:
    """Every ``crg-`` label of the ledger (one paginated labels listing)."""
    rows = api.listing(f"repos/{ledger}/labels?per_page=100")
    names = [row.get("name") for row in rows]
    return [name for name in names if isinstance(name, str) and name.startswith(rules.SLOT_PREFIX)]


def issues_by_label(api: Api, ledger: str, label: str, state: str, since: str = "") -> list[rules.Issue]:
    """The issues (never pull requests) carrying ``label`` in ``state`` (open, closed or all)."""
    query = f"labels={label}&state={state}&per_page=100" + (f"&since={since}" if since else "")
    rows = api.listing(f"repos/{ledger}/issues?{query}")
    return sorted((to_issue(row) for row in rows if "pull_request" not in row), key=lambda issue: issue.number)


def issue_comments(api: Api, ledger: str, number: int) -> list[rules.Comment]:
    """Every comment of issue ``number``, oldest first."""
    rows = api.listing(f"repos/{ledger}/issues/{number}/comments?per_page=100")
    return [to_comment(row) for row in rows]


def fetch_comment(api: Api, ledger: str, comment_id: int) -> rules.Comment | None:
    """The comment ``comment_id`` of the ledger; None when GitHub has no such comment."""
    response = api.send("GET", f"repos/{ledger}/issues/comments/{comment_id}")
    body = expect(response, (200, 404), f"GET comment {comment_id}")
    if response.status == 404:
        return None
    if not isinstance(body, dict):
        raise Unprovable("unparsable", f"GET comment {comment_id} answered no object")
    return to_comment(body)


def fetch_issue(api: Api, ledger: str, number: int) -> rules.Issue | None:
    """Issue ``number`` of the ledger; None when it does not exist."""
    response = api.send("GET", f"repos/{ledger}/issues/{number}")
    body = expect(response, (200, 404, 410), f"GET issue {number}")
    if response.status != 200:
        return None
    if not isinstance(body, dict):
        raise Unprovable("unparsable", f"GET issue {number} answered no object")
    return to_issue(body)


def approval_of(api: Api, ledger: str, approval: int) -> rules.Comment | None:
    """The approval comment ``approval`` when it passes the approval test; None otherwise."""
    comment = fetch_comment(api, ledger, approval)
    if comment is None:
        return None
    issue = fetch_issue(api, ledger, comment.issue)
    return comment if issue is not None and rules.is_approval(comment, issue.labels) else None


def _already_exists(body: object) -> bool:
    errors = body.get("errors") if isinstance(body, dict) else None
    return isinstance(errors, list) and any(isinstance(e, dict) and e.get("code") == "already_exists" for e in errors)


def create_label(api: Api, ledger: str, name: str, description: str) -> str:
    """Create label ``name``: CREATED, or TAKEN on 422 ``already_exists``; anything else is uncertain."""
    payload = {"name": name, "color": "ededed", "description": description[:100]}
    try:
        response = api.send("POST", f"repos/{ledger}/labels", payload)
    except Unprovable as exc:
        raise Unprovable("reservation_uncertain", f"creating label {name}: {exc}") from None
    if response.status == 201:
        return CREATED
    if response.status == 422 and _already_exists(response.body):
        return TAKEN
    raise Unprovable("reservation_uncertain", f"creating label {name} answered HTTP {response.status}")


def delete_label(api: Api, ledger: str, name: str) -> None:
    """Delete label ``name``; only 204 is a success."""
    expect(api.send("DELETE", f"repos/{ledger}/labels/{name}"), (204,), f"DELETE label {name}")


def post_comment(api: Api, ledger: str, number: int, body: str) -> int:
    """Post a comment on issue ``number``; its id."""
    answer = expect(api.send("POST", f"repos/{ledger}/issues/{number}/comments", {"body": body}), (201,),
                    f"POST comment on #{number}")
    if not isinstance(answer, dict):
        raise Unprovable("unparsable", f"POST comment on #{number} answered no object")
    return field_int(answer, "id")


def edit_comment(api: Api, ledger: str, comment_id: int, body: str) -> None:
    """Replace the body of comment ``comment_id``."""
    expect(api.send("PATCH", f"repos/{ledger}/issues/comments/{comment_id}", {"body": body}), (200,),
           f"PATCH comment {comment_id}")


def create_issue(api: Api, ledger: str, title: str, body: str, label: str) -> rules.Issue:
    """Open an issue carrying ``label``."""
    answer = expect(api.send("POST", f"repos/{ledger}/issues", {"title": title, "body": body, "labels": [label]}),
                    (201,), "POST issue")
    if not isinstance(answer, dict):
        raise Unprovable("unparsable", "POST issue answered no object")
    return to_issue(answer)


def close_issue(api: Api, ledger: str, number: int, reason: str) -> None:
    """Close issue ``number`` with ``reason`` (completed or not_planned)."""
    expect(api.send("PATCH", f"repos/{ledger}/issues/{number}", {"state": "closed", "state_reason": reason}), (200,),
           f"PATCH issue #{number}")
