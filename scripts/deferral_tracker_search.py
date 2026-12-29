"""One ``gh issue list`` pass of the deferral audit: every row it asked for, or a refusal.

Split out of ``deferral_tracker_probe.py``, which says WHAT the audit looks for; this module reads it to the end.

A truncated scan would print an all-clear for the trackers it happened to reach while other dropped ones stayed unseen,
so a window that came back full is never believed. The count is taken on the RAW rows, before any filter: a window filled
by rows that turn out not to be trackers hides the next page just as effectively.

``--label`` enumerates issues and pages as far as ``--limit`` says, so a listing that fills it is asked again with twice
the limit, up to ``_LABEL_ROWS_MAX``. A limit under ``_SEARCH_RESULT_CAP`` is one a caller chose, and keeps its refusal.

``--search`` goes to GitHub's search, which never returns more than ``_SEARCH_RESULT_CAP`` rows whatever the limit
(hstack#1576). A repository outgrows that: from its 1,000th tracker on, the daily audit could only refuse, so it
reported nothing at all. A search that fills the cap is therefore asked again as two halves of its creation time, and
each half that fills it again likewise. The halves do not overlap and leave nothing out between them. What cannot be
halved is refused: rows all created in one second, or an answer that ignores the creation time it was asked for.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import NamedTuple

from deferral_audit_fields import _SCAN_LIMIT_VAR, _SEARCH_RESULT_CAP, AuditError, _decode_tracker_list

Issue = dict[str, object]
Gh = Callable[[list[str]], str]
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
#: The widest listing asked for by itself. It only ends the doubling when an answer is as long as any limit.
_LABEL_ROWS_MAX = 64_000


class Period(NamedTuple):
    """Issues created from ``first`` to ``last``, both included; ``None`` is open on that side."""

    first: datetime | None = None
    last: datetime | None = None

    def holds(self, instant: datetime) -> bool:
        return (self.first is None or instant >= self.first) and (self.last is None or instant <= self.last)

    def qualifier(self) -> str:
        """The search qualifier, empty for the whole of time."""
        if self == Period():
            return ""
        return " created:" + "..".join(one.strftime(_STAMP) if one else "*" for one in self)


def every_issue(gh: Gh, repo: str, limit: int, selector: list[str]) -> list[Issue]:
    """Every issue ``selector`` (``--label X`` or ``--search X``) names; an :class:`AuditError` when it cannot be sure."""
    if selector[0] == "--search" and limit >= _SEARCH_RESULT_CAP:
        return _search(gh, repo, selector[1])
    while len(rows := _read(gh, repo, selector, limit)) >= limit:
        if not _SEARCH_RESULT_CAP <= limit < _LABEL_ROWS_MAX:
            raise _full(repo, selector, len(rows), limit,
                        f"Re-run with a larger --limit, or raise {_SCAN_LIMIT_VAR} to widen the default.")
        limit = min(2 * limit, _LABEL_ROWS_MAX)
    return rows


def _search(gh: Gh, repo: str, query: str) -> list[Issue]:
    found: list[Issue] = []
    pending = [Period()]
    while pending:
        period = pending.pop()
        selector = ["--search", query + period.qualifier()]
        rows = _read(gh, repo, selector, _SEARCH_RESULT_CAP)
        instants = [_created(repo, row) for row in rows]
        strays = [instant for instant in instants if not period.holds(instant)]
        if strays:
            raise AuditError(f"{repo}: the tracker search {' '.join(selector)!r} returned an issue created at "
                             f"{strays[0]:{_STAMP}}, outside the period it asked for, so no period of it can be trusted "
                             "to be complete.")
        if len(rows) < _SEARCH_RESULT_CAP:
            found += rows
            continue
        halves = _halves(period, instants)
        if not halves:
            raise _full(repo, selector, len(rows), _SEARCH_RESULT_CAP,
                        f"The GitHub search API returns at most {_SEARCH_RESULT_CAP} results, so a larger --limit cannot "
                        "help, and these were all created in one second, so no shorter period can be asked for: narrow "
                        "the query, or rely on the label enumeration, which pages without that ceiling.")
        pending += halves
    return found


def _halves(period: Period, instants: list[datetime]) -> list[Period]:
    """``period`` cut near the middle of the issues seen in it, each part without at least one of them; empty when they
    share one second."""
    ordered = sorted(instants)
    before_last = [instant for instant in ordered if instant < ordered[-1]]
    if not before_last:
        return []
    cut = min(ordered[len(ordered) // 2], before_last[-1])
    return [Period(period.first, cut), Period(cut + timedelta(seconds=1), period.last)]


def _read(gh: Gh, repo: str, selector: list[str], limit: int) -> list[Issue]:
    return _decode_tracker_list(repo, gh(["issue", "list", "--repo", repo, "--state", "all", *selector,
                                          "--limit", str(limit), "--json", "number,title,state,createdAt,body"]))


def _created(repo: str, issue: Issue) -> datetime:
    created = issue.get("createdAt")
    try:
        return datetime.strptime(str(created), _STAMP)
    except ValueError as exc:
        raise AuditError(f"{repo}: tracker #{issue.get('number')} has createdAt {created!r}, which is not a "
                         "YYYY-MM-DDTHH:MM:SSZ instant, so this scan cannot tell whether its search is complete.") from exc


def _full(repo: str, selector: list[str], count: int, limit: int, remedy: str) -> AuditError:
    return AuditError(f"{repo}: the tracker search {' '.join(selector)!r} returned {count} results and so filled its "
                      f"entire window of --limit {limit}. The scan may be truncated, and an unseen tracker would read as "
                      f"accounted for. {remedy}")
