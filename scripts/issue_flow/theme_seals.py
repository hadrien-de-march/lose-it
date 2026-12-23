"""Which open theme trackers are sealed, so that the board does not call one a duplicate of its successor.

A sealed theme tracker stays open until its follow-up merges, and the next deferral opens a successor beside it: two
open issues with one key, and nothing wrong. A tracker is sealed here exactly where the deferral tooling stops adding
sections to it, asked of that tooling's own functions, never of a copy:

* a writer's ``**Sealed by:**`` comment, a void one read past (``facts.tracker_state``);
* else any pull request GitHub links as closing it (``link_seals``), whatever the other trackers of the theme are:
  they seal in any order (founders' decision, 2026-12-22, hstack#5728).

A read that fails, or is partial, is an :class:`IssueReadError`: the tracker is then neither sealed nor unsealed.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from _deferral_theme_sections import link_seals, repo_permission, tracker_theme

from . import facts, gh_read
from .flow import board_twins
from .link_reads import read_links
from .model import Issue, IssueReadError, Source

GhRunner = Callable[[Sequence[str]], str]


def _linked(repo: str, trackers: Sequence[Issue], graphql: gh_read.GraphQL) -> set[int]:
    """The *trackers* a closing pull request seals. One closed without merging links nothing, as GitHub's own default
    list leaves it out of what the deferral tooling reads."""
    sealed: set[int] = set()
    for number, links in read_links(repo, [issue.number for issue in trackers], graphql).items():
        if isinstance(links, IssueReadError):
            raise IssueReadError(f"theme tracker #{number}: {links}") from links
        if link_seals({}, frozenset(pull.number for pull in links.pulls if pull.state != "CLOSED")):
            sealed.add(number)
    return sealed


def _sealed_of_theme(repo: str, trackers: Sequence[Issue], permission_for: Callable[[str], str],
                     run_gh: GhRunner | None, graphql: gh_read.GraphQL) -> set[int]:
    """The sealed ones of ONE theme, each judged alone: its writer's seal, else its closing links."""
    sealed = {issue.number for issue in trackers
              if facts.tracker_state(repo, issue, permission_for, run_gh).sealed_by is not None}
    return sealed | _linked(repo, [issue for issue in trackers if issue.number not in sealed], graphql)


def sealed_trackers(repo: str, open_now: Sequence[Issue], sources: tuple[Source, ...], graphql: gh_read.GraphQL, *,
                    permission_for: Callable[[str], str] | None = None,
                    run_gh: GhRunner | None = None) -> frozenset[int]:
    """The sealed open theme trackers among the themes that hold a duplicated key; no duplicate, no read. A caller that
    counts its GitHub calls passes ``permission_for`` and ``run_gh``: every read but ``graphql``'s goes through them."""
    twins = board_twins(open_now, sources)
    themes: dict[str, list[Issue]] = {}
    for issue in open_now:
        theme = tracker_theme(issue.title, issue.body)
        if theme is not None:
            themes.setdefault(theme, []).append(issue)
    sealed: set[int] = set()
    for trackers in themes.values():
        if twins.isdisjoint(issue.number for issue in trackers):
            continue
        talked = [issue if len(issue.comments) >= issue.comment_count
                  else gh_read.with_whole_thread(repo, issue, graphql)
                  for issue in gh_read.with_comments(repo, trackers, graphql)]
        sealed |= _sealed_of_theme(repo, talked, permission_for or repo_permission(repo), run_gh, graphql)
    return frozenset(sealed)
