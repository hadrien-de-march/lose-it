"""Whether a section on a CLOSED theme tracker is repaired on the default branch, read from what GitHub records.

The Medium Defer Watchdog ticks only the sections a review graded. A reviewer that grades no original leaves the
sections of a ``Refs`` follow-up unticked, so such a tracker is closed by hand once its repairs are merged. BEFORE, the
recovery read that close as a dropped deferral and filed each section again, on a new tracker, with its repair merged.

:func:`merged_repair` finds that repair. All of this must hold, and a comment never counts:

* the tracker's timeline shows a pull request of the same repository that was merged after the section was posted;
* its body's prose names the section's parent on its ``Sections:`` line, and the tracker with ``Refs`` or a closing
  keyword (the grammar of the tick, ``partial_tracker_numbers``, and of the closing commit, ``names_issue``);
* it was merged into the default branch, which still contains its merge commit;
* neither a commit that landed there since nor a merged pull request that references it reverts it (:func:`reverts`).

In doubt there is no repair: an answer that cannot be read, or a commit list shorter than its own count, is printed
and the section is filed as if nothing had been found. A revert whose texts name neither the number, the title nor the
merge commit of what it takes back cannot be seen here.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping
from typing import NamedTuple

from _deferral_theme_close import body_prose, declared_sections
from _deferral_theme_sections import Section, ThemeSectionError
from _theme_inventory_scope import partial_tracker_numbers
from _tracker_commit_close import merged_into_default_branch, names_issue

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._mdw_config import GhRunner, _gh_json
from codex_own_pr._tracker_listing import TrackerListingError, json_pages

_REVERT_RE = re.compile(r"\brevert", re.IGNORECASE)
_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
#: One array per page of a comparison: its status, how many commits it counts in all, and this page's messages.
_COMPARE_JQ = "[.status, .total_commits, [.commits[].commit.message]]"


class _Merged(NamedTuple):
    """A merged pull request, as a timeline's cross-reference shows it."""

    number: int
    title: str
    body: str
    merged_at: str


def same_findings(section_body: str, expected_lines: list[str]) -> bool:
    """Whether a section comment records exactly ``expected_lines``: the text after its ``owner:`` /
    ``**Source SHA:**`` block, as ``render_section`` writes it (line endings normalised)."""
    parts = section_body.replace("\r\n", "\n").strip("\n").split("\n\n", 2)
    return len(parts) == 3 and parts[2].strip("\n") == "\n".join(expected_lines).strip("\n")


def merged_repair(run_gh: GhRunner, *, repo: str, tracker: int, row: Mapping[str, object], section: Section
                  ) -> int | None:
    """The merged pull request that repaired *section* of the closed theme tracker *tracker* (its ``gh issue view``
    *row*), else ``None``; what was found, or why it could not be read, is printed."""
    what = f"theme tracker #{tracker}, section of #{section.parent}"
    try:
        for pull in _merged_references(run_gh, repo, tracker):
            if (pull.merged_at > _posted_at(row, section) and _names(pull.body, repo, tracker, section.parent)
                    and _stands(run_gh, repo, pull)):
                print(f"medium-defer-watchdog: {what}: repaired by merged PR #{pull.number}")
                return pull.number
    except (OrchestrateDeferError, ThemeSectionError, TrackerListingError) as exc:
        print(f"medium-defer-watchdog: {what}: no repair can be proven, so it counts as open: {exc}", file=sys.stderr)
    return None


def _posted_at(row: Mapping[str, object], section: Section) -> str:
    """When *section* was posted: its index counts the tracker's comments in posting order."""
    comments = row.get("comments")
    times = sorted(str(c["createdAt"]) for c in comments) if isinstance(comments, list) else []
    if section.index >= len(times):
        raise OrchestrateDeferError(f"comment {section.index} is missing from the {len(times)} comment(s) read")
    return times[section.index]


def _names(body: str, repo: str, tracker: int, parent: int) -> bool:
    """Whether a pull request's *body* names *tracker* and, on its ``Sections:`` line, *parent*."""
    named = tracker in partial_tracker_numbers(body) or names_issue(
        body_prose(body), issue_repo=repo, issue_number=tracker, text_repo=repo)
    return named and parent in (declared_sections(body) or ())


def _merged_references(run_gh: GhRunner, repo: str, number: int) -> list[_Merged]:
    """Every merged pull request of *repo* that references ``#number``: one read of its timeline, every page."""
    where = f"the timeline of {repo}#{number}"
    raw = run_gh(["api", f"repos/{repo}/issues/{number}/timeline?per_page=100", "--paginate"])
    events = [event for page in json_pages(raw, where) for event in page]
    return [pull for pull in (_merged_reference(event, repo, where) for event in events) if pull is not None]


