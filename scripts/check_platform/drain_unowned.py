"""Row ``issues_followup_unowned``: each deferral tracker with postponed findings over 72 h old that nobody works on.

``issues_followup_pickup`` grades the ages of a theme and names no tracker. ``issues_tracker_tail/<N>`` names one that
no pull request ever named, so a partial follow-up hides the rest of a theme tracker's list. Here each old list is asked
for, by the drain's own rules (``followup_drain/owners.py``): an open pull request, a branch committed to within
``branch_idle_hours``, a live writer lease or pickup claim, a batch taken from this host's queue. A theme tracker's
section ages from its parent's merge; a tracker of one parent, which the drain does not batch, from its own creation.

Reads: the drain's reading and its issue listing, and the open pull requests of ``review_delivery``, all from the
board's cache in a full run. Branches are the ones this checkout knows; leases, claims and the queue are this host's.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING, Final

from check_platform import merge_flow_clean, review_delivery
from check_platform.context import Context
from check_platform.review_refusals import listed
from check_platform.reviews_listing import fail
from check_platform.rows import VALUE_CHARS, Row, Status

if TYPE_CHECKING:
    from followup_drain.config import Settings
    from followup_drain.model import OpenSection, Reading

    Holder = Callable[[OpenSection], str | None]

ROW: Final = "issues_followup_unowned"
SECTION: Final = "issues"
ONE_PARENT: Final = "one parent"


def target(hours: int) -> str:
    return f"every postponed finding over {hours} h old has somebody working on it (followup_drain.unowned_hours)"


def _text(pr: dict[str, object], key: str) -> str:
    value = pr.get(key)
    if not isinstance(value, str):
        raise fail(f"open PR #{pr.get('pr')} carries no {key}, so whether it owns a tracker is unknown")
    return value


def one_parent_lists(ctx: Context, reading: Reading) -> list[OpenSection]:
    """The open trackers of one parent each, from the listing the drain's reading was made of."""
    if not reading.per_parent:
        return []
    from _deferral_theme_sections import tracker_theme  # noqa: PLC0415 - scripts/
    from deferral_tracker_match import parse_source_shas  # noqa: PLC0415
    from followup_drain.model import OpenSection  # noqa: PLC0415
    from followup_drain.trackers import LABEL  # noqa: PLC0415
    from issue_flow.gh_read import open_issues  # noqa: PLC0415
    from reconcile_deferred_trackers import parent_of  # noqa: PLC0415

    from check_platform.issue_flow_rows import _listing_reader  # noqa: PLC0415

    return [OpenSection(tracker=issue.number, theme=ONE_PARENT,
                        parent=parent_of(issue.body, issue.title) or issue.number,
                        source_sha=next(iter(parse_source_shas(issue.body)), ""), owner="any",
                        aged_from=issue.created_at, parent_merged=False, place="", findings=(), size=0)
            for issue in open_issues(ctx.repo, _listing_reader(ctx))
            if LABEL in issue.labels and not tracker_theme(issue.title, issue.body)]


def holder_of(ctx: Context, settings: Settings, trackers: frozenset[int]) -> Holder:
    """Who works on a section, from what the board and this host already hold."""
    from followup_drain import branches, decide, owners, store  # noqa: PLC0415 - scripts/

    pulls = [owners.Pull(int(str(pr["pr"])), _text(pr, "title"), _text(pr, "body"), _text(pr, "branch"))
             for pr in review_delivery.open_prs(ctx)]
    idle = timedelta(hours=settings.branch_idle_hours)
    live = [one for one in branches.known_here(ctx.repo_root) if ctx.now - one.committed <= idle]
    lease = merge_flow_clean.writer_leases(ctx) or (lambda _number: None)  # no lease module: nobody can take one
    who = owners.Builders(ctx.repo, pulls, live, lease, owners.claim_reader(ctx.repo), trackers)
    hold = timedelta(hours=settings.hold_hours)
    queue = decide.load(store.state_dir(ctx.repo, ctx.home) / store.LEDGER)
    taken = {key: q.taken_by for q in queue if q.taken_by and q.taken_at and ctx.now - q.taken_at <= hold
             for key in q.keys}
    return lambda section: taken.get(section.key) or who.holder(section.tracker, section.parent, section.source_sha)


def _lines(ctx: Context, free: list[OpenSection], lists: list[OpenSection]) -> list[str]:
    """One line per tracker, the oldest list first."""
    found = []
    for tracker in {section.tracker for section in free}:
        mine = sorted((one for one in free if one.tracker == tracker), key=lambda one: one.aged_from)
        whole = sum(one.tracker == tracker for one in lists)
        days = (ctx.now - mine[0].aged_from).total_seconds() / 86400
        parent = f" (parent #{mine[0].parent})" if mine[0].parent != tracker else ""
        what = "" if mine[0].theme == ONE_PARENT else f"{len(mine)} of {whole} open section(s), oldest "
        found.append((days, f"#{tracker} ({mine[0].theme}): {what}{days:.1f} d{parent}"))
    return [line for _, line in sorted(found, reverse=True)]


def _unowned(old: list[OpenSection], holder: Holder, unread: list[str]) -> list[OpenSection]:
    """The lists nobody holds; one whose holder cannot be read becomes a line of *unread*."""
    from followup_drain.model import SectionReadError, section_name  # noqa: PLC0415 - scripts/

    free = []
    for section in old:
        try:
            if holder(section) is None:
                free.append(section)
        except SectionReadError as exc:
            unread.append(f"{section_name(section.tracker, section.parent)}: {exc}")
    return free


def build(ctx: Context, settings: Settings, reading: Reading) -> Row:
    hours, unread = settings.unowned_hours, list(reading.unread)
    lists = [*reading.sections, *one_parent_lists(ctx, reading)]
    old = [one for one in lists if ctx.now - one.aged_from > timedelta(hours=hours)]
    trackers = frozenset(one.tracker for one in lists)
    free = _unowned(old, holder_of(ctx, settings, trackers), unread) if old else []
    lines = _lines(ctx, free, lists)
    value = f"{len(lines)} tracker(s) with findings over {hours} h that nobody works on"
    value += f"; {len(unread)} tracker(s) or section(s) not measured" if unread else ""
    evidence = (*lines, *(f"not measured: {line}" for line in unread))
    value += f": {listed(lines, VALUE_CHARS - len(value) - 2)}" if lines else ""
    if unread:  # a list that was not read may be the oldest one
        return Row(ROW, SECTION, Status.UNKNOWN, value, target(hours), evidence,
                   "repair what each `not measured` line names, then rerun `scripts/check-platform --section issues`")
    if lines:
        return Row(ROW, SECTION, Status.WARN, value, target(hours), evidence,
                   "start a follow-up for the oldest named one; for a theme tracker "
                   "`python3 scripts/followup_drain plan` gives its batch")
    return Row(ROW, SECTION, Status.PASS, value, target(hours))
