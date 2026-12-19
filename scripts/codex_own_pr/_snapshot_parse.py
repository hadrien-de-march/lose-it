"""Pure parsers and the change fingerprint for a PR snapshot (split out of snapshots, which re-exports
every name here; #1489).
"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from codex_own_pr._snapshot_responses import (
    _decision_headline_from_first_line,
    _is_quote_only_malformed_decision_body,
)

if TYPE_CHECKING:
    from codex_own_pr.snapshots import PRSnapshot



def _parse_checks(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalise statusCheckRollup entries.

    ``detailsUrl`` is preserved (Phase 3d) so the CI-failure classifier
    can extract the GitHub Actions run-id without a second gh probe.
    Older fixtures without the field land here as empty strings — safe
    for all callers that look up by key.
    """
    checks: list[dict[str, str]] = []
    for item in raw:
        typename = item.get("__typename", "")
        if typename == "CheckRun":
            checks.append({
                "type": typename,
                "name": item.get("name", ""),
                "status": item.get("status", ""),
                "conclusion": item.get("conclusion", ""),
                "detailsUrl": item.get("detailsUrl", ""),
            })
        elif typename == "StatusContext":
            checks.append({
                "type": typename,
                "name": item.get("context", ""),
                "status": "COMPLETED",
                "conclusion": item.get("state", ""),
                "detailsUrl": item.get("targetUrl", ""),
            })
    return checks


