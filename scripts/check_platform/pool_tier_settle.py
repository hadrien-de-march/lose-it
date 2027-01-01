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

How long the pages of a listing are kept is here too (:func:`part_ttl`, :func:`receipt_ttl`): a slice that ended gets
no new run, so what was read of it late enough stays true until a run of it is deleted. They are kept across a change of
the board's settings (:func:`page_key`): on 31 December 2026 one more consumer in the configuration had the week's
1,034 pages of ended slices asked for again, and the next board's 450 s were over in the middle of the lists. What a
board run records about itself stays under its settings, so an offline replay of it refuses a page that a later board
run read again under other settings (:func:`kept_page`): the draw of one run is never graded on the list of another.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import unquote

from check_platform.answer_cache import lasting_key
from check_platform.context import TTL_SETTLED_SECONDS, Context
from check_platform.owner_reader import owner_json_key, owner_runner
from check_platform.pool_tier_jobs import UNREAD_KEY
from check_platform.pool_tier_sample import Run, slice_index
from check_platform.rows import BOARD_COMMAND, MeasureError

#: The listings stop this long before the board run: a run created in the last seconds may not be listed yet.
LISTING_LAG_SECONDS = 120
#: How long a page of a window that still gets runs is kept.
LISTING_TTL_SECONDS = TTL_SETTLED_SECONDS
#: A slice that ended this long ago is settled: a run of it still running is rare.
SETTLED_SLICE_AFTER_SECONDS = 6 * 3600
#: A page read within this time of its slice settling is kept this long and read once more, for the rare run that was
#: still running. One read later is final. Every page of the week used to be read again each day: on 29 December 2026
#: those of one evening ran out together, 196 were read in one board run where the ones before it that day read 51 to
#: 89, and the sample's time was over in the middle of the lists.
SETTLED_SLICE_TTL_SECONDS = 86400


def listing_horizon(ctx: Context) -> datetime:
    """The instant every listing stops at, fixed before the first page is read. It is kept as long as the pages listed
    under it, so a later board run and an offline one ask for the same window and read the same cached pages."""
    key = "tier-wait:horizon"
    at = ctx.gh.remember(key, LISTING_TTL_SECONDS, lambda: int(ctx.now.timestamp()) - LISTING_LAG_SECONDS)
    if type(at) is not int:
        raise MeasureError(f"read the cached {key}", f"expected a whole epoch second, got {at!r}")
    return datetime.fromtimestamp(at, tz=UTC)


def slice_ttl(ended_for: float) -> float:
    """How old a kept page of a slice that ended ``ended_for`` seconds ago may be. A page read BEFORE the slice settled
    lists runs as running that have finished since, so it is kept no longer than any other page."""
    settled_for = ended_for - SETTLED_SLICE_AFTER_SECONDS
    final_for = settled_for - SETTLED_SLICE_TTL_SECONDS
    return max(LISTING_TTL_SECONDS, min(SETTLED_SLICE_TTL_SECONDS, settled_for), final_for)


def lasting(ctx: Context, key: str) -> str:
    """The key of what GitHub said of a listing. No setting of the board changes it."""
    return lasting_key(ctx.evidence.github_login, key)


def page_key(ctx: Context, member: str, path: str, jq: str) -> str:
    """The key the listing page ``path`` of ``member``, reduced by ``jq``, is kept under."""
    owned = owner_runner(ctx.repo.split("/", 1)[0], member) is not None
    return lasting(ctx, owner_json_key(path, jq, owned=owned))


def kept_page(ctx: Context, key: str, ttl: float, live: Callable[[], object]) -> object:
    """The listing page kept under ``key`` (:func:`page_key`), else ``live()``. Every answer of a board run carries the
    instant that run began, so a page newer than the record a replay is asked to show was read by a later board run,
    under other settings: the replay is refused, naming it. (A later run under the same settings has its own record; an
    interrupted one has none, which ``Unread.finish`` refuses.)"""
    answer = ctx.gh.remember(key, ttl, live)
    read, recorded = ctx.gh.answered_at(key), ctx.gh.answered_at(UNREAD_KEY)
    if ctx.offline and read is not None and recorded is not None and read > recorded:
        raise MeasureError(f"{BOARD_COMMAND} --offline", "a later board run under other settings read this list again, "
                           f"so the recorded one cannot be shown: {key}; rerun without --offline")
    return answer


def receipt_key(ctx: Context, member: str, created: str, runs: Iterable[int]) -> str:
    """The key of the check that the pages of one listing, which hold ``runs``, are one listing."""
    digest = hashlib.sha256(repr(list(runs)).encode()).hexdigest()[:16]
    return lasting(ctx, f"tier-wait:verified:{member}:{created}:{digest}")


def _gone_key(ctx: Context, member: str, instant: datetime) -> str:
    return lasting(ctx, f"tier-wait:run-gone:{member}:{slice_index(instant)}")


def run_is_gone(ctx: Context, member: str, run: Run) -> None:
    """GitHub answered 404 for ``run``, which the kept list of its slice still names: :func:`part_ttl` has the next
    live board run read that slice's lists again, so a deleted run is not asked for to the end of the window."""
    ctx.gh.remember(_gone_key(ctx, member, run.created), -1.0, lambda: run.id)


def part_ttl(ctx: Context, member: str, start: datetime, end: datetime) -> float:
    """:func:`slice_ttl` for the part ``start`` .. ``end`` of a slice; a page read before a run of that slice was found
    gone is older than what it returns."""
    kept, gone_at = slice_ttl((ctx.now - end).total_seconds()), ctx.gh.answered_at(_gone_key(ctx, member, start))
    return kept if gone_at is None else min(kept, ctx.now.timestamp() - gone_at - 1)


def receipt_ttl(page_ttl: float) -> float:
    """How old the check that a listing's pages are one listing may be, its pages being kept ``page_ttl`` seconds. The
    listing of a settled slice can only lose a run, so its check stands as long as its pages do. Any other is
    checked at every board run: runs still enter it, or change places while it is read."""
    return page_ttl if page_ttl > LISTING_TTL_SECONDS else -1.0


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
