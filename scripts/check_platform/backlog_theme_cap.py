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

Each tracker's comments are read through the board's counted ``gh api`` reader, one page of 100 at a time, and through
THE reading of the append path (``_theme_void_bodies.void_checked_bodies``): a partial follow-up's void seal is read
past, so the sections after it are checked and counted. Anyone can comment, so a section, a seal, a ``Split into`` or
a ``Moved from`` line by an author without write permission, like an unreadable page, permission or sealer, reads
UNKNOWN naming the tracker, never a FAIL or a PASS which that comment decided.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from functools import cache
from typing import Final, Protocol
from urllib.parse import quote

from check_platform.context import TTL_LIVE_SECONDS, TTL_SETTLED_SECONDS
from check_platform.rows import MeasureError, Row, Status

SECTION = "backlog"
ROW = "issues_theme_cap"
COMMAND = "gh api repos/<repo>/issues/<N>/comments"
THEME = re.compile(r"^Deferred MEDIUM findings, theme ([a-z0-9][a-z0-9-]*)$")
PAGE: Final[int] = 100
#: 5,000 comments: far past any tracker; more pages means the listing never ends, refused.
MAX_PAGES: Final[int] = 50
_JQ = "[.[] | {body: .body, createdAt: .created_at, url: .html_url, author: {login: .user.login}}]"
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
    """The board's counted ``gh`` reader (``context.GhReader``)."""

    def json(self, path: str, *, jq: str | None = None, ttl: float = TTL_LIVE_SECONDS) -> object: ...

    def run(self, args: list[str], *, ttl: float = TTL_LIVE_SECONDS) -> str: ...


def permission_reader(gh: JsonReader, repo: str) -> Callable[[str], str]:
    """``login`` -> its permission on *repo*, one cached REST call each; the Actions bot needs none. An answer
    with no permission refuses: it is never read as "not a writer"."""

    @cache
    def permission(login: str) -> str:
        from _deferral_theme_sections import ACTIONS_BOT_LOGINS  # scripts/, beside check_platform/ on the PYTHONPATH

        if login in ACTIONS_BOT_LOGINS:
            return "write"
        path = f"repos/{repo}/collaborators/{quote(login, safe='')}/permission"
        answer = gh.json(path, jq="{permission: .permission}", ttl=TTL_SETTLED_SECONDS)
        found = answer.get("permission") if isinstance(answer, dict) else None
        if not isinstance(found, str):
            raise MeasureError(f"gh api {path}", f"no permission in {answer!r}"[:300])
        return found

    return permission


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


def _check_split_writers(found: Sequence[Mapping[str, object]], permission_for: Callable[[str], str]) -> None:
    """Refuse a ``Split into`` or ``Moved from`` comment of *found* whose author may not write to the repository: the
    split rows take the LAST ``Split into`` and judge each tracker a ``Moved from`` names, wherever they stand."""
    from _deferral_theme_sections import check_writer
    from _deferral_theme_split import moved_from, split_targets

    for position, row in enumerate(found):
        body = str(row["body"])
        if split_targets([body]) is not None or moved_from(body) is not None:
            check_writer(position, row, permission_for, what="split evidence")


def checked_reader(gh: JsonReader, repo: str) -> Callable[[int], list[dict[str, object]]]:
    """``number`` -> that tracker's :func:`comments` in posting order, each void seal blanked, once each section and
    seal up to its first genuine seal and each piece of split evidence is by a writer; a refusal, or a permission or
    sealer that cannot be read, names the tracker."""
    permission_for = permission_reader(gh, repo)

    def read(number: int) -> list[dict[str, object]]:
        from _deferral_theme_sections import ThemeSectionError
        from _theme_void_bodies import void_checked_bodies

        found = comments(gh, repo, number)
        try:
            bodies = void_checked_bodies(found, permission_for, run_gh=lambda args: gh.run(list(args)), repo=repo,
                                         tracker=number)
            _check_split_writers(found, permission_for)
        except (ThemeSectionError, MeasureError) as exc:
            raise MeasureError(COMMAND, f"tracker #{number}: {exc}") from exc
        ordered = sorted(found, key=lambda row: str(row["createdAt"]))  # stable: the order the bodies come back in
        return [{**row, "body": body} for row, body in zip(ordered, bodies)]

    return read


def rows(gh: JsonReader, repo: str, issues: Sequence[Tracker]) -> list[Row]:
    """One FAIL row per open theme tracker with a cap breach; else one PASS row naming how many were read. A
    repository with no open theme tracker reads no comment and loads no deferral module."""
    themed = [issue for issue in issues if THEME.match(issue.title)]
    checked = checked_reader(gh, repo)
    read = {issue.number: checked(issue.number) for issue in themed}
    split_rows, proven = _split_failing(gh, repo, read, {issue.number: issue.title for issue in themed}, checked)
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
                   titles: Mapping[int, str], checked: Callable[[int], list[dict[str, object]]]
                   ) -> tuple[list[Row], int]:
    """The ``issues_theme_split/<N>`` FAIL rows of the CLOSED trackers the open ones' moved sections name, and how
    many of those were proven; bodies are read as the cap rows read them (*checked*, then ``tick_trusted``)."""
    from _deferral_theme_cap import tick_trusted
    from _deferral_theme_split import moved_from, split_problems

    olds = sorted({found[0] for rows_ in read.values() for row in rows_
                   if (found := moved_from(str(row.get("body") or ""))) is not None} - set(read))

    def view(number: int) -> tuple[str, list[str]]:
        title = titles[number] if number in titles else _issue(gh, repo, number)[1]
        return title, tick_trusted(read[number] if number in read else checked(number))[1]

    failing: list[Row] = []
    proven = 0
    for old in olds:
        state, title = _issue(gh, repo, old)
        if state != "CLOSED":
            continue
        problems = split_problems(old, title, tick_trusted(checked(old))[1], view)
        if not problems:
            proven += 1
            continue
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        failing.append(Row(f"{SPLIT_ROW}/{old}", SECTION, Status.FAIL, f"#{old}: {problems[0]}{more}", SPLIT_TARGET,
                           tuple(problems), SPLIT_ACTION))
    return failing, proven
