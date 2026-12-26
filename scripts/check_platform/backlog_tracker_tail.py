"""``backlog`` rows ``issues_tracker_tail/<N>``: a deferral tracker open over 24 h that no PR's title or body names.

Ported from a consumer repository's board (row ``issues_tracker_tail``, its retro finding F20261121-f8ca7f: 10 of
its 16 open deferral trackers were over 24 h old and only two had a fix PR) as row d2 of the consumer-port
programme (DECIDED on hstack#5198: the donor's coverage is kept).

How it differs from ``backlog_issue/<N>``, which FAILs an issue only when no OPEN PR closes or addresses it (a
theme's trackers are graded by that same rule, in the theme's one ``backlog_theme/<theme>`` row):

* it FAILs a tracker that an open PR links ONLY through GitHub's sidebar (``closingIssuesReferences`` with no
  mention in the PR's text): ``backlog_issue/<N>`` WARNs on that tracker, because the link closes it on merge, but no
  reader of the PR's title or body can see which tracker it is working, so after 24 h it is an idle tail;
* it does NOT FAIL a tracker younger than :data:`TAIL_HOURS`, a tracker whose number an open OR MERGED PR of this
  repository names in its title or body (a word that is exactly ``#N`` or this repository's
  ``https://github.com/<owner>/<name>/issues/N``, :data:`WORD_LEAD`, wherever it stands: no Markdown is parsed;
  a merged fix that left it open owes a disposition record, which ``backlog_issue/<N>`` keeps reporting), or an
  issue that is no deferral tracker.

A tracker is named as ``backlog`` names one (label, the producers' title, or the Rule 3 ``**Source SHA:**`` line).
A PR NAMES it when its own title or body carries the number and it is either an OPEN PR of the section's open-PR
listing, or an open or merged PR the issue's cross-reference list holds. The listing counts on its own because GitHub
does not record a cross-reference for every mention (hstack#5204); a mention in a PR comment only, such as the
parent's ``MEDIUMs deferred to issue #N`` cross-link, names nothing. The data is the ``backlog`` section's ONE
GraphQL query (the issue's ``createdAt``, each cross-referencing PR's ``title`` and each open PR's title and body are
in it), so these rows add no GitHub call. A tracker with no ``createdAt``, an open PR of the listing or a
cross-referencing PR of this repository with no title or body, or an open or merged cross-referencing PR with no
repository name, is refused: the section reads UNKNOWN, never a guessed PASS or FAIL.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from check_platform.context import parse_instant
from check_platform.rows import MeasureError, Row, Status

SECTION = "backlog"
ROW = "issues_tracker_tail"
COMMAND = "gh api graphql"
# PROVENANCE: the donor row's retro finding F20261121-f8ca7f action, "every tracker older than 24 h".
TAIL_HOURS: Final[int] = 24
#: A PR's state that counts as working the tracker; a PR closed unmerged names nothing.
NAMING_STATES = frozenset({"OPEN", "MERGED"})
#: The parent PR a producer's tracker title names (``Deferred MEDIUM findings from #<parent>``).
PARENT = re.compile(r"from #(\d+)")
#: A THEME tracker's title (``Deferred MEDIUM findings, theme <theme>``): one section comment per parent PR, so
#: it names no parent and closes once, when the follow-up naming it with ``Fixes #N`` merges (hstack#5572).
THEME = re.compile(r"^Deferred MEDIUM findings, theme ([a-z0-9][a-z0-9-]*)$")
#: THE GRAMMAR of a name (hstack#5305, narrowed to words only by hstack#5316, after a MEDIUM in each of hstack#5301's
#: three review rounds and ten more on hstack#5311 for URL and Markdown-link shapes the matcher accepted): a tracker is
#: named by a whitespace-separated word that is exactly ``#N`` or exactly ``https://github.com/<owner>/<name>/issues/N``
#: of this repository, case ignored, once the opening marks of :data:`WORD_LEAD` are stripped from its start and the
#: closing marks and sentence punctuation of :data:`WORD_TAIL` from its end. No Markdown is parsed (DECIDED on
#: hstack#5318): the rule reads the raw text, so it applies alike inside a link's text and inside its destination.
#: ``[see #N here](url)`` and ``[t]( URL )``, whitespace inside the parentheses, name the tracker, because each holds
#: the form as a word of its own; ``[#N](url)`` and ``[t](URL)`` name nothing, because the form is glued to the
#: link's brackets. A missed credit makes the row FAIL loudly, a false one hides an idle tracker; the deferral
#: producers write a bare ``#N``. The comparison is of text, so no ``int()`` runs on a digit run of any length, and
#: each word is stripped once, in linear time.
WORD_LEAD = "([{<*_\"'"
WORD_TAIL = ")]}>*_\"'.,:;!?"
TARGET = f"no open deferral tracker older than {TAIL_HOURS} h without an open or merged PR naming it in its text"
ACTION = ("open its follow-up PR with `Fixes #{n}` in the body (a sidebar link alone names nothing), or, when a "
          "merged PR already fixed it, land a doc-only `docs/dispositions/{n}-<slug>.md` record; never close a "
          "deferral tracker by hand")
THEME_ACTION = ("open a follow-up PR naming its sections on a `Sections: #<parent>, ...` line; use `Fixes #{n}` only "
                "when it covers every open section (its merge closes the tracker once, whatever is left, "
                "hstack#5572); a partial fix uses `Refs #{n}` and a `Partial:` line and leaves the tracker open; "
                "never close a deferral tracker by hand")


@dataclass(frozen=True)
class Tracker:
    """One open deferral tracker older than :data:`TAIL_HOURS`."""

    number: int
    title: str
    created: datetime
    #: The open or merged PRs of this repository whose title or body names it, in cross-reference order.
    named_by: tuple[int, ...]


def _fail(detail: str) -> MeasureError:
    return MeasureError(COMMAND, detail)


def names(text: str, number: int, repo: str) -> bool:
    """Whether ``text`` names issue #``number`` of ``repo`` in THE GRAMMAR of :data:`WORD_LEAD`: a whitespace-separated
    word that, its edge marks stripped, is exactly ``#N`` or exactly this repository's
    ``https://github.com/<owner>/<name>/issues/N``, wherever it stands, since no Markdown is parsed. A relative
    ``/issues/N``, another host, scheme, port, path, query or fragment, a trailing ``/``, leading zeros, or any text
    glued to either form, a link's brackets included, names nothing."""
    forms = {f"#{number}", f"https://github.com/{repo}/issues/{number}".casefold()}
    return any(word.lstrip(WORD_LEAD).rstrip(WORD_TAIL).casefold() in forms for word in text.split())


