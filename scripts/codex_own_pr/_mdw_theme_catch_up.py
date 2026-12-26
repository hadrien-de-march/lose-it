"""The watchdog's nightly repair of a lost tick: tick the merged follow-ups whose ``Sections:`` are still open.

BEFORE: ``--tick-theme-sections`` ran once, right after the merge. A run that failed there (a rate limit, a runner that
died) was made again only by hand, so the sections stayed open and their tracker never closed, with the fix on main.

NOW ``--close-done-theme-trackers``, which the repository-wide sweep of ``medium-defer-watchdog.yml`` runs, ends with
:func:`run_catch_up`. The close pass has just read the open theme trackers and hands over the parents each one still has
open. One listing gives the follow-ups merged in the last :data:`WINDOW_DAYS` days, and those that name such a parent go
through :func:`codex_own_pr._mdw_theme.tick_theme_sections`, the one tick rule, never restated here: it ticks only what
the review of the merged head graded RESOLVED (or validly DISMISSED, or proven fixed on main), and closes a tracker left
with nothing open.

A follow-up the rule refuses is named and the run exits 1; the next ones are still tried. A rate limit or
:data:`MAX_SECONDS` stops the run, and the window lets the next nights take the rest. A tracker the close pass could not
read, or left for a later day, is left out here: its own report names it.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from _deferral_theme_close import declared_sections, has_sections_line
from _deferral_theme_sections import ThemeSectionError

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._mdw_config import GhRunner, _gh_json
from codex_own_pr._mdw_theme import tick_theme_sections
from codex_own_pr._mdw_theme_close import RATE_LIMIT_RE

#: Days of merges looked at each night: seven chances for one lost tick.
WINDOW_DAYS = 7
#: Closed PRs per page, and the pages read at most: 5,000 PRs updated in the window.
PAGE_SIZE = 100
MAX_PAGES = 50
#: Seconds after which no further follow-up is started: the sweep's job ends at 30 minutes, and other steps follow.
MAX_SECONDS = 300.0

#: ``{open tracker: its open parents}``; ``None`` for one the pass did not read, because it holds one comment at most.
OpenParents = Mapping[int, frozenset[int] | None]


@dataclass
class CatchUp:
    """One night: each follow-up tried with the tick's own words, each refusal, and why the run stopped early."""

    tried: dict[int, str] = field(default_factory=dict)
    refused: dict[int, str] = field(default_factory=dict)
    stopped: str = ""

    def refuse(self, number: int, exc: Exception) -> None:
        self.refused[number] = " ".join(str(exc).split())
        if RATE_LIMIT_RE.search(str(exc)):
            self.stopped = "GitHub refused for its rate limit"


class _Closed(NamedTuple):
    """One closed pull request of the listing; *merged_at* is "" for one closed without a merge."""

    number: int
    body: str
    merged_at: str
    updated_at: str


def _closed_page(run_gh: GhRunner, repo: str, page: int) -> list[_Closed]:
    """One page of the closed PRs of *repo*, last updated first; a row that cannot be read is refused, never skipped."""
    what = f"page {page} of the closed PRs of {repo}"
    rows = _gh_json(run_gh, ["api", f"repos/{repo}/pulls?state=closed&sort=updated&direction=desc&per_page={PAGE_SIZE}"
                             f"&page={page}", "--jq", "[.[] | {number, body, merged_at, updated_at}]"])
    if not isinstance(rows, list):
        raise OrchestrateDeferError(f"{what}: not a list: {rows!r:.160}")
    found: list[_Closed] = []
    for row in rows:
        fields = row if isinstance(row, dict) else {}
        number, updated, body, merged = (fields.get(key, 0) for key in ("number", "updated_at", "body", "merged_at"))
        body, merged = ("" if value is None else value for value in (body, merged))  # null: no text, never merged
        if type(number) is not int or not all(isinstance(value, str) for value in (body, merged, updated)):
            raise OrchestrateDeferError(f"{what}: a row with no number, body or date: {row!r:.160}")
        found.append(_Closed(number, str(body), str(merged), str(updated)))
    return found


