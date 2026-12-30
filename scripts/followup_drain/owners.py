"""Who already builds a section. A section with any of these is left out of the plan:

* an open pull request: its ``Sections:`` line names the parent, and it names the tracker or no tracker at all; without
  a ``Sections:`` line, it names the tracker, or its title or branch names the tracker or the parent;
* a branch no pull request was ever opened from, committed to in the last ``branch_idle_hours``, whose name holds the
  number of the tracker or of the parent: pushed, or checked out in a worktree of this host, where the title of its
  last commit may name one instead (``branches.py``);
* a live PR writer lease taken on the tracker's number, or a live pickup claim on the parent and Source SHA;
* a batch somebody took from the queue (``queue.take``), which ``tick`` adds.

Before any of these shows, a merged parent's section is its author's for a day (``authors.py``).

On 2026-12-23 two sessions wrote the fix of one section: the first had pushed ``fix/7351-...`` and had no pull request
yet when the second one started (hstack#7437, hstack#7442). The pickup check reads pull requests and claims only.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from _deferral_theme_close import declared_sections
from _deferral_theme_sections import ThemeSectionError
from deferral_tracker_match import references
from issue_flow import gh_read
from issue_flow.gh_read import GraphQL, as_list, as_object
from issue_flow.model import IssueReadError

from .branches import Branch, names_any, numbers_in
from .model import DrainError, SectionReadError

PULLS_QUERY: Final = (
    "query($owner:String!,$name:String!,$cursor:String){rateLimit{cost} repository(owner:$owner,name:$name){"
    "pullRequests(first:50,after:$cursor,states:OPEN,orderBy:{field:CREATED_AT,direction:ASC}){"
    "pageInfo{hasNextPage endCursor} nodes{number title body headRefName}}}}")


@dataclass(frozen=True)
class Pull:
    number: int
    title: str
    body: str
    branch: str


@dataclass(frozen=True)
class Builders:
    """Everything one reading knows about work in progress; the two lookups read this host's own stores."""

    repo: str
    pulls: Sequence[Pull]
    branches: Sequence[Branch]
    #: The live lease on a number, and the live claim on a parent and its full Source SHA; ``None``: nobody.
    lease: Callable[[int], str | None]
    claim: Callable[[int, str], str | None]
    trackers: frozenset[int] = frozenset()

    def holder(self, tracker: int, parent: int, source_sha: str) -> str | None:
        """Who builds the section, or ``None``. An abbreviated Source SHA keys no claim: its claim is not looked up."""
        for pull in self.pulls:
            if self._pull_owns(pull, tracker, parent):
                return f"PR #{pull.number}"
        for branch in self.branches:
            if names_any(branch, (tracker, parent), self.repo):
                return f"branch {branch.name} ({branch.where})"
        lease = self.lease(tracker)
        if lease is not None:
            return f"writer lease {lease}"
        claim = self.claim(parent, source_sha) if len(source_sha) == 40 else None
        return None if claim is None else f"claim {claim}"

    def _pull_owns(self, pull: Pull, tracker: int, parent: int) -> bool:
        named = _named(f"{pull.title}\n{pull.body}", self.trackers | {tracker}, self.repo)
        try:
            declared = declared_sections(pull.body)
        except ThemeSectionError as exc:
            if tracker not in named:
                return False
            raise SectionReadError(f"open PR #{pull.number} names the tracker but its `Sections:` line is unreadable, "
                                   f"so whether it owns the section is unknown: {exc}") from exc
        if declared is not None:
            return parent in declared and (tracker in named or not named)
        return (tracker in named or references(pull.title, parent, self.repo)
                or not numbers_in(pull.branch).isdisjoint((tracker, parent)))


@functools.lru_cache(maxsize=1024)
def _named(text: str, numbers: frozenset[int], repo: str) -> frozenset[int]:
    return frozenset(number for number in numbers if references(text, number, repo))


def open_pulls(repo: str, graphql: GraphQL) -> list[Pull]:
    def page(cursor: dict[str, str]) -> object:
        answer = graphql(PULLS_QUERY, {**gh_read.repo_vars(repo), **cursor})
        return as_object(answer.get("repository"), "repository").get("pullRequests")

    try:
        return [Pull(gh_read.as_whole(node.get("number"), "pull request number"), str(node.get("title") or ""),
                     str(node.get("body") or ""), str(node.get("headRefName") or ""))
                for one in gh_read.pages("pull requests", page) for node in as_list(one, "pull requests")]
    except IssueReadError as exc:
        raise DrainError(f"{repo}: its open pull requests cannot be listed, so who builds what is unknown: {exc}"
                         ) from exc


def lease_reader(root: Path) -> Callable[[int], str | None]:
    """The live PR writer lease on a number, from this host's lease store. The store also keeps the lease of a dead or
    silent owner until somebody takes it over: that one holds nothing."""
    @functools.cache  # each lookup asks git who the repository is, and a tracker has many sections
    def lease(number: int) -> str | None:
        from codex_own_pr.pr_writer_lease import _lease_is_live, read_lease

        try:
            found = read_lease(str(root), number)
        except (OSError, ValueError) as exc:
            raise SectionReadError(f"the writer lease on #{number} cannot be read, so its builder is unknown: {exc}"
                                   ) from exc
        if found is None or not _lease_is_live(found):
            return None
        return f"on #{number} by {found.get('owner') or 'an unnamed owner'}"

    return lease


def claim_reader(repo: str) -> Callable[[int, str], str | None]:
    """The live pickup claim on a parent and Source SHA, from this host's claim store."""
    def claim(parent: int, source_sha: str) -> str | None:
        import deferral_claim

        try:
            found = deferral_claim.live_holder(repo, parent, source_sha)
        except deferral_claim.ClaimStoreError as exc:
            raise SectionReadError(f"its pickup claim cannot be read, so its builder is unknown: {exc}") from exc
        return None if found is None else str(found)

    return claim
