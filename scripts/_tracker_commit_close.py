"""Which merged PR closed an issue through a COMMIT, when GitHub links none (hstack#1677, QTP #24276).

GitHub fills an issue's ``closedByPullRequestsReferences`` only when the closing keyword sits in a PR BODY. A
keyword in the PR TITLE reaches the squash COMMIT MESSAGE instead: GitHub then closes the issue by that commit,
records the commit on the issue's ``closed`` timeline event, and leaves the connection EMPTY. Measured on QTP
#23379 (2026-12-08): closed by commit ``9151ef08f5``, the squash of merged PR #24478 "Fix #23379: ...", with an
empty connection, so the merge gate refused QTP #24276 as a "manual or non-PR close".

:func:`commit_closing_prs` is the ONE reading every deferral check shares (the merge gate, the MEDIUM-defer
watchdog, the theme-tracker recovery). It accepts a PR only when all hold:

* the issue's LAST ``closed`` event names a commit (no commit is a manual close: nothing);
* GitHub associates that commit with the PR (``commits/{sha}/pulls``), and the PR is MERGED;
* the PR merged into its repository's default branch (a PR into another branch lands no fix on the base);
* its title or body, else the commit message, names the issue with a closing keyword (a commit that only
  mentions the issue, or closes another one, proves nothing about this one).

A lookup that fails or answers garbage raises :class:`CommitCloseError`, never "manual close": a CLOSED issue
always has a closed event, so a blank answer is a failed read. The merge gate and the theme recovery read the
commit only when the connection is empty; the per-parent watchdog also reads it when linked PRs exist but none
discharges the current review (a linked fixer opened before it).

Stdlib only: the merge gate loads this file from beside itself, never from an installed package.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import NamedTuple

#: ``run_gh(argv)`` returns gh's stdout and raises on a failed call (each caller passes its own runner).
GhRunner = Callable[[list[str]], str]

#: The whole closed event, never a ``{commit_id, commit_url}`` projection: jq fills an absent key with null, which
#: would read a malformed event as a manual close.
CLOSED_EVENT_JQ = '.[] | select(.event == "closed")'
COMMIT_URL_REPO_RE = re.compile(r"/repos/([^/]+/[^/]+)/commits/")
_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")  # a full SHA-1 or SHA-256 object id
_KEYWORDS = r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)"


class CommitCloseError(RuntimeError):
    """A closure read failed or answered something unreadable; the caller refuses rather than guess."""


class CommitClose(NamedTuple):
    """A merged PR whose commit closed the issue."""

    repo: str
    number: int
    sha: str

    def render(self) -> str:
        return f"closed by merged PR {self.repo}#{self.number} (commit {self.sha[:7]})"


def names_issue(text: str, *, issue_repo: str, issue_number: int, text_repo: str) -> bool:
    """Whether *text* (written in *text_repo*) closes ``issue_repo#issue_number`` with a closing keyword."""
    full = re.escape(issue_repo)
    refs = [rf"{full}#{issue_number}", rf"https://github\.com/{full}/issues/{issue_number}"]
    if text_repo.lower() == issue_repo.lower():
        refs.append(rf"#{issue_number}")
    pattern = rf"(?i)(?<![\w/]){_KEYWORDS}\s*:?\s+(?:{'|'.join(refs)})(?!\d)"
    return re.search(pattern, text or "") is not None


def closed_event_commit(run_gh: GhRunner, *, repo: str, issue_number: int) -> tuple[str, str] | None:
    """``(commit_repo, sha)`` of the issue's last ``closed`` event, or None when it carries no commit."""
    endpoint = f"repos/{repo}/issues/{issue_number}/timeline?per_page=100"
    where = f"closed-event timeline lookup for {repo}#{issue_number}"
    try:
        raw = run_gh(["api", "--paginate", "--jq", CLOSED_EVENT_JQ, endpoint])
        events = [json.loads(line) for line in raw.splitlines() if line.strip()]
    except Exception as exc:  # each caller's runner raises its own type; re-raised, never swallowed
        raise CommitCloseError(f"{where} failed: {exc}") from exc
    if not events or not isinstance(events[-1], dict):
        raise CommitCloseError(f"{where} failed: no readable closed event in {raw[:200]!r}")
    if "commit_id" not in events[-1]:
        raise CommitCloseError(f"{where} returned a closed event with no commit_id field: {str(events[-1])[:200]!r}")
    sha = events[-1]["commit_id"]
    if sha is None:
        return None
    if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
        raise CommitCloseError(f"{where} returned an invalid commit_id {sha!r:.80}")
    # A keyword in another repo's commit can close this issue: the commit lives where its URL says.
    url_match = COMMIT_URL_REPO_RE.search(str(events[-1].get("commit_url") or ""))
    return (url_match.group(1) if url_match else repo), sha


