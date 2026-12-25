"""What an evaluator may read beyond the issue itself: three facts, each a read anybody can run again.

* ``links``: the pull requests GitHub links as closing the issue (``link_reads``).
* ``board``: one board row in the archived readings (``board_reads``).
* ``tracker``: a deferral tracker's sections, seal and ticks, through hstack's own reader of that format.

A read that fails or is partial raises :class:`IssueReadError`; the closer turns it into an UNREADABLE row.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from _deferral_theme_sections import ThemeSectionError, is_theme_tracker, repo_permission
from _theme_void_bodies import void_checked_section_state
from gh_backoff import run_gh

from . import gh_read, masking
from .board_reads import Reading, row_history
from .link_reads import Links, read_links
from .model import Evaluator, Issue, IssueReadError, Source


@dataclass(frozen=True)
class TrackerState:
    sections: int
    open_sections: int
    sealed_by: int | None


@dataclass(frozen=True)
class Facts:
    links: Callable[[int], Links]
    board: Callable[[str], Sequence[Reading]]
    tracker: Callable[[Issue], TrackerState]


def is_tracker(issue: Issue) -> bool:
    """Whether hstack's own format calls the issue a theme tracker, whatever source claims it."""
    return is_theme_tracker(issue.title, issue.body)


def _gh_text(argv: list[str]) -> str:
    """The runner the tracker reader takes: ``gh``'s stdout, or an error naming the call."""
    named = f"`gh {' '.join(argv[:3])}`"
    try:
        done = run_gh(["gh", *argv], timeout=gh_read.GH_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ThemeSectionError(f"{named} did not run to its end: {gh_read.cause(exc)}") from exc
    if done.returncode != 0:
        raise ThemeSectionError(f"{named} exited {done.returncode}: {masking.clip(done.stderr, 400)}")
    return done.stdout


def tracker_state(repo: str, issue: Issue, permission_for: Callable[[str], str],
                  gh_text: Callable[[list[str]], str] | None = None) -> TrackerState:
    """The tracker's state from its whole comment thread, by the reader the merge gate uses."""
    if len(issue.comments) < issue.comment_count:
        raise IssueReadError(f"tracker #{issue.number}: {len(issue.comments)} comment(s) read, GitHub counts "
                             f"{issue.comment_count}; refusing a partial thread")
    rows = [{"author": {"login": comment.author}, "body": comment.body, "createdAt": comment.created_at.isoformat(),
             "url": comment.url} for comment in issue.comments]
    try:
        state = void_checked_section_state(rows, permission_for, run_gh=gh_text or _gh_text, repo=repo,
                                           tracker=issue.number)
    except ThemeSectionError as exc:
        raise IssueReadError(str(exc)) from exc
    return TrackerState(len(state.counted), len(state.open_sections), state.sealed_by)


def _links_reader(repo: str, numbers: Sequence[int], graphql: gh_read.GraphQL) -> Callable[[int], Links]:
    read = read_links(repo, numbers, graphql)

    def links(number: int) -> Links:
        found = read.get(number)
        if found is None:
            raise IssueReadError(f"issue #{number}: its closing pull requests were not read in this run")
        if isinstance(found, IssueReadError):
            raise found
        return found

    return links


def _threads_reader(repo: str, trackers: Sequence[Issue], graphql: gh_read.GraphQL) -> Callable[[Issue], Issue]:
    """Each tracker with its whole thread: the newest comments in batches, the longer threads paged one by one. A batch
    that cannot be read makes its own trackers unreadable, with its error, and leaves the others as they were read."""
    read: dict[int, Issue | IssueReadError] = {issue.number: issue for issue in trackers if not issue.comment_count}
    talked = [issue for issue in trackers if issue.comment_count]
    for start in range(0, len(talked), gh_read.COMMENT_BATCH):
        batch = talked[start:start + gh_read.COMMENT_BATCH]
        try:
            read.update((issue.number, issue) for issue in gh_read.with_comments(repo, batch, graphql))
        except IssueReadError as exc:
            read.update((issue.number, exc) for issue in batch)

    def whole(issue: Issue) -> Issue:
        found = read.get(issue.number)
        if found is None:
            raise IssueReadError(f"tracker #{issue.number}: its comments were not read in this run")
        if isinstance(found, IssueReadError):
            raise found
        return found if len(found.comments) >= found.comment_count else gh_read.with_whole_thread(repo, found, graphql)

    return whole


def _of(pairs: Sequence[tuple[Issue, Source]], evaluator: Evaluator) -> list[Issue]:
    return [issue for issue, source in pairs if source.clears is not None and source.clears.evaluator is evaluator]


def live_facts(repo: str, pairs: Sequence[tuple[Issue, Source]], graphql: gh_read.GraphQL, now: datetime) -> Facts:
    """The facts of ONE run, read now for the issues in ``pairs``."""
    linked = [issue.number for issue in _of(pairs, Evaluator.FIXING_PR_MERGED)]
    whole = _threads_reader(repo, _of(pairs, Evaluator.TRACKER_SEALED), graphql)
    permission_for = repo_permission(repo)

    @lru_cache(maxsize=None)
    def board(row: str) -> Sequence[Reading]:
        return row_history(repo, row, now)

    def tracker(issue: Issue) -> TrackerState:
        return tracker_state(repo, whole(issue), permission_for)

    return Facts(_links_reader(repo, linked, graphql), board, tracker)
