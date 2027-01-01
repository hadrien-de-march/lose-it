"""``issues`` section: the open issues whose own date has passed, and the rolling issues nobody rewrites any more.

* ``issues_dated_due``: an issue that states a deadline (:mod:`issue_deadlines`) and is still open after it. WARN, or
  FAIL where ``issue_flow.past_date_grade`` says so, names each; one due within :data:`SOON` is named and changes
  nothing. A tracker of postponed findings, an alarm and an outage are left out: their text quotes other people's
  dates, and other rows grade their age.
* ``issues_rolling_monitors``: a rolling issue whose producer rewrites the text on each run, and has not for longer than
  its ``max_silence_hours``. The alarm then says what was true when the producer last ran. WARN names each. An issue
  that holds its source's ``silent_after`` is over and stays open for a person: it is named and its silence is no WARN.

Which issues are rolling: the sources of ``issue_flow`` in ``.hstack.yaml`` that declare ``max_silence_hours``, and the
freshness watchdog's issue, known by its marker, where that workflow is in the repository
(``check_platform.freshness_workflow``, ``freshness_max_age_hours``). No other hstack producer is a default: the
main-red issue, which carries the watchdog's label, and the dependency audit issue are rewritten only when what they say
changes, so silence is their normal state.

GitHub reads: the open issue listing the drain and source rows of this section read, through the same cache: no call of
their own beside them.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING, Final
from zoneinfo import ZoneInfo

from check_platform import issue_deadlines, issue_flow_rows
from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, Row, Status, unknown_row

if TYPE_CHECKING:
    from issue_flow.config import Settings
    from issue_flow.model import Issue

SECTION: Final = "issues"
PLACE: Final = 30
DATED_ROW: Final = "issues_dated_due"
MONITOR_ROW: Final = "issues_rolling_monitors"
SOON: Final = timedelta(hours=48)
EVIDENCE_CAP: Final = 15
TITLE_CHARS: Final = 60
TARGET_DATED: Final = "no open issue is past the date it states"
TARGET_MONITOR: Final = "every open rolling issue was rewritten by its producer within its `max_silence_hours`"
ACTION_DATED: Final = "finish and close each issue past its date, or write the new date and its reason in its text"
ACTION_UNCLEAR: Final = "write the whole date (day, month and year) in each issue named"
ACTION_MONITOR: Final = ("read the last run of the producer each line names and repair it; close the issue by hand "
                         "only once what it reports is over")
#: A text a report rewrites: its dates belong to what it lists.
_ROLLUP: Final = re.compile(r"<!-- [a-z-]+-rollup:")
#: The kinds of declared source whose text is not the issue's own.
_REPORTED: Final = frozenset({"alarm", "outage", "tracker"})


def _open_issues(ctx: Context) -> list[Issue]:
    from issue_flow import gh_read  # scripts/

    return gh_read.open_issues(ctx.repo, issue_flow_rows._listing_reader(ctx))  # the section's reader


def _own_text(issue: Issue, settings: Settings | None) -> bool:
    """Whether the issue's dates are its own: no tracker, alarm, outage or generated list."""
    from deferral_tracker_probe import (  # scripts/
        TRACKER_BODY_MARKER,
        TRACKER_LABEL_CANONICAL,
        TRACKER_TITLE_PREFIXES,
    )
    from issue_flow.model import classify

    source = classify(issue, settings.sources) if settings else None
    tracker = (issue.title.startswith(TRACKER_TITLE_PREFIXES) or TRACKER_LABEL_CANONICAL in issue.labels
               or TRACKER_BODY_MARKER in issue.body)
    return not tracker and not _ROLLUP.search(issue.body) and (source is None or source.kind.value not in _REPORTED)


def _name(issue: Issue) -> str:
    return f"#{issue.number} {issue.title[:TITLE_CHARS]}"


def _ends(day: date, zone: ZoneInfo) -> datetime:
    """The first instant after *day* in the board's time zone."""
    return datetime.combine(day + timedelta(days=1), time(), tzinfo=zone)