def _naming_pr(event: object, number: int, repo: str) -> int | None:
    """The PR one cross-reference holds when it is an open or merged PR of THIS repository naming the tracker. An
    open or merged PR without its repository's name is refused, never read as foreign (hstack#5204)."""
    source = event.get("source") if isinstance(event, dict) else None
    if not isinstance(source, dict) or source.get("state") not in NAMING_STATES:
        return None
    home = source.get("repository")
    name = home.get("nameWithOwner") if isinstance(home, dict) else None
    if not isinstance(name, str) or not name:
        raise _fail(f"{source.get('state')} PR #{source.get('number')!r} cross-referencing tracker {repo}#{number} "
                    f"carries no repository.nameWithOwner (got {name!r}), so it cannot be told foreign or ours")
    if name.casefold() != repo.casefold():
        return None
    title, body, pr = source.get("title"), source.get("body"), source.get("number")
    if not isinstance(title, str) or not isinstance(body, str) or not isinstance(pr, int):
        raise _fail(f"a PR cross-referencing tracker #{number} carries no number, title or body text")
    return pr if names(f"{title}\n{body}", number, repo) else None


def _open_naming(open_prs: list[dict[str, object]], number: int, repo: str) -> list[int]:
    """The PRs of the section's own open-PR listing whose title or body names the tracker, cross-referenced or not:
    GitHub does not record a cross-reference for every PR that mentions the issue (hstack#5204)."""
    named: list[int] = []
    for pr in open_prs:
        pr_number, title, body = pr.get("number"), pr.get("title"), pr.get("body")
        if isinstance(pr_number, bool) or not isinstance(pr_number, int) or not isinstance(title, str) \
                or not isinstance(body, str):
            raise _fail(f"open PR {repo}#{pr_number!r} carries no valid number, title or body text "
                        f"(title {type(title).__name__}, body {type(body).__name__})")
        if names(f"{title}\n{body}", number, repo):
            named.append(pr_number)
    return named


def tail(issue: dict[str, object], number: int, repo: str, now: datetime,
         open_prs: list[dict[str, object]]) -> Tracker | None:
    """The tracker as a tail entry, or ``None`` while it is :data:`TAIL_HOURS` old or younger. ``open_prs`` is the
    section's own open-PR listing (the same query), read for text naming the tracker with no cross-reference."""
    created = issue.get("createdAt")
    if not isinstance(created, str):
        raise _fail(f"tracker #{number} carries no createdAt (got {created!r})")
    opened = parse_instant(created)
    if now - opened <= timedelta(hours=TAIL_HOURS):
        return None
    events = issue.get("timelineItems")
    nodes = events.get("nodes") if isinstance(events, dict) else None
    if not isinstance(nodes, list):
        raise _fail(f"tracker #{number} carries no cross-reference list")
    named = [pr for event in nodes if (pr := _naming_pr(event, number, repo)) is not None]
    named += _open_naming(open_prs, number, repo)
    return Tracker(number, str(issue.get("title", "")), opened, tuple(dict.fromkeys(named)))


def _line(tracker: Tracker, now: datetime) -> str:
    hours = (now - tracker.created).total_seconds() / 3600
    theme = THEME.match(tracker.title)
    if theme:
        return f"#{tracker.number} theme {theme.group(1)} open {hours:.0f} h"
    parent = PARENT.search(tracker.title)
    return f"#{tracker.number} parent #{parent.group(1) if parent else '? (title names none)'} open {hours:.0f} h"


def rows(now: datetime, trackers: tuple[Tracker, ...]) -> list[Row]:
    """One FAIL row per idle tail tracker; one PASS row, saying how many tail trackers a PR names, when none is."""
    idle = [t for t in trackers if not t.named_by]
    if not idle:
        value = f"{len(trackers)} open tracker(s) older than {TAIL_HOURS} h, each named by an open or merged PR"
        return [Row(ROW, SECTION, Status.PASS, value, TARGET)]
    return [Row(f"{ROW}/{t.number}", SECTION, Status.FAIL,
                f"{_line(t, now)}: no open or merged PR names it in its title or body", TARGET, (),
                (THEME_ACTION if THEME.match(t.title) else ACTION).format(n=t.number)) for t in idle]
