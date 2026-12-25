"""Read a workflow-run listing longer than GitHub serves, in slices of time.

GitHub serves at most :data:`SERVED` runs of one filtered listing, ten pages of a hundred, whatever its
``total_count`` says: a reader that stops there may miss the red run, and a count of exactly :data:`SERVED` may be a
capped one.

:func:`rows` walks a listing newest first. When all :data:`SERVED` rows of a slice were read, it goes on with a slice
that ends at the creation time of the oldest row read, that second included, and drops the rows already seen. A
listing below the cap costs the same reads as before.

A run that leaves between two pages moves an older one over the page boundary, unread; one that enters is itself unread,
while the row it pushed over the boundary comes again and fills the count. So when the total moves, or a page repeats a
run of an earlier page, the slice is read again from its first page. A run found only then comes after older ones.

What becomes of the page that showed the move depends on the caller. One that may stop at any row gets none of it
before the slice is read again: an older green on that page would end its walk while the run that entered, perhaps a
newer red, is unread. One that reads the listing whole asks for ``every_version`` and gets that page too, so a run
GitHub served twice with different content reaches it both times and it can refuse the pair.

It never returns a partial answer. :class:`ListingIncomplete` names the reason when a page comes back empty before the
total, when ten pages hold fewer than :data:`SERVED` rows, when a slice still moves after :data:`REREADS` more readings,
when more than :data:`SERVED` runs were created in one second, or past :data:`MAX_SLICES`. ``deploy_evidence_api`` turns
it into its own error, the gate's UNKNOWN.
"""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterator

Row = dict[str, object]
#: ``read(query, page)``: the rows of one page and the listing's ``total_count``.
ReadPage = Callable[[str, int], tuple[list[Row], int]]

PAGE_ROWS = 100
#: GitHub answers no row past this page, whatever the total.
MAX_RUN_PAGES = 10
SERVED = PAGE_ROWS * MAX_RUN_PAGES
#: A bound on one walk, not a target: 10,000 runs. The reads also stay inside the caller's own deadline.
MAX_SLICES = 10
#: How often one slice is read again because the listing moved while it was paged.
REREADS = 2


class ListingIncomplete(RuntimeError):
    """The listing could not be read whole, so nothing may be concluded from what is missing."""


def rows(read: ReadPage, query: str, *, every_version: bool = False) -> Iterator[Row]:
    """Every run matching ``query``, newest first (but one that entered meanwhile), read lazily; an equal row once.

    ``every_version``: only for a caller that never stops early (see the module's text)."""
    seen: dict[object, Row] = {}
    asked = query
    for _ in range(MAX_SLICES):
        known, part = len(seen), _Slice(read, asked, every_version)
        for row in part.rows():
            identity = row.get("id")
            if identity is None or seen.get(identity) != row:
                seen[identity] = row
                yield row
        if part.whole:
            return
        if len(seen) == known:
            raise ListingIncomplete(f"more than {SERVED} runs were created in the second {part.oldest}: no slice of "
                                    "time can separate them")
        asked = until(query, part.oldest)
    raise ListingIncomplete(f"more than {SERVED} runs in each of {MAX_SLICES} slices; narrow the query")


def until(query: str, stamp: str) -> str:
    """``query`` bounded above by ``stamp`` (that second included), its lower ``created`` bound kept."""
    if not stamp:
        raise ListingIncomplete(f"more than {SERVED} runs match and one names no created_at to slice them by")
    parts = query.split("&")
    bounds = [part for part in parts if part.startswith("created=")]
    if not bounds:
        return f"{query}&created=%3C%3D{stamp}"
    if len(bounds) > 1 or not bounds[0].startswith("created=>="):
        raise ListingIncomplete(f"more than {SERVED} runs match and {bounds} is not one `created=>=` bound to slice")
    since = bounds[0].removeprefix("created=>=")
    return "&".join(f"created={since}..{stamp}" if part == bounds[0] else part for part in parts)


class _Slice:
    """One listing as GitHub serves it: at most :data:`SERVED` rows."""

    def __init__(self, read: ReadPage, query: str, every_version: bool) -> None:
        self._read, self._query, self._every_version = read, query, every_version
        #: Whether the last pass read every matching run.
        self.whole = False
        #: The oldest creation time read, ``""`` when a row named none.
        self.oldest = ""

    def rows(self) -> Iterator[Row]:
        moved = ""
        for _ in range(REREADS + 1):
            moved = yield from self._pass()
            if not moved:
                return
        raise ListingIncomplete(f"{moved}; read {REREADS + 1} times, the listing never held still")

    def _pass(self) -> Generator[Row, None, str]:
        """One reading of the pages; its return value says how the listing moved, ``""`` when it held still."""
        count = before = 0
        stamps: list[str] = []
        passed: set[object] = set()
        for page in range(1, MAX_RUN_PAGES + 1):
            found, total = self._read(self._query, page)
            if self._every_version:
                yield from found
            if total < before:
                return f"the total fell from {before} to {total} at page {page}"
            if page > 1 and total > before:
                return f"the total rose from {before} to {total} at page {page}"
            here = {row["id"] for row in found if row.get("id") is not None}
            if again := here & passed:
                return f"page {page} repeats run {min(again, key=str)} of an earlier page"
            if not self._every_version:
                yield from found  # only now: this page is not known to have moved
            passed |= here
            before, count = total, count + len(found)
            stamps += [str(row.get("created_at") or "") for row in found]
            if count >= total and total < SERVED:
                self.whole = True
                return ""
            if not found:
                raise ListingIncomplete(f"page {page} is empty at {count} of {total}")
        if count < SERVED:
            raise ListingIncomplete(f"{MAX_RUN_PAGES} pages hold {count} runs, not the {SERVED} a longer listing fills")
        self.oldest = min(stamps)
        return ""
