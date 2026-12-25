"""The open theme trackers' open sections, read by the trackers' own readers.

Reads: the open-issue listing, the trackers' comments ten trackers to a query, and the parents' merge dates fifty to a
query. A tracker that cannot be read is one named line beside the others; a listing that fails raises.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from _deferral_theme_close import SectionState
from _deferral_theme_sections import Section, ThemeSectionError, tracker_theme
from _own_pr_review_state_manifest import ManifestError, section_originals
from _theme_void_bodies import void_checked_section_state
from issue_flow import gh_read
from issue_flow.model import Issue, IssueReadError

from .batches import UNREADABLE, place_of
from .config import Settings
from .model import DrainError, OpenSection, SectionReadError, tracker_name

LABEL: Final = "deferred-medium"
PARENTS_PER_QUERY: Final = 50
_OWNER: Final = re.compile(r"(?m)^owner:[ \t]*(.+?)[ \t]*$")
_NOT_FOUND: Final = ("NOT_FOUND", "Could not resolve")


@dataclass(frozen=True)
class Access:
    """How GitHub is read: the board passes its counted readers, the command its own."""

    repo: str
    graphql: gh_read.GraphQL
    permission_for: Callable[[str], str]
    run_gh: Callable[[list[str]], str]


@dataclass(frozen=True)
class Tracker:
    number: int
    theme: str
    state: SectionState
    #: When each comment was posted, in posting order: ``Section.index`` counts in it.
    posted: tuple[datetime, ...]


def _talked(access: Access, issues: Sequence[Issue], unread: list[str]) -> list[Issue]:
    """The trackers with every comment; one that cannot be read whole becomes a line of *unread*."""
    found: list[Issue] = []
    for start in range(0, len(issues), gh_read.COMMENT_BATCH):
        batch = issues[start:start + gh_read.COMMENT_BATCH]
        try:
            listed = gh_read.with_comments(access.repo, batch, access.graphql)
        except IssueReadError as exc:
            unread += [f"{tracker_name(issue.number)}: {exc}" for issue in batch]
            continue
        for issue in listed:
            try:
                whole = len(issue.comments) >= issue.comment_count
                found.append(issue if whole else gh_read.with_whole_thread(access.repo, issue, access.graphql))
            except IssueReadError as exc:
                unread.append(f"{tracker_name(issue.number)}: {exc}")
    return found


def _tracker(access: Access, issue: Issue, theme: str) -> Tracker:
    rows = [{"author": {"login": comment.author}, "body": comment.body, "createdAt": comment.created_at.isoformat()}
            for comment in issue.comments]
    state = void_checked_section_state(rows, access.permission_for, run_gh=access.run_gh, repo=access.repo,
                                       tracker=issue.number)
    return Tracker(issue.number, theme, state, tuple(sorted(comment.created_at for comment in issue.comments)))


def read_trackers(access: Access) -> tuple[list[Tracker], list[str], int]:
    """The readable theme trackers, a line per unreadable one, and how many open trackers have one parent each."""
    try:
        open_now = gh_read.open_issues(access.repo, access.graphql)
    except IssueReadError as exc:
        raise DrainError(f"the open issues of {access.repo} cannot be listed: {exc}") from exc
    themes = {issue.number: theme for issue in open_now if (theme := tracker_theme(issue.title, issue.body))}
    per_parent = sum(1 for issue in open_now if issue.number not in themes and LABEL in issue.labels)
    trackers: list[Tracker] = []
    unread: list[str] = []
    for issue in _talked(access, [issue for issue in open_now if issue.number in themes], unread):
        try:
            trackers.append(_tracker(access, issue, themes[issue.number]))
        except ThemeSectionError as exc:
            unread.append(f"{tracker_name(issue.number)}: {' '.join(str(exc).split())}")
    return trackers, unread, per_parent


def _merged(access: Access, parents: Sequence[int]) -> dict[int, datetime | None]:
    """One query's parents. GitHub fails a whole query over one number that does not exist, so such a query is asked
    again in halves until that number stands alone, and it then has no entry."""
    fields = " ".join(f"p{n}:issueOrPullRequest(number:{n}){{__typename ... on PullRequest{{mergedAt}}}}"
                      for n in parents)
    query = ("query($owner:String!,$name:String!){rateLimit{cost} repository(owner:$owner,name:$name){"
             f"{fields}}}}}")
    try:
        answer = gh_read.as_object(access.graphql(query, gh_read.repo_vars(access.repo)).get("repository"), "parents")
    except IssueReadError as exc:
        if not any(mark in str(exc) for mark in _NOT_FOUND):
            raise DrainError(f"the parents' merge dates of {access.repo} cannot be read: {exc}") from exc
        if len(parents) == 1:
            return {}
        half = len(parents) // 2
        return {**_merged(access, parents[:half]), **_merged(access, parents[half:])}
    found: dict[int, datetime | None] = {}
    for number in parents:
        node = answer.get(f"p{number}")
        if isinstance(node, dict) and node.get("__typename") == "PullRequest":
            merged = node.get("mergedAt")
            found[number] = gh_read.as_instant(merged, f"#{number} mergedAt") if merged else None
    return found


def merge_dates(access: Access, trackers: Sequence[Tracker]) -> dict[int, datetime | None]:
    """Each open section's parent and when it merged (``None``: not yet); a number that is no pull request has none."""
    parents = sorted({section.parent for tracker in trackers for section in tracker.state.open_sections})
    found: dict[int, datetime | None] = {}
    for start in range(0, len(parents), PARENTS_PER_QUERY):
        found |= _merged(access, parents[start:start + PARENTS_PER_QUERY])
    return found


def open_section(tracker: Tracker, ordinal: int, section: Section, merged: Mapping[int, datetime | None],
                 settings: Settings) -> OpenSection:
    """One open section as it is batched; findings that cannot be parsed stay named on it, never dropped."""
    if section.parent not in merged:
        raise SectionReadError(f"its parent #{section.parent} is not a pull request")
    try:
        originals, unreadable = section_originals(section, ordinal), ""
    except ManifestError as exc:
        originals, unreadable = [], " ".join(str(exc).split())[:300]
    line = _OWNER.search(section.body)
    at = merged[section.parent]
    place = UNREADABLE if unreadable else place_of((o["file"] for o in originals), settings.deep_roots)
    return OpenSection(
        tracker=tracker.number, theme=tracker.theme, parent=section.parent, source_sha=section.source_sha,
        owner=settings.owner_of(line.group(1) if line else "", tracker.theme),
        aged_from=at or tracker.posted[section.index], parent_merged=at is not None, place=place,
        findings=tuple(o["text"] for o in originals), size=len(section.body.encode()), unreadable=unreadable)
