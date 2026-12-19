"""PR snapshot capture and fingerprinting for the own-pr daemon.

Fetches GitHub PR metadata via ``gh`` CLI, computes deterministic
fingerprints for change detection, and detects escalation comments.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from typing import Any

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr._snapshot_escalations import has_decided_sentinel_after as has_decided_sentinel_after
from codex_own_pr._snapshot_escalations import latest_escalation_comment as latest_escalation_comment
from codex_own_pr._snapshot_escalations import latest_escalation_full_comment as latest_escalation_full_comment
from codex_own_pr._snapshot_escalations import summarize_user_decision_body as summarize_user_decision_body
from codex_own_pr._snapshot_escalations import unanswered_escalation_for_open_pr as unanswered_escalation_for_open_pr
from codex_own_pr._snapshot_parse import _flatten_paginated_items as _flatten_paginated_items
from codex_own_pr._snapshot_parse import _parse_checks as _parse_checks
from codex_own_pr._snapshot_parse import _parse_comments as _parse_comments
from codex_own_pr._snapshot_parse import _parse_review_comments as _parse_review_comments
from codex_own_pr._snapshot_parse import _parse_review_threads as _parse_review_threads
from codex_own_pr._snapshot_parse import _parse_reviews as _parse_reviews
from codex_own_pr._snapshot_parse import _review_thread_nodes as _review_thread_nodes
from codex_own_pr._snapshot_parse import compute_fingerprint as compute_fingerprint
from codex_own_pr._snapshot_responses import _decision_headline_from_first_line as _decision_headline_from_first_line
from codex_own_pr._snapshot_responses import _has_external_response_between as _has_external_response_between
from codex_own_pr._snapshot_responses import has_external_response_after as has_external_response_after

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.


@dataclass(frozen=True)
class PRSnapshot:
    """Immutable point-in-time capture of a pull request's state."""

    number: int
    state: str  # OPEN, CLOSED, MERGED
    is_draft: bool
    head_oid: str
    url: str
    review_decision: str
    merge_state_status: str
    # ``head_ref`` is the head branch name (``gh pr view --json
    # headRefName``). Defaults to "" for snapshot fixtures that
    # predate hstack#442; the daemon-status code that uses it must
    # tolerate the empty string.
    head_ref: str = ""
    checks: list[dict[str, str]] = field(default_factory=list)
    reviews: list[dict[str, str]] = field(default_factory=list)
    comments: list[dict[str, str]] = field(default_factory=list)
    review_comments: list[dict[str, str]] = field(default_factory=list)
    review_threads: list[dict[str, str]] = field(default_factory=list)

    @property
    def is_terminal(self) -> bool:
        """True when the PR is MERGED or CLOSED."""
        return self.state in ("MERGED", "CLOSED")

    @property
    def is_actionable(self) -> bool:
        """True when the PR is open and not a draft."""
        return self.state == "OPEN" and not self.is_draft


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _run_gh(args: list[str]) -> str:
    """Run a ``gh`` CLI command and return stdout.

    Uses the cached wrapper (``gh-cached``) when present on PATH so
    concurrent daemons share one snapshot per TTL window. Falls back
    to direct ``gh`` when the wrapper is absent.
    """
    command = [gh_executable(), *args]
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "gh command failed: "
            f"command={command!r} exit_code={result.returncode} "
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    return result.stdout


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


_GRAPHQL_REVIEW_THREADS = """
query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $endCursor) {
        nodes {
          id
          path
          isResolved
          isOutdated
          comments(first: 100) {
            pageInfo {
              hasNextPage
              endCursor
            }
            nodes {
              id
              author {
                login
              }
              body
              publishedAt
              updatedAt
            }
          }
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
  }
}
"""

# Used to follow the inner ``comments`` connection on any thread that
# returned more than 100 comments in the initial paginated query above.
# Outer ``--paginate`` only follows the outer ``reviewThreads`` cursor,
# so per-thread overflow has to be paged in explicitly to avoid silently
# truncating long review-and-reply chains.
_GRAPHQL_THREAD_COMMENTS = """
query($threadId: ID!, $endCursor: String) {
  node(id: $threadId) {
    ... on PullRequestReviewThread {
      comments(first: 100, after: $endCursor) {
        pageInfo {
          hasNextPage
          endCursor
        }
        nodes {
          id
          author {
            login
          }
          body
          publishedAt
          updatedAt
        }
      }
    }
  }
}
"""


def _fetch_thread_comments_overflow(
    thread_id: str, after_cursor: str
) -> list[dict[str, Any]]:
    """Fetch every additional comment on a single review thread.

    Returns the flat list of comment nodes that follow ``after_cursor``,
    paginated until ``hasNextPage`` is false. Each invocation issues one
    or more ``gh api graphql`` calls scoped to a single thread node.
    """
    extra: list[dict[str, Any]] = []
    cursor = after_cursor
    while True:
        raw = _run_gh([
            "api", "graphql",
            "-F", f"threadId={thread_id}",
            "-F", f"endCursor={cursor}",
            "-f", f"query={_GRAPHQL_THREAD_COMMENTS}",
        ])
        payload = json.loads(raw)
        comments_block = (
            (payload.get("data") or {})
            .get("node", {})
            .get("comments", {})
        ) or {}
        extra.extend(comments_block.get("nodes") or [])
        page_info = comments_block.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = _advanced_cursor(thread_id, cursor, page_info.get("endCursor") or "")
    return extra


