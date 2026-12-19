"""``backlog`` rows ``issues_theme_cap/<N>``: an open THEME deferral tracker that took a NEW section past the cap.

OPERATOR RULING 2026-12-13 (DECIDED c7666382663): a theme tracker is capped at 16 KB of
OPEN sections, so one follow-up PR can always fix and close it; a new section rolls to a new tracker of the same
theme, so a theme may hold N open trackers, which these rows never flag. They FAIL a tracker one of whose sections
posted since the ruling landed on open sections that, with it, crossed the cap (``_deferral_theme_cap.cap_breaches``):
the writer refuses that, so a breach is two hosts racing or a hand post. Trackers already past the cap before the
ruling keep draining and are not flagged.

Rows ``issues_theme_split/<N>`` (OPERATOR RULING 2026-12-13, DECIDED c7666578944, "Grade first, then split") judge the
seal-by-split rule (``_deferral_theme_split.split_problems``): each tracker an open theme tracker's moved section names
(``Moved from #<N>``) that is CLOSED FAILs unless its ``Split into`` comment names trackers holding every one of its
open sections verbatim. A tracker still open (a split in progress) is not judged.

Each open theme tracker's comments are read through the board's counted ``gh api`` reader, one page of 100 at a time;
an unreadable page reads UNKNOWN, never a guessed PASS.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final, Protocol

from check_platform.rows import MeasureError, Row, Status

SECTION = "backlog"
ROW = "issues_theme_cap"
COMMAND = "gh api repos/<repo>/issues/<N>/comments"
THEME = re.compile(r"^Deferred MEDIUM findings, theme ([a-z0-9][a-z0-9-]*)$")
PAGE: Final[int] = 100
#: 5,000 comments: far past any tracker; more pages means the listing never ends, refused.
MAX_PAGES: Final[int] = 50
_JQ = "[.[] | {body: .body, createdAt: .created_at, author: {login: .user.login}}]"
TARGET = "no open theme deferral tracker took a new section past the 16 KB cap of open sections (2026-12-13)"
ACTION = ("leave the tracker to drain through its follow-ups, or split it (`deferral_theme_split.py --dry-run`, then "
          "without it); the theme's next deferral files a new tracker; find why the writer's cap was passed (two "
          "hosts at once, or a section posted by hand)")
SPLIT_ROW = "issues_theme_split"
SPLIT_TARGET = ("every theme tracker closed by a split has each open section, verbatim, on the trackers its "
                "`Split into` comment names (seal-by-split, 2026-12-13)")
SPLIT_ACTION = ("keep the tracker closed and re-run `deferral_theme_split.py --repo <owner/repo> --tracker <N>`, which "
                "re-posts only the missing sections onto a marked open tracker and proves the split; only if it "
                "refuses, file each named section by hand on an open tracker of the theme")


class Tracker(Protocol):
    """An open issue of the ``backlog`` listing (``backlog.Item``)."""

    @property
    def number(self) -> int: ...

    @property
    def title(self) -> str: ...


class JsonReader(Protocol):
    """The board's counted ``gh api`` reader (``context.GhReader.json``)."""

    def json(self, path: str, *, jq: str | None = None) -> object: ...


def comments(gh: JsonReader, repo: str, number: int) -> list[dict[str, object]]:
    """Every comment row of issue ``repo#number``, page by page; a non-list page or a never-ending listing refuses."""
    found: list[dict[str, object]] = []
    for page in range(1, MAX_PAGES + 1):
        rows = gh.json(f"repos/{repo}/issues/{number}/comments?per_page={PAGE}&page={page}", jq=_JQ)
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise MeasureError(COMMAND, f"page {page} of tracker #{number}'s comments is not a list of objects")
        found += rows
        if len(rows) < PAGE:
            return found
    raise MeasureError(COMMAND, f"tracker #{number} lists more than {MAX_PAGES * PAGE} comments; refusing to guess")


def rows(gh: JsonReader, repo: str, issues: Sequence[Tracker]) -> list[Row]:
    """One FAIL row per open theme tracker with a cap breach; else one PASS row naming how many were read. A
    repository with no open theme tracker reads no comment and loads no deferral module."""
    themed = [issue for issue in issues if THEME.match(issue.title)]
    read = {issue.number: comments(gh, repo, issue.number) for issue in themed}
    split_rows, proven = _split_failing(gh, repo, read, {issue.number: issue.title for issue in themed})
    value = (f"{len(themed)} open theme tracker(s), none took a new section past the cap (N per theme is allowed); "
             f"{proven} split tracker(s) proven")
    return [*_failing(themed, read), *split_rows] or [Row(ROW, SECTION, Status.PASS, value, TARGET)]


def _failing(themed: Sequence[Tracker], read: Mapping[int, list[dict[str, object]]]) -> list[Row]:
    """The FAIL rows of *themed*, judged by the deferral writer's own measure."""
    from _deferral_theme_cap import cap_breaches  # scripts/, beside check_platform/ on the board's PYTHONPATH

    failing: list[Row] = []
    for issue in themed:
        found = cap_breaches(read[issue.number])
        if found:
            more = f" (and {len(found) - 1} more)" if len(found) > 1 else ""
            failing.append(Row(f"{ROW}/{issue.number}", SECTION, Status.FAIL, f"#{issue.number}: {found[0]}{more}",
                               TARGET, tuple(found), ACTION))
    return failing


def _issue(gh: JsonReader, repo: str, number: int) -> tuple[str, str]:
    """``(state, title)`` of issue ``repo#number``, read once; an unreadable answer refuses."""
    row = gh.json(f"repos/{repo}/issues/{number}", jq="{state: .state, title: .title}")
    if not isinstance(row, dict) or not isinstance(row.get("state"), str) or not isinstance(row.get("title"), str):
        raise MeasureError(COMMAND, f"issue #{number} answered no state and title: {row!r:.160}")
    return str(row["state"]).upper(), str(row["title"])


def _split_failing(gh: JsonReader, repo: str, read: Mapping[int, list[dict[str, object]]],
                   titles: Mapping[int, str]) -> tuple[list[Row], int]:
    """The ``issues_theme_split/<N>`` FAIL rows of the CLOSED trackers the open ones' moved sections name, and how
    many of those were proven; bodies are read as the cap rows read them (``tick_trusted``)."""
    from _deferral_theme_cap import tick_trusted
    from _deferral_theme_split import moved_from, split_problems

    olds = sorted({found[0] for rows_ in read.values() for row in rows_
                   if (found := moved_from(str(row.get("body") or ""))) is not None} - set(read))

    def view(number: int) -> tuple[str, list[str]]:
        title = titles[number] if number in titles else _issue(gh, repo, number)[1]
        return title, tick_trusted(read[number] if number in read else comments(gh, repo, number))[1]

    failing: list[Row] = []
    proven = 0
    for old in olds:
        state, title = _issue(gh, repo, old)
        if state != "CLOSED":
            continue
        problems = split_problems(old, title, tick_trusted(comments(gh, repo, old))[1], view)
        if not problems:
            proven += 1
            continue
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        failing.append(Row(f"{SPLIT_ROW}/{old}", SECTION, Status.FAIL, f"#{old}: {problems[0]}{more}", SPLIT_TARGET,
                           tuple(problems), SPLIT_ACTION))
    return failing, proven
