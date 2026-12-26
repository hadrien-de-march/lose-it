"""The watchdog's REPAIR pass over every open theme tracker: close the ones whose counted sections are all done.

Founders' decision 2026-12-21: a theme tracker closes once every counted section is ticked. The rule is
``_deferral_theme_tick_bound.close_when_done`` and is never restated here. BEFORE, only the tick of a merged
follow-up called it (``_mdw_theme._tick_one``), so a tracker whose last tick landed but whose close did not (a failed
``gh issue close``, a tick older than the rule) stayed open for ever. Ported from lose-it's
``scripts/_theme_close_done.py`` (0ca18311df), which found 13 such trackers.

``medium_defer_watchdog --close-done-theme-trackers`` runs it, from the repository-wide sweep of
``medium-defer-watchdog.yml``. It never ticks: a section no tick covers keeps its tracker open, and the parents still
open go to ``_mdw_theme_catch_up``, which makes a lost tick again from this one reading. With ``--dry-run``
the rule runs with its close command recorded instead of sent, so a dry run and a real run decide alike.

Bound: one listing, then at most :data:`MAX_TRACKERS` trackers a run. With more candidates than that, the window
moves by its own length each day (:func:`todays_window`), so the runs of successive days cover different trackers; the
ones left for a later run are named. A tracker that cannot be read, or whose comments come back fewer than the listing
counted, closes nothing, is named and fails the step; a GitHub rate limit ends the pass.
"""

from __future__ import annotations

import datetime as dt
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

import _deferral_theme_tick_bound as bound
from _deferral_theme_close import DONE_RE, PermissionFor, SectionState, trusted_comment_bodies
from _deferral_theme_fold_lines import SUPERSEDE_RE
from _deferral_theme_sections import (
    ThemeSectionError,
    _json_pages,
    is_theme_tracker,
    repo_permission,
)
from _theme_void_bodies import void_checked_section_state

from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError
from codex_own_pr._mdw_config import GhRunner, _gh_json

#: Trackers read in one run, a few ``gh`` calls each: the sweep job ends at 30 minutes, and hstack had 95 candidates on
#: 2026-12-22.
MAX_TRACKERS = 100
#: How GitHub words its primary and secondary rate limits in ``gh``'s stderr.
RATE_LIMIT_RE = re.compile(r"rate limit|\bHTTP 429\b", re.IGNORECASE)


@dataclass
class PassReport:
    """What one pass did: trackers closed (or to close), left open with the rule's words, and not judged with why."""

    closed: list[int] = field(default_factory=list)
    left_open: dict[int, str] = field(default_factory=dict)
    #: ``{tracker left open: its open parents}``; ``None`` for one not read, because it holds one comment.
    open_parents: dict[int, frozenset[int] | None] = field(default_factory=dict)
    refused: dict[int, str] = field(default_factory=dict)
    later: list[int] = field(default_factory=list)
    rate_limited: bool = False


def open_theme_trackers(run_gh: GhRunner, repo: str) -> dict[int, int]:
    """``{number: comment count}`` of every open issue with a theme tracker's title, whatever its labels: the REST
    listing the append path reads (``open_titled_numbers``), so a tracker that lost its label is finished too."""
    where = f"the REST listing of open issues of {repo}"
    raw = run_gh(["api", f"repos/{repo}/issues?state=open&per_page=100", "--paginate"])
    found: dict[int, int] = {}
    for row in (row for page in _json_pages(raw, where) for row in page):
        fields = row if isinstance(row, dict) else {}
        number, title, count = (fields.get(key) for key in ("number", "title", "comments"))
        if type(number) is not int or not isinstance(title, str) or type(count) is not int:
            raise ThemeSectionError(f"{where} holds a row with no number, title or comment count: {row!r:.160}")
        if "pull_request" not in fields and is_theme_tracker(title, body=""):
            found[number] = count
    return found


def todays_window(numbers: Sequence[int], day: int, size: int = MAX_TRACKERS) -> list[int]:
    """At most *size* of *numbers*, starting *size* further on each *day* and wrapping round."""
    ordered = sorted(numbers)
    if len(ordered) <= size:
        return ordered
    start = day * size % len(ordered)
    return (ordered[start:] + ordered[:start])[:size]


def _tracker_view(run_gh: GhRunner, *, repo: str, number: int, at_least: int) -> Mapping[str, object]:
    """``gh issue view`` of a tracker: its state and comments; fewer comments than *at_least* is a truncated read."""
    where = f"theme tracker {repo}#{number}"
    row = _gh_json(run_gh, ["issue", "view", str(number), "--repo", repo, "--json", "number,state,comments"])
    comments = row.get("comments") if isinstance(row, dict) else None
    if not isinstance(row, dict) or row.get("number") != number or not isinstance(comments, list):
        raise ThemeSectionError(f"{where}: `gh issue view` returned no comment list of that issue")
    if len(comments) < at_least:
        raise ThemeSectionError(f"{where}: `gh issue view` returned {len(comments)} comment(s) where the listing "
                                f"counts {at_least}; an incomplete read closes nothing")
    return row


def last_tick(comments: Sequence[Mapping[str, object]], permission_for: PermissionFor) -> int:
    """The number the last trusted tick names: a done comment's follow-up PR, or a superseding tick's tracker."""
    named = 0
    for body in trusted_comment_bodies(comments, permission_for):
        first = body.lstrip("\n").split("\n", 1)[0].strip()
        tick = DONE_RE.match(first) or SUPERSEDE_RE.match(first)
        named = int(tick.group(1)) if tick is not None else named
    return named


