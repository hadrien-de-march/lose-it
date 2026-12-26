"""``backlog`` rows ``backlog_theme/<theme>``: a theme's open deferral trackers, ONE row per theme (plan row n17).

A theme may hold several open trackers (``Deferred MEDIUM findings, theme <x>``), because a full one rolls to a new
one, and they are drained together. One ``backlog_issue/<N>`` row for each made the open work look many times larger
than it is, so a theme's trackers count as ONE open item. The trackers themselves are unchanged. Every other open issue
keeps its own row, a per-parent tracker (``Deferred MEDIUM findings from #<parent>``) included.

A tracker is known by the EXACT title the deferral tooling writes (``backlog_theme_cap.THEME``). A title that starts
like one and is not one keeps its own ``backlog_issue/<N>`` row, flagged (:func:`flag`): it is never folded silently.

The row's status is the WORST its trackers would each have had as a ``backlog_issue/<N>`` row: FAIL while no open PR
closes or addresses one of them, else WARN, so one idle tracker still turns its theme FAIL. A partial follow-up's
``Refs #<N>`` is neither signal, there as here: the tracker keeps sections that PR does not close. The row names how
many trackers and open sections there are, the age of the oldest and the oldest numbers; the evidence lists every
tracker with its own reading, its open sections and the PR that sealed it. A sealed tracker counts while GitHub lists
it open: it takes no new section, and what it holds is still to do.

Sections are counted by ``_theme_void_bodies.void_checked_section_state``, the deferral tooling's own reading (sections
and seals by writers only, a partial's void seal read past, a tick by anyone else ignored), over the comments the
``issues_theme_cap`` rows read and through the board's cache. So a count that succeeds costs no GitHub call of its own,
except one permission read for an author who wrote only a supersede tick; a failed read is not cached, so the cap rows
try it again. A theme whose comments or ages cannot be read is one UNKNOWN row naming the cause, never a guessed count.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Final, Protocol

from check_platform import backlog_theme_cap, backlog_tracker_tail
from check_platform.context import Context, parse_instant
from check_platform.rows import MeasureError, Row, Status, unknown_row

if TYPE_CHECKING:
    from _deferral_theme_close import SectionState

SECTION = "backlog"
ROW = "backlog_theme"
TARGET = "a theme's open deferral trackers count as one open item, and an open PR closes or addresses each"
ACTION_COVERED = "drive the named PRs to merge; the follow-up that names every open section closes its tracker"
#: The oldest tracker numbers a row's value names.
OLDEST_NAMED: Final = 3
#: What every theme tracker's title starts with; one that is no ``THEME`` title was typed or edited by hand.
_THEME_START: Final = "Deferred MEDIUM findings, theme"
Grade = Callable[[int], tuple[Status, str]]


class Tracker(Protocol):
    """An open issue of the ``backlog`` listing (``backlog.Item``)."""

    @property
    def number(self) -> int: ...

    @property
    def title(self) -> str: ...

    @property
    def created(self) -> str: ...


def theme_of(title: str) -> str | None:
    """The theme of a tracker titled exactly as the deferral tooling writes it, else ``None``."""
    found = backlog_theme_cap.THEME.match(title)
    return found.group(1) if found else None


def flag(title: str) -> str:
    """The note an issue row carries when its title looks like a theme tracker's and is not one."""
    odd = title.startswith(_THEME_START) and theme_of(title) is None
    return " [FLAG: no deferral tool writes this theme title, so it counts as an ordinary issue]" if odd else ""


def by_theme(issues: Sequence[Tracker]) -> dict[str, list[Tracker]]:
    """The theme trackers of *issues* by theme, in name order, each theme's oldest first."""
    grouped: dict[str, list[Tracker]] = {}
    for issue in issues:
        theme = theme_of(issue.title)
        if theme is not None:
            grouped.setdefault(theme, []).append(issue)
    return {theme: sorted(found, key=lambda t: (t.created, t.number)) for theme, found in sorted(grouped.items())}


def _state_reader(ctx: Context) -> Callable[[int], SectionState]:
    """``number`` -> that theme tracker's sections, seal and ticks; a refusal names the tracker."""
    permission_for = backlog_theme_cap.permission_reader(ctx.gh, ctx.repo)

    def read(number: int) -> SectionState:
        from _deferral_theme_sections import ThemeSectionError  # scripts/, beside check_platform/ on the PYTHONPATH
        from _theme_void_bodies import void_checked_section_state

        try:
            found = backlog_theme_cap.comments(ctx.gh, ctx.repo, number)
            return void_checked_section_state(found, permission_for, run_gh=lambda args: ctx.gh.run(list(args)),
                                              repo=ctx.repo, tracker=number)
        except (ThemeSectionError, MeasureError) as exc:
            raise MeasureError(backlog_theme_cap.COMMAND, f"tracker #{number}: {exc}") from exc

    return read


def _line(number: int, graded: tuple[Status, str], state: SectionState) -> str:
    """One tracker's evidence: ``#12 FAIL: no open PR closes or addresses it; 3 open section(s), sealed by #40``."""
    seal = "" if state.sealed_by is None else f", sealed by #{state.sealed_by}"
    return f"#{number} {graded[0].value}: {graded[1]}; {len(state.open_sections)} open section(s){seal}"


def theme_row(theme: str, trackers: Sequence[Tracker], graded: Mapping[int, tuple[Status, str]],
              states: Mapping[int, SectionState], now: datetime) -> Row:
    """The row of one theme, its trackers oldest first; *graded* is each one's ``backlog_issue`` status and reading,
    *states* each one's sections and seal."""
    idle = [t.number for t in trackers if graded[t.number][0] is Status.FAIL]
    oldest = ", ".join(f"#{t.number}" for t in trackers[:OLDEST_NAMED])
    days = (now - parse_instant(trackers[0].created)).total_seconds() / 86400
    sections = sum(len(states[t.number].open_sections) for t in trackers)
    value = (f"theme {theme}: {len(trackers)} open tracker(s) count as 1, {sections} open section(s), oldest "
             f"{days:.0f} d ({oldest}); {len(idle)} that no open PR closes or addresses")
    evidence = tuple(_line(t.number, graded[t.number], states[t.number]) for t in trackers)
    action = f"start with #{idle[0]}: {backlog_tracker_tail.THEME_ACTION.format(n=idle[0])}" if idle else ACTION_COVERED
    return Row(f"{ROW}/{theme}", SECTION, Status.FAIL if idle else Status.WARN, value, TARGET, evidence, action)


def rows(ctx: Context, issues: Sequence[Tracker], grade: Grade) -> list[Row]:
    """One row per theme with an open tracker; *grade* gives a tracker's ``backlog_issue`` status and reading."""
    read = _state_reader(ctx)
    out: list[Row] = []
    for theme, trackers in by_theme(issues).items():
        try:
            states = {t.number: read(t.number) for t in trackers}
            out.append(theme_row(theme, trackers, {t.number: grade(t.number) for t in trackers}, states, ctx.now))
        except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never swallowed
            out.append(unknown_row(f"{ROW}/{theme}", SECTION, TARGET, exc))
    return out


def cap_rows(ctx: Context, issues: Sequence[Tracker]) -> list[Row]:
    """The ``issues_theme_cap`` rows (16 KB cap of open sections); their own failed read is ONE UNKNOWN row."""
    try:
        return backlog_theme_cap.rows(ctx.gh, ctx.repo, issues)
    except Exception as exc:  # noqa: BLE001 - reported loudly as an UNKNOWN row, never swallowed
        return [unknown_row(backlog_theme_cap.ROW, SECTION, backlog_theme_cap.TARGET, exc)]
