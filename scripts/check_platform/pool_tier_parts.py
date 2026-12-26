"""One slice of a runs listing, read in parts when it holds more runs than GitHub returns (``pool_tier_github``).

GitHub returns 1,000 runs of a filtered listing, however many match. A 12-hour slice of a busy repository holds more
(hstack, 25 Dec 2026: up to 2,386, in six slices of the week), and a slice cut there made every sample incomplete, so no
``ci_pool_tier_wait_<tier>`` row could pass whatever the waits were. Such a slice is listed in halves, and each half
that is still over the limit in halves again, down to :data:`SHORTEST`. The halves have fixed boundaries, so a settled
part keeps its request path and its cached pages from one board run to the next. The sample's strata stay the slices:
only the listing is split.

No GitHub call is made here: ``read`` is the caller's, on the board's call ceiling.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime, timedelta

from check_platform.pool_tier_sample import Run, slice_end, slice_start, window_slices

#: 12 hours halved four times. A part this short that is still over the limit is cut there, and named.
SHORTEST = timedelta(minutes=45)

#: Lists the runs created from the first instant up to the second, which is not in it, and returns how many match. When
#: the last argument is true it stops at the first page of a listing over the limit.
Read = Callable[[datetime, datetime, bool], int]


def read_slices(since: datetime, horizon: datetime, read: Read, sink: list[Run], cap: int) -> Iterator[str]:
    """:func:`read_parts` of each slice the window ``since`` .. ``horizon`` touches, oldest first."""
    for index in window_slices(since, horizon):
        yield from read_parts(slice_start(index), slice_end(index), horizon, read, sink, cap)


def read_parts(start: datetime, end: datetime, horizon: datetime, read: Read, sink: list[Run],
               cap: int) -> Iterator[str]:
    """``read`` the runs created from ``start`` up to ``end`` into ``sink``, in as many parts as that takes; yields
    what is left out, one line per part cut at ``cap``, as soon as it is cut: a later read may stop the listing. A part
    that begins after ``horizon`` holds no run yet."""
    if start > horizon:
        return
    began, splits = len(sink), end - start > SHORTEST
    total = read(start, end, splits)
    if total < cap or (total == cap and not splits):  # a part that can split stops at its first page, at ``cap`` too
        return
    if not splits:
        minutes = (end - start) // timedelta(minutes=1)
        yield (f"the {minutes} min from {start:%Y-%m-%d %H:%M}Z hold {total} runs, more than the {cap} a listing "
               "returns")
        return
    del sink[began:]  # the first page alone: the halves read those runs again, or leave them out by name
    middle = start + (end - start) / 2
    yield from read_parts(start, middle, horizon, read, sink, cap)
    yield from read_parts(middle, end, horizon, read, sink, cap)