def _read_state(run_gh: GhRunner, repo: str, tracker: int, listed: int,
                permission_for: PermissionFor) -> tuple[list[Mapping[str, object]], SectionState]:
    """The comments of one tracker, at least *listed* of them, and what its sections and ticks say."""
    comments = _tracker_view(run_gh, repo=repo, number=tracker, at_least=listed)["comments"]
    assert isinstance(comments, list)  # _tracker_view refused anything else
    return comments, void_checked_section_state(comments, permission_for, run_gh=run_gh, repo=repo, tracker=tracker)


def open_parents_of(run_gh: GhRunner, repo: str, tracker: int) -> frozenset[int]:
    """The parents still open on a tracker the pass handed over unread: the listing counted its one comment."""
    return frozenset(_read_state(run_gh, repo, tracker, 1, repo_permission(repo))[1].open_parents)


def close_if_done(run_gh: GhRunner, repo: str, tracker: int, listed: int, permission_for: PermissionFor, *,
                  apply: bool) -> tuple[bool, str, frozenset[int]]:
    """The rule on one open tracker of *listed* comments: whether it closed it (without *apply*: would), the
    rule's own words, and the parents still open at its last read."""
    def view(gh: GhRunner, *, repo: str, number: int) -> Mapping[str, object]:
        return _tracker_view(gh, repo=repo, number=number, at_least=listed)

    comments, state = _read_state(run_gh, repo, tracker, listed, permission_for)
    closes: list[Sequence[str]] = []

    def send(args: Sequence[str]) -> str:
        if list(args[:2]) != ["issue", "close"]:
            return run_gh(args)
        closes.append(args)
        return run_gh(args) if apply else ""

    ticked_by = last_tick(comments, permission_for)
    said, last = bound.close_when_done(send, repo, tracker, state, ticked_by, view, permission_for)
    return bool(closes), said.lstrip("; "), frozenset(last.open_parents)


def sweep(run_gh: GhRunner, repo: str, permission_for: PermissionFor, *, apply: bool, day: int) -> PassReport:
    """Judge today's window of the open theme trackers that can be done (a section and a later tick: 2 comments)."""
    counts = open_theme_trackers(run_gh, repo)
    candidates = [number for number, count in counts.items() if count >= 2]
    window = todays_window(candidates, day)
    unread = {number: None if count else frozenset[int]() for number, count in counts.items() if count < 2}
    report = PassReport(left_open=dict.fromkeys(unread, ""), open_parents=dict(unread),
                        later=sorted(set(candidates) - set(window)))
    for at, tracker in enumerate(window):
        try:
            closed, said, still = close_if_done(run_gh, repo, tracker, counts[tracker], permission_for, apply=apply)
        except (ThemeSectionError, OrchestrateDeferError) as exc:
            report.refused[tracker] = " ".join(str(exc).split())
            if RATE_LIMIT_RE.search(str(exc)):
                report.rate_limited = True
                report.later = sorted([*report.later, *window[at + 1:]])
                break
            continue
        if closed:
            report.closed.append(tracker)
        else:
            report.left_open[tracker], report.open_parents[tracker] = said, still
    return report


def render(repo: str, report: PassReport, *, apply: bool) -> str:
    """One line per tracker closed, kept open at the last read or refused, then the counts."""
    done = "closed" if apply else "would close"
    lines = [f"#{number}: {done} (every counted section done)" for number in report.closed]
    lines += [f"#{number}: {said}" for number, said in report.left_open.items() if said]
    lines += [f"#{number}: REFUSED, not closed: {why}" for number, why in report.refused.items()]
    if report.later:
        lines.append(f"left for a later run: {', '.join(f'#{number}' for number in report.later)}")
    lines.append(f"{repo}: {done} {len(report.closed)} theme tracker(s), {len(report.left_open)} left open, "
                 f"{len(report.refused)} refused, {len(report.later)} left for a later run")
    return "\n".join(f"theme-close-done: {line}" for line in lines)


def _today() -> int:
    return dt.datetime.now(dt.UTC).date().toordinal()


def run_pass(run_gh: GhRunner, *, repo: str, apply: bool, today: Callable[[], int] = _today,
             open_parents: dict[int, frozenset[int] | None] | None = None) -> int:
    """The whole pass, printed: on stderr when any tracker was refused, so a caller that keeps only the stderr of a
    failed command reads which and why. 1 when the listing or any tracker was refused; the bound alone is not a
    failure. *open_parents*, when given, receives the trackers left open and their open parents, and nothing after a
    rate limit: making the lost ticks again would send more calls to a GitHub that refuses them."""
    try:
        report = sweep(run_gh, repo, repo_permission(repo), apply=apply, day=today())
    except (ThemeSectionError, OrchestrateDeferError) as exc:
        print(f"theme-close-done: REFUSED, no tracker read: {exc}", file=sys.stderr)
        return 1
    print(render(repo, report, apply=apply), file=sys.stderr if report.refused else sys.stdout)
    if open_parents is not None and report.rate_limited:
        print(f"theme-close-done: {repo}: GitHub refused for its rate limit, so no lost tick is looked for",
              file=sys.stderr)
    elif open_parents is not None:
        open_parents.update(report.open_parents)
    return 1 if report.refused else 0
