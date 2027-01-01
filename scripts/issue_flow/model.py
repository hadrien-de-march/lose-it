"""The records the issue flow works on: an issue as read from GitHub, and a source as declared in ``.hstack.yaml``.

Standard library only, and imported relatively: ``hstack`` loads this module from its packaged templates to validate
the ``issue_flow`` block at sync time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

#: GitHub's login for a workflow run's token (GraphQL spells it without the REST ``[bot]`` suffix).
WORKFLOW_ACTOR = "github-actions"


class IssueReadError(RuntimeError):
    """A GitHub read failed, was partial, or had a shape this package does not know; never read as "no issue"."""


class Kind(str, Enum):
    ALARM = "alarm"  # a rolling issue per scope, open only while its reading is red
    OUTAGE = "outage"  # the alarm's own channel is down
    TRACKER = "tracker"  # deferred review findings, or another list a follow-up PR empties
    FINDING = "finding"  # a retrospective finding
    TASK = "task"  # hand-filed work


class ClosePath(str, Enum):
    CHANNEL_SELF_CLOSE = "channel_self_close"  # the channel's scheduled workflow closes its own issue on a pass
    LEDGER_AUTO = "ledger_auto"  # a rendered ledger PR once the condition clears
    LEDGER_VERIFIED = "ledger_verified"  # a ledger PR after a measured `verified` or `rejected`
    FOLLOWUP_FIXES = "followup_fixes"  # the follow-up PR's `Fixes #N`
    LEDGER_MANUAL = "ledger_manual"  # evidence and a reviewed PR written by hand


#: The close paths a reviewed ledger pull request ends: `open-pr` opens it, and `close --apply` leaves them to it.
LEDGER_PATHS = frozenset({ClosePath.LEDGER_AUTO, ClosePath.LEDGER_VERIFIED})


class Evaluator(str, Enum):
    """The closing facts the closer can read (``fact_evaluators``): a fixed list, each one a read run again."""

    FIXING_PR_MERGED = "fixing_pr_merged"
    BOARD_ROW = "board_row"
    TRACKER_SEALED = "tracker_sealed"


@dataclass(frozen=True)
class Clears:
    """The fact that closes a source's issues; ``board_row`` names the row its evaluator reads."""

    evaluator: Evaluator
    board_row: str = ""


@dataclass(frozen=True)
class Comment:
    author: str
    created_at: datetime
    body: str
    url: str


@dataclass(frozen=True)
class CloseEvent:
    """One time the issue closed: when, and how (``pr:<title>``, ``commit`` or ``actor:<login>``)."""

    at: datetime
    closer: str


@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    author: str
    labels: frozenset[str]
    body: str
    created_at: datetime
    #: Every comment the issue carries (GitHub's ``totalCount``), whether or not ``comments`` was read.
    comment_count: int = 0
    #: The comments, oldest first; empty until ``gh_read.with_comments`` reads them.
    comments: tuple[Comment, ...] = ()
    #: Every time it closed, oldest first, a reopened issue's earlier closes included.
    close_events: tuple[CloseEvent, ...] = ()
    is_open: bool = True
    #: The last edit of its body; ``None``: never edited.
    edited_at: datetime | None = None


@dataclass(frozen=True)
class Match:
    """How a source recognises its issues. The marker alone is enough; else every other declared field must hold."""

    marker: str | None = None
    title: re.Pattern[str] | None = None
    labels: frozenset[str] = frozenset()
    authors: frozenset[str] = frozenset()
    not_authors: frozenset[str] = frozenset()

    def accepts(self, issue: Issue) -> bool:
        if self.marker is not None and issue.body.lstrip().startswith(self.marker):
            return True
        if self.title is None and not (self.labels or self.authors or self.not_authors):
            return False
        if self.title is not None and self.title.match(issue.title) is None:
            return False
        named = not self.authors or issue.author in self.authors
        return self.labels <= issue.labels and named and issue.author not in self.not_authors


@dataclass(frozen=True)
class Source:
    id: str
    kind: Kind
    owner: str
    match: Match
    close: ClosePath
    #: The condition under which an issue of this source closes, in words.
    condition: str
    #: The most issues open at once; ``None``: no bound is ruled.
    cap: int | None
    #: Where the cap, or its absence, comes from.
    basis: str
    #: Group 1, searched in ``title + "\n" + body``, is the dedup key: one OPEN issue per key. ``None``: no key.
    dedup: re.Pattern[str] | None = None
    #: Repository files that open this source's issues; empty for hand-filed work.
    openers: tuple[str, ...] = ()
    ruling: str = ""
    #: The fact the closer reads; ``None``: it never evaluates this source.
    clears: Clears | None = None
    #: Hours the producer may leave an open issue's text alone; ``None``: it does not rewrite it on each run.
    max_silence_hours: int | None = None
    #: A text in the body by which the producer says that it rewrites this issue no more: an alarm that is over and
    #: stays open for a person. Empty: no text ends the hours above.
    silent_after: str = ""

    @property
    def by_ledger(self) -> bool:
        """Whether its issues close only through a reviewed ledger pull request, never directly."""
        return self.close in LEDGER_PATHS

    def key_of(self, issue: Issue) -> str | None:
        found = self.dedup.search(f"{issue.title}\n{issue.body}") if self.dedup is not None else None
        return found.group(1) if found else None


def classify(issue: Issue, sources: tuple[Source, ...]) -> Source | None:
    """The first declared source the issue matches; ``None``: no source claims it (it is unregistered)."""
    return next((source for source in sources if source.match.accepts(issue)), None)