def dated_row(ctx: Context, issues: Sequence[Issue], settings: Settings | None) -> Row:
    zone = ZoneInfo(ctx.board.timezone)
    late: list[tuple[date, str]] = []
    soon: list[tuple[date, str]] = []
    unclear: list[str] = []
    stated = 0
    own = [issue for issue in issues if _own_text(issue, settings)]
    for issue in own:
        found = issue_deadlines.read(issue.title, issue.body, issue.created_at.astimezone(zone).date())
        stated += bool(found.days)
        unclear += [f"not judged: {_name(issue)}: {why}" for why in found.unclear]
        for day in found.days[-1:]:  # the latest date a text states is the one that still holds
            left = _ends(day, zone) - ctx.now
            if left <= SOON:
                (late if left <= timedelta() else soon).append((day, f"{_name(issue)}: {day.isoformat()}"))
    lines = [*(f"past due: {text}" for _, text in sorted(late)), *(f"due soon: {text}" for _, text in sorted(soon)),
             *unclear]
    value = (f"{len(late)} past due, {len(soon)} due within {SOON.total_seconds() / 3600:g} h, {len(unclear)} date(s) "
             f"not judged; {stated} of {len(own)} open issue(s) read state a date")
    past = Status.FAIL if settings and settings.past_date_grade.value == "fail" else Status.WARN
    status = past if late else Status.UNMEASURED if unclear else Status.PASS if stated else Status.NA
    action = ACTION_DATED if late else ACTION_UNCLEAR if unclear else ""
    return Row(DATED_ROW, SECTION, status, value, TARGET_DATED, tuple(lines[:EVIDENCE_CAP]), action)


def monitors(ctx: Context, issues: Sequence[Issue],
             settings: Settings | None) -> tuple[bool, list[tuple[Issue, int | None, str]]]:
    """Whether any rolling issue is known here, and each open one with its hours and its producer. No hours: its own
    text says that the producer is done with it."""
    from issue_flow.model import classify  # scripts/
    from pytest_freshness_watchdog import MARKER

    declared = tuple(source for source in (settings.sources if settings else ()) if source.max_silence_hours)
    found: list[tuple[Issue, int | None, str]] = []
    workflow = ctx.board.freshness_workflow
    shipped = bool(workflow) and (ctx.repo_root / ".github" / "workflows" / str(workflow)).is_file()
    for issue in issues:
        source = classify(issue, settings.sources) if settings else None
        watchdog = shipped and issue.body.lstrip().startswith(MARKER)
        if source is not None and source.max_silence_hours:
            over = not watchdog and bool(source.silent_after) and source.silent_after in issue.body
            found.append((issue, None if over else source.max_silence_hours,
                          ", ".join(source.openers) or f"source `{source.id}`"))
        elif watchdog:
            found.append((issue, ctx.board.freshness_max_age_hours, str(workflow)))
    return shipped or bool(declared), found


def monitor_row(ctx: Context, issues: Sequence[Issue], settings: Settings | None) -> Row:
    known, found = monitors(ctx, issues, settings)
    if not known:
        return Row(MONITOR_ROW, SECTION, Status.NA, "no rolling issue is known here: no source of `issue_flow` "
                   "declares `max_silence_hours`, and the freshness watchdog is not in the repository", TARGET_MONITOR)
    silent, fresh, over = [], [], []
    for issue, hours, producer in found:
        at = issue.edited_at or issue.created_at
        line = f"{_name(issue)}: rewritten {ctx.when(at)}, "
        if hours is None:
            over.append(f"{line}over, left open for a person by {producer}")
        else:
            (silent if ctx.now - at > timedelta(hours=hours) else fresh).append(f"{line}limit {hours} h, by {producer}")
    value = f"{len(found)} open rolling issue(s), {len(silent)} not rewritten in time"
    value += f", {len(over)} over and left open for a person" if over else ""
    lines = tuple([*silent, *fresh, *over][:EVIDENCE_CAP])
    if silent:
        return Row(MONITOR_ROW, SECTION, Status.WARN, f"{value}: {'; '.join(silent)}"[:VALUE_CHARS], TARGET_MONITOR,
                   lines, ACTION_MONITOR)
    return Row(MONITOR_ROW, SECTION, Status.PASS, value, TARGET_MONITOR, lines)


def collect(ctx: Context) -> list[Row]:
    """Both rows from one listing. A failure turns both UNKNOWN and names its cause."""
    try:
        settings = issue_flow_rows._settings(ctx)  # the section's one reader of the block
        issues = _open_issues(ctx)
        return [dated_row(ctx, issues, settings), monitor_row(ctx, issues, settings)]
    except Exception as exc:  # reported loudly as UNKNOWN rows, never as "nothing is late"
        cause = issue_flow_rows._named(exc)
        return [unknown_row(row_id, SECTION, target, cause)
                for row_id, target in ((DATED_ROW, TARGET_DATED), (MONITOR_ROW, TARGET_MONITOR))]
