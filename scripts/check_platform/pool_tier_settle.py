"""Whether the pages of one runs listing are ONE listing, for ``ci_pool_tier_wait_<tier>`` (``pool_tier_github``).

GitHub lists runs newest first by their creation SECOND. Runs created in the same second (one push starts several
workflows) come in no fixed order: measured 2026-12-24 on 45 cached pages read again a day later, 14 had runs at other
places, every one among runs of its own second, with the same total and the same runs. So an order is never compared:

* a first page that reads the same runs in another order is the same page, and so is one whose last second reaches over
  the page end and gave some of its runs in exchange for others (:meth:`Pages.first_page_change`);
* such an exchange BETWEEN two page reads repeats one run of that second on the next page and loses another. The lost
  one is read by asking for that second alone (:meth:`Pages.tied_seconds`): one more page, read in one answer;
* what proves a listing of several pages whole is its SET of runs: as many distinct runs as every page counted
  (:meth:`Pages.missing`).

Any other change (another total, a run nobody listed, runs of two seconds exchanged) is a listing that MOVED, a deleted
run for instance: :class:`ListingMoved`. It is read once more (:class:`Unsettled`), on the same call ceiling. One that
moves again is left out and named, and the other listings are still graded, as an incomplete sample.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import unquote

from check_platform.context import Context
from check_platform.pool_tier_sample import Run
from check_platform.rows import MeasureError


class ListingMoved(MeasureError):
    """The runs a listing holds changed while its pages were read: the pages are not one listing."""


class Pages:
    """The runs of one listing as its pages come in, after page 1 counted ``total`` runs."""

    def __init__(self, total: int, first: list[Run]) -> None:
        self.total = total
        self.first = [run.id for run in first]
        self.runs = {run.id: run for run in first}
        self.repeated: list[tuple[Run, int]] = []

    def add(self, page: int, again: int, runs: list[Run]) -> str | None:
        """Page ``page``, which counted ``again`` runs. Why it is no page of this listing, or ``None``."""
        if again != self.total:
            return f"page 1 counted {self.total} runs, page {page} counts {again}"
        self.repeated.extend((run, page) for run in runs if run.id in self.runs)
        self.runs.update((run.id, run) for run in runs)
        return None

    def tied_seconds(self) -> list[datetime]:
        """The creation seconds of the repeated runs: a run lost at a page end is of one of them."""
        return sorted({run.created for run, _page in self.repeated})

    def add_second(self, runs: list[Run]) -> None:
        self.runs.update((run.id, run) for run in runs)

    def missing(self, cap: int) -> str | None:
        """Why the runs read are not the ``total`` counted (of a listing over ``cap``, the ``cap`` GitHub returns), or
        ``None``."""
        found = len(self.runs)
        if found == self.total or self.total > cap <= found:
            return None
        repeats = "".join(f"run {run.id} repeated on page {page} at total_count {self.total}, "
                          for run, page in self.repeated[:1])
        return f"{repeats}{found} distinct runs read of {self.total} counted"

    def first_page_change(self, again: int, now: list[int]) -> str | None:
        """What moved on page 1, read again after the others as ``now`` with total ``again``, or ``None``. Runs of ONE
        second that changed places over the page end are no move: they are all in the listing. The message names the
        runs that left and entered, never the 100 entries of each read: the row value is cut at a few hundred
        characters and would hide the change."""
        gone, new = [run for run in self.first if run not in now], [run for run in now if run not in self.first]
        listed = all(run in self.runs for run in new)
        seconds = {self.runs[run].created for run in gone + new} if listed else set()
        if again == self.total and listed and len(gone) == len(new) and len(seconds) <= 1:
            return None
        return (f"the first page changed at total_count {self.total} -> {again}: left {gone[:4]} ({len(gone)}), "
                f"entered {new[:4]} ({len(new)})")


def _recorded(key: str, saved: object) -> ListingMoved:
    if not isinstance(saved, list) or [type(part) for part in saved] != [str, str]:
        raise MeasureError(f"read the cached {key}", f"expected [command, detail], got {str(saved)[:200]!r}")
    return ListingMoved(*saved)


@dataclass
class Unsettled:
    """The listings of one board run that moved while they were read."""

    #: The member of each listing read a second time.
    reread: list[str] = field(default_factory=list)
    #: ``(member, created range, what moved)`` of each listing that moved twice: none of its runs is counted.
    left_out: list[tuple[str, str, ListingMoved]] = field(default_factory=list)

    def read(self, ctx: Context, member: str, created: str, sink: list[Run], listing: Callable[[], int]) -> int:
        """``listing()``, which reads one listing into ``sink`` and returns its total, called once more when it moved.
        Moved twice, its runs are taken out of ``sink``, it is recorded in :attr:`left_out` and counts 0. That is kept
        in the cache, so an offline replay leaves the same listing out: its pages were evicted."""
        key, start = f"tier-wait:listing-moved:{member}:{created}", len(sink)
        saved = ctx.gh.peek(key, 0.0) if ctx.offline else None
        if saved is not None:
            self.left_out.append((member, created, _recorded(key, saved)))
            return 0
        ctx.gh.discard([key])
        try:
            return listing()
        except ListingMoved as exc:
            print(f"check-platform: {exc}; retrying the tier-wait listing once", file=sys.stderr)
        del sink[start:]
        self.reread.append(member)
        try:
            return listing()
        except ListingMoved as exc:
            del sink[start:]
            self.left_out.append((member, created, exc))
            print(f"check-platform: {member}: the runs created {unquote(created)} are left out, the listing moved "
                  f"again: {exc}", file=sys.stderr)
            if not ctx.offline:
                record = [exc.command, exc.detail]
                ctx.gh.remember(key, -1.0, lambda: record)
        return 0

    def note(self, listed: int, truncated: list[str]) -> None:
        """Name every listing left out in ``truncated``, so nothing grades PASS. With no run ``listed`` by any other
        listing there is nothing to grade: the first one is raised."""
        if self.left_out and not listed:
            raise self.left_out[0][2]
        truncated.extend(f"{member}: the runs created {unquote(created)} are left out, {exc.detail}"
                         for member, created, exc in self.left_out)