def _read_json(run_gh: GhRunner, argv: list[str], where: str) -> object:
    try:
        return json.loads(run_gh(argv))
    except Exception as exc:  # each caller's runner raises its own type; re-raised, never swallowed
        raise CommitCloseError(f"{where} failed: {exc}") from exc


def associated_prs(run_gh: GhRunner, *, commit_repo: str, sha: str) -> list[Mapping[str, object]]:
    """The raw ``commits/{sha}/pulls`` rows (REST: number, title, body, merged_at, base)."""
    where = f"PR lookup for closing commit {commit_repo}@{sha}"
    endpoint = f"repos/{commit_repo}/commits/{sha}/pulls?per_page=100"
    rows = _read_json(run_gh, ["api", "-H", "Accept: application/vnd.github+json", endpoint], where)
    if not isinstance(rows, list):
        raise CommitCloseError(f"{where} returned non-list {str(rows)[:200]!r}")
    bad = [index for index, row in enumerate(rows) if not isinstance(row, Mapping)]
    if bad:
        raise CommitCloseError(f"{where} returned unreadable row(s) at index {bad}: {str(rows)[:200]!r}")
    return [row for row in rows if isinstance(row, Mapping)]


def merged_into_default_branch(row: Mapping[str, object]) -> bool:
    """Whether a REST PR row is merged into its repository's default branch."""
    base = row.get("base")
    base_repo = base.get("repo") if isinstance(base, Mapping) else None
    if not isinstance(base, Mapping) or not isinstance(base_repo, Mapping):
        return False
    default = str(base_repo.get("default_branch") or "")
    return bool(row.get("merged_at")) and bool(default) and base.get("ref") == default


def commit_message(run_gh: GhRunner, *, commit_repo: str, sha: str) -> str:
    """The commit message of ``commit_repo@sha``."""
    where = f"commit message lookup for {commit_repo}@{sha}"
    answer = _read_json(run_gh, ["api", f"repos/{commit_repo}/commits/{sha}"], where)
    commit = answer.get("commit") if isinstance(answer, Mapping) else None
    message = commit.get("message") if isinstance(commit, Mapping) else None
    if not isinstance(message, str):
        raise CommitCloseError(f"{where} answered no commit message: {str(answer)[:200]!r}")
    return message


def commit_closing_prs(run_gh: GhRunner, *, repo: str, issue_number: int) -> list[CommitClose]:
    """The merged PRs into the default branch whose commit closed ``repo#issue_number`` and that name it with a
    closing keyword (title, body or commit message). Empty for a manual close; a failed read raises."""
    found = closed_event_commit(run_gh, repo=repo, issue_number=issue_number)
    if found is None:
        return []
    commit_repo, sha = found
    merged = [row for row in associated_prs(run_gh, commit_repo=commit_repo, sha=sha)
              if merged_into_default_branch(row) and _is_number(row.get("number"))]
    def names(text: str) -> bool:
        return names_issue(text, issue_repo=repo, issue_number=issue_number, text_repo=commit_repo)

    keyed = [row for row in merged if names(f"{row.get('title') or ''}\n{row.get('body') or ''}")]
    if not keyed and merged and names(commit_message(run_gh, commit_repo=commit_repo, sha=sha)):
        keyed = merged
    return [CommitClose(commit_repo, int(str(row["number"])), sha) for row in keyed]


def _is_number(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)