def _advanced_cursor(thread_id: str, cursor: str, next_cursor: str) -> str:
    """``next_cursor``, refusing a page that claims more but did not move."""
    if not next_cursor or next_cursor == cursor:
        # GraphQL claims ``hasNextPage`` but the cursor didn't
        # advance — would spin forever or, worse, return a
        # silently-truncated comment chain that the caller treats
        # as the full snapshot. Per CLAUDE.md "fail more — no
        # hidden failures", raise so the caller knows the snapshot
        # is incomplete instead of acting on a partial view.
        # hstack#71 item 7 (KLLM consumer patch backport).
        raise RuntimeError(
            "GitHub review thread comments pagination did not advance: "
            f"thread_id={thread_id!r} cursor={cursor!r} "
            f"next_cursor={next_cursor!r}. Refusing to return a truncated "
            "PR snapshot."
        )
    return next_cursor


def _enrich_thread_pages_with_overflow_comments(
    threads_pages: list[dict[str, Any]],
) -> None:
    """Mutate ``threads_pages`` so each thread carries its full comment
    chain, fetching extra pages for any thread whose initial page was
    truncated by the outer query's ``comments(first: 100)`` cap.
    """
    for page in threads_pages:
        for node in _review_thread_nodes(page):
            comments_block = node.get("comments") or {}
            page_info = comments_block.get("pageInfo") or {}
            if not page_info.get("hasNextPage"):
                continue
            after = page_info.get("endCursor") or ""
            if not after:
                continue
            extra = _fetch_thread_comments_overflow(
                str(node.get("id", "")), after
            )
            existing = list(comments_block.get("nodes") or [])
            existing.extend(extra)
            comments_block["nodes"] = existing
            # Mark fully consumed so the parser cannot be misled.
            page_info["hasNextPage"] = False
            page_info["endCursor"] = ""


def fetch_snapshot(pr_ref: int | str) -> PRSnapshot:
    """Fetch a PR snapshot from GitHub via ``gh`` CLI + GraphQL.

    Parameters
    ----------
    pr_ref:
        PR number or URL understood by ``gh pr view``.
    """
    fields = (
        "number,url,state,isDraft,headRefOid,headRefName,"
        "reviewDecision,mergeStateStatus,"
        "statusCheckRollup,latestReviews,comments"
    )
    pr_raw = json.loads(_run_gh(["pr", "view", str(pr_ref), "--json", fields]))

    # Repo owner/name for GraphQL query
    repo_full = json.loads(_run_gh(["repo", "view", "--json", "nameWithOwner"]))["nameWithOwner"]
    repo_owner, repo_name = repo_full.split("/", 1)
    pr_number = int(pr_raw["number"])
    review_comments_raw = _fetch_review_comments(repo_owner, repo_name, pr_number)
    threads_pages = _fetch_review_thread_pages(repo_owner, repo_name, pr_number)
    return PRSnapshot(
        number=pr_number,
        state=pr_raw.get("state", ""),
        is_draft=bool(pr_raw.get("isDraft", False)),
        head_oid=pr_raw.get("headRefOid", ""),
        url=pr_raw.get("url", ""),
        review_decision=pr_raw.get("reviewDecision", ""),
        merge_state_status=pr_raw.get("mergeStateStatus", ""),
        head_ref=pr_raw.get("headRefName") or "",
        checks=_parse_checks(pr_raw.get("statusCheckRollup") or []),
        reviews=_parse_reviews(pr_raw.get("latestReviews") or []),
        comments=_parse_comments(pr_raw.get("comments") or []),
        review_comments=_parse_review_comments(review_comments_raw),
        review_threads=_parse_review_threads(threads_pages),
    )


def _fetch_review_comments(repo_owner: str, repo_name: str, pr_number: int) -> list[dict[str, Any]]:
    review_comments_pages = json.loads(
        _run_gh(
            [
                "api",
                "--paginate",
                "--slurp",
                f"repos/{repo_owner}/{repo_name}/pulls/{pr_number}/comments",
            ]
        )
    )
    return _flatten_paginated_items(review_comments_pages)


def _fetch_review_thread_pages(repo_owner: str, repo_name: str, pr_number: int) -> list[dict[str, Any]]:
    """Every reviewThreads page (GraphQL, paginated), each thread's comments fully paged in."""
    threads_raw_str = _run_gh([
        "api", "graphql", "--paginate", "--slurp",
        "-F", f"owner={repo_owner}",
        "-F", f"repo={repo_name}",
        "-F", f"number={pr_number}",
        "-f", f"query={_GRAPHQL_REVIEW_THREADS}",
    ])
    threads_pages: list[dict[str, Any]] = json.loads(threads_raw_str)
    # Outer pagination follows the reviewThreads cursor only; threads
    # with more than 100 comments need their inner comments connection
    # paged in explicitly so the chain walker in
    # ``has_external_response_after`` cannot miss a sandwiched reply
    # past the first-page boundary.
    _enrich_thread_pages_with_overflow_comments(threads_pages)
    return threads_pages