def _parse_reviews(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalise latestReviews entries."""
    reviews: list[dict[str, str]] = []
    for item in raw:
        author = (item.get("author") or {}).get("login", "")
        reviews.append({
            "author": author,
            "state": item.get("state", ""),
            "submittedAt": item.get("submittedAt", ""),
        })
    return reviews


def _parse_comments(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalise PR-level comments."""
    comments: list[dict[str, str]] = []
    for item in raw:
        body = item.get("body", "")
        author = (item.get("author") or {}).get("login", "")
        comments.append({
            "id": str(item.get("id", "")),
            "author": author,
            "publishedAt": item.get("publishedAt", ""),
            "updatedAt": item.get("updatedAt", ""),
            "body": body,
        })
    return comments


def _parse_review_comments(raw: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalise inline review comments from ``gh pr view --json reviewComments``."""
    review_comments: list[dict[str, str]] = []
    for item in raw:
        review_comments.append(
            {
                "id": str(item.get("id", "")),
                "author": str(
                    (item.get("user") or item.get("author") or {}).get("login", "")
                ),
                "path": str(item.get("path", "")),
                "inReplyTo": str(
                    item.get("in_reply_to_id", item.get("inReplyToId", "")) or ""
                ),
                "updatedAt": str(
                    item.get("updated_at", item.get("updatedAt", "")) or ""
                ),
            }
        )
    return review_comments


def _parse_review_threads(
    pages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Extract review thread nodes from paginated GraphQL responses.

    Each emitted thread record preserves the full reply chain under
    ``comments`` (newest-last). The previous implementation only kept the
    latest comment per thread, which meant an external reviewer reply
    sandwiched between an owner block and a later owner follow-up was
    silently dropped by :func:`has_external_response_after` and left the
    daemon blocked forever.
    """
    return [_parse_review_thread(node) for page in pages for node in _review_thread_nodes(page)]


def _review_thread_nodes(page: dict[str, Any]) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = (
        page.get("data", {})
        .get("repository", {})
        .get("pullRequest", {})
        .get("reviewThreads", {})
        .get("nodes", [])
    )
    return nodes


def _parse_review_thread(node: dict[str, Any]) -> dict[str, Any]:
    comment_nodes = (node.get("comments") or {}).get("nodes") or []
    parsed_comments: list[dict[str, str]] = []
    for c in comment_nodes:
        parsed_comments.append({
            "id": str(c.get("id", "")),
            "author": ((c.get("author") or {}).get("login", "")),
            "body": c.get("body", ""),
            "publishedAt": c.get("publishedAt", ""),
            "updatedAt": c.get("updatedAt", ""),
        })
    latest_comment = parsed_comments[-1] if parsed_comments else {}
    return {
        "id": str(node.get("id", "")),
        "path": node.get("path", ""),
        "isResolved": str(node.get("isResolved", "")),
        "isOutdated": str(node.get("isOutdated", "")),
        "comments": parsed_comments,
        "latestCommentId": latest_comment.get("id", ""),
        "latestCommentAuthor": latest_comment.get("author", ""),
        "latestCommentPublishedAt": latest_comment.get("publishedAt", ""),
        "latestCommentUpdatedAt": latest_comment.get("updatedAt", ""),
    }


def _flatten_paginated_items(
    pages: list[Any],
) -> list[dict[str, Any]]:
    """Flatten ``gh api --paginate --slurp`` array pages into one item list."""
    items: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, list):
            continue
        for item in page:
            if isinstance(item, dict):
                items.append(item)
    return items


def _is_decision_marker_body(body: str) -> bool:
    marker = _decision_headline_from_first_line(body)
    if marker is None:
        return False
    _headline, malformed = marker
    return not malformed or _is_quote_only_malformed_decision_body(body)


def compute_fingerprint(snapshot: PRSnapshot) -> str:
    """Compute the legacy-compatible canonical fingerprint of meaningful PR state.

    The fingerprint excludes own escalation comments (those starting with
    ``USER DECISION REQUIRED:``) to avoid self-waking loops.
    """
    fingerprint_obj = {
        "state": snapshot.state,
        "isDraft": snapshot.is_draft,
        "headRefOid": snapshot.head_oid,
        "reviewDecision": snapshot.review_decision,
        "mergeStateStatus": snapshot.merge_state_status,
        "checks": sorted(
            snapshot.checks,
            key=lambda x: (x.get("type", ""), x.get("name", "")),
        ),
        "reviews": sorted(
            snapshot.reviews,
            key=lambda x: (
                x.get("submittedAt", ""),
                x.get("author", ""),
                x.get("state", ""),
            ),
        ),
        "comments": _fingerprint_comments(snapshot.comments),
        "reviewComments": _fingerprint_review_comments(snapshot.review_comments),
        "reviewThreads": _fingerprint_threads(snapshot.review_threads),
    }
    return json.dumps(fingerprint_obj, sort_keys=True, separators=(",", ":"))


def _fingerprint_comments(comments: list[dict[str, str]]) -> list[dict[str, str]]:
    """Sorted comments, excluding escalation comments and hashing bodies."""
    comments_sorted: list[dict[str, str]] = []
    for c in comments:
        body = c.get("body", "")
        if _is_decision_marker_body(body):
            continue
        body_hash = hashlib.sha1(body.encode("utf-8")).hexdigest()
        comments_sorted.append({
            "id": c.get("id", ""),
            "author": c.get("author", ""),
            "publishedAt": c.get("publishedAt", ""),
            "updatedAt": c.get("updatedAt", ""),
            "bodyHash": body_hash,
            "bodyKind": "comment",
        })
    comments_sorted.sort(
        key=lambda x: (
            x.get("updatedAt", "") or x.get("publishedAt", ""),
            x.get("id", ""),
            x.get("author", ""),
            x.get("bodyKind", ""),
        ),
    )
    return comments_sorted


def _fingerprint_review_comments(review_comments: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(
        review_comments,
        key=lambda x: (
            x.get("updatedAt", ""),
            x.get("path", ""),
            x.get("id", ""),
            x.get("inReplyTo", ""),
            x.get("author", ""),
        ),
    )


def _fingerprint_threads(review_threads: list[dict[str, str]]) -> list[dict[str, str]]:
    # Keep the fingerprint compatible with the legacy shell payload. The
    # daemon still carries author/published-at fields separately so unblock
    # detection can inspect them without perturbing migration-era hashes.
    return sorted(
        [
            {
                "id": thread.get("id", ""),
                "path": thread.get("path", ""),
                "isResolved": thread.get("isResolved", ""),
                "isOutdated": thread.get("isOutdated", ""),
                "latestCommentId": thread.get("latestCommentId", ""),
                "latestCommentUpdatedAt": thread.get("latestCommentUpdatedAt", ""),
            }
            for thread in review_threads
        ],
        key=lambda x: (
            x.get("path", ""),
            x.get("id", ""),
            x.get("latestCommentId", ""),
            x.get("latestCommentUpdatedAt", ""),
        ),
    )