def _merged_reference(event: object, repo: str, where: str) -> _Merged | None:
    """The merged pull request of *repo* behind a ``cross-referenced`` *event*; ``None`` for any other event."""
    if not isinstance(event, Mapping):
        raise OrchestrateDeferError(f"{where} holds an event that is not an object: {event!r:.160}")
    if event.get("event") != "cross-referenced":
        return None
    source = event.get("source")
    issue = source.get("issue") if isinstance(source, Mapping) else None
    repository = issue.get("repository") if isinstance(issue, Mapping) else None
    if not isinstance(issue, Mapping) or not isinstance(repository, Mapping):
        raise OrchestrateDeferError(f"{where} holds a reference with no source issue: {event!r:.160}")
    pull, home = issue.get("pull_request"), repository.get("full_name")
    if pull is None:
        return None
    if not isinstance(home, str) or not home:
        raise OrchestrateDeferError(f"{where} holds a pull request with no repository name: {event!r:.160}")
    if home.lower() != repo.lower():
        return None
    merged_at = pull.get("merged_at", 0) if isinstance(pull, Mapping) else 0
    if merged_at is None:
        return None
    number, title, body = issue.get("number"), issue.get("title"), issue.get("body", 0)
    body = "" if body is None else body
    if (type(number) is not int or not isinstance(title, str) or not isinstance(body, str)
            or not isinstance(merged_at, str)):
        raise OrchestrateDeferError(f"{where} holds a pull request with no number, title, body or merge date: "
                                    f"#{number!r:.40}")
    return _Merged(number, title, body, merged_at)


def _stands(run_gh: GhRunner, repo: str, pull: _Merged) -> bool:
    """Whether *pull* went into the default branch, is still in it, and nothing there reverts it."""
    where = f"{repo}#{pull.number}"
    row = _gh_json(run_gh, ["api", f"repos/{repo}/pulls/{pull.number}"])
    base, sha = (row.get("base"), row.get("merge_commit_sha")) if isinstance(row, Mapping) else (None, None)
    if not isinstance(row, Mapping) or not isinstance(base, Mapping) or not isinstance(sha, str) or len(sha) < 40:
        raise OrchestrateDeferError(f"{where}: no readable base and merge commit: {row!r:.160}")
    if not merged_into_default_branch(row):
        return False
    landed = _messages_since(run_gh, repo, sha, str(base.get("ref")))
    if landed is None or any(reverts(message, pull.number, pull.title, sha) for message in landed):
        return False
    return not any(reverts(f"{later.title}\n\n{later.body}", pull.number, pull.title, sha)
                   for later in _merged_references(run_gh, repo, pull.number))


def _messages_since(run_gh: GhRunner, repo: str, sha: str, branch: str) -> list[str] | None:
    """The message of every commit on *branch* after *sha*, or ``None`` when *branch* does not contain *sha*."""
    where = f"the comparison of {repo}@{sha[:12]} with {branch}"
    raw = run_gh(["api", f"repos/{repo}/compare/{sha}...{branch}?per_page=100", "--paginate", "--jq", _COMPARE_JQ])
    messages: list[str] = []
    totals: set[int] = set()
    for page in json_pages(raw, where):
        status, total, texts = page if len(page) == 3 else (None, None, None)
        if (not isinstance(status, str) or type(total) is not int or not isinstance(texts, list)
                or not all(isinstance(text, str) for text in texts)):
            raise OrchestrateDeferError(f"{where} holds a page with no status, count or messages: {page!r:.160}")
        if status not in ("ahead", "identical"):
            return None
        totals.add(total)
        messages += texts
    if totals != {len(messages)}:
        raise OrchestrateDeferError(f"{where} gave {len(messages)} commit(s) where it counts {sorted(totals)}")
    return messages


def reverts(text: str, number: int, title: str, sha: str) -> bool:
    """Whether a paragraph of *text* speaks of a revert and names the pull request: its number, its web address, its
    title or its merge commit. Wide on purpose: a wrong yes files a section again, a wrong no drops its findings."""
    for paragraph in re.split(r"\n\s*\n", text):
        if _REVERT_RE.search(paragraph) and (
                re.search(rf"(?:#|/pull/|/issues/){number}\b", paragraph) or (title and title in paragraph)
                or any(sha.lower().startswith(found) for found in _SHA_RE.findall(paragraph.lower()))):
            return True
    return False