def merged_followups(run_gh: GhRunner, repo: str, now: dt.datetime) -> dict[int, str]:
    """``{PR: body}`` of the PRs merged in the window whose body has a ``Sections:`` line, oldest first.

    A listing, never GitHub's issue search, whose limit is 30 calls a minute. A PR is updated at its merge or later, so
    the first page that ends before the window holds the last of them."""
    since = (now - dt.timedelta(days=WINDOW_DAYS)).astimezone(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict[int, str] = {}
    for page in range(1, MAX_PAGES + 1):
        rows = _closed_page(run_gh, repo, page)
        found.update({row.number: row.body for row in rows if row.merged_at >= since and has_sections_line(row.body)})
        if len(rows) < PAGE_SIZE or rows[-1].updated_at < since:
            return dict(sorted(found.items()))
    raise OrchestrateDeferError(f"the closed PRs of {repo}: {MAX_PAGES} pages did not reach back to {since}, so some "
                                "may be missing")


def names_open(body: str, left_open: OpenParents) -> bool:
    """Whether *body* declares a parent some tracker still has open, or names a tracker the pass did not read.

    Wider than the tick on purpose: which tracker a follow-up references, a closing link of the sidebar included, is
    read by the tick rule alone."""
    declared = declared_sections(body) or frozenset()
    return any(declared & parents if parents is not None else re.search(rf"#{tracker}\b", body)
               for tracker, parents in left_open.items())


def catch_up(run_gh: GhRunner, repo: str, left_open: OpenParents, *, now: dt.datetime,
             clock: Callable[[], float] = time.monotonic) -> CatchUp:
    """Tick each merged follow-up of the window that names a parent still open, oldest first."""
    report, started = CatchUp(), clock()
    for number, body in merged_followups(run_gh, repo, now).items():
        try:
            if not names_open(body, left_open):
                continue
            if not report.stopped and clock() - started > MAX_SECONDS:
                report.stopped = f"the run spent its {MAX_SECONDS:.0f} s"
            if report.stopped:
                report.refused[number] = "not tried"
            else:
                report.tried[number] = tick_theme_sections(run_gh, repo=repo, pr_number=number).detail
        except (OrchestrateDeferError, ThemeSectionError) as exc:
            report.refuse(number, exc)
    return report


def render(repo: str, report: CatchUp) -> str:
    """One line per follow-up tried or refused, then the counts."""
    lines = [f"PR #{number}: {said}" for number, said in report.tried.items()]
    lines += [f"PR #{number}: REFUSED: {why}" for number, why in report.refused.items()]
    lines.append(f"{repo}: {len(report.tried)} merged follow-up(s) tried, {len(report.refused)} refused"
                 + (f"; stopped: {report.stopped}" if report.stopped else ""))
    return "\n".join(f"theme-tick-catch-up: {line}" for line in lines)


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def run_catch_up(run_gh: GhRunner, *, repo: str, left_open: OpenParents, now: Callable[[], dt.datetime] = _now) -> int:
    """The nightly run, printed. 0: every such follow-up was tried; 1: the listing or a follow-up was refused, or the
    run stopped early, told on stderr. With no tracker left open there is nothing to look for."""
    if not left_open:
        print(f"theme-tick-catch-up: {repo}: the close pass left no open tracker to look at")
        return 0
    try:
        report = catch_up(run_gh, repo, left_open, now=now())
    except (OrchestrateDeferError, ThemeSectionError) as exc:
        print(f"theme-tick-catch-up: REFUSED, no follow-up tried: {exc}", file=sys.stderr)
        return 1
    failed = bool(report.refused)
    print(render(repo, report), file=sys.stderr if failed else sys.stdout)
    return int(failed)
