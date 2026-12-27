"""``host`` rows of the shared push spool (``scripts/push_spool``): is every submitted commit pushed, and soon enough?

An agent submits its commit and ends, so a request that never ends is work committed, unpushed, with nobody told; and a
refusal is told to a room member who may be gone as well. Both rows read this host's spool folder with the spool's own
readers, and make no GitHub call.

``push_spool_stale``: FAIL when a request older than ``push_spool.stale_hours`` has no final result, or when a request
or result file cannot be read. WARN on a request that was refused or failed in the last 24 h and whose branch nobody
submitted again since: a push by hand is not seen, so it stays WARN until the day is over. Each is named. PASS
otherwise, with the count per final state.

``push_spool_queue_wait``: the wait from submit to the first worker's start, over the requests of the last 24 h. One
that no worker started yet counts at its age, so a jammed spool never reads fast. WARN when the 90th percentile is over
``push_spool.queue_p90_minutes``; NA when the window holds no request.

Both are NA when the repository has no spool or a ``scripts/push_spool.py`` of its own, turned it off
(``push_spool.enabled: false``) or never used it here; UNKNOWN, naming the cause, when the configuration cannot be read.
"""

from __future__ import annotations

import importlib.util
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from check_platform.context import Context
from check_platform.rows import VALUE_CHARS, Row, Status, unknown_row

if TYPE_CHECKING:
    from push_spool.config import Settings
    from push_spool.store import Entry, Spool

SECTION: Final = "host"
PLACE: Final = 180
STALE_ROW: Final = "push_spool_stale"
QUEUE_ROW: Final = "push_spool_queue_wait"
WINDOW_HOURS: Final = 24
STALE_TARGET: Final = ("every push-spool request ends within push_spool.stale_hours, and a refused or failed one is "
                       "submitted again")
QUEUE_TARGET: Final = "nine push-spool requests in ten start within push_spool.queue_p90_minutes of their submission"
STALE_ACTION: Final = ("run `python3 scripts/push_spool status` and read each named request's log; when no worker "
                       "runs, `python3 scripts/push_spool job status` says whether the service is loaded, and "
                       "`python3 scripts/push_spool tick` runs one tick by hand")
QUEUE_ACTION: Final = ("run `python3 scripts/push_spool status`, and read in the push logs where the time goes (the "
                       "static checks, the wait for a CI runner, the push) before changing push_spool.max_workers")


@dataclass(frozen=True)
class Read:
    """The spool as this run found it."""

    settings: Settings
    spool: Spool
    entries: Sequence[Entry]
    now: datetime

    def age(self, entry: Entry) -> timedelta:
        from push_spool.store import parse_stamp  # scripts/

        return self.now - parse_stamp(entry.request.created_at, entry.id) if entry.request else timedelta(0)


def _both(status: Status, value: str) -> list[Row]:
    return [Row(row, SECTION, status, value, target) for row, target in
            ((STALE_ROW, STALE_TARGET), (QUEUE_ROW, QUEUE_TARGET))]


def _read(ctx: Context) -> Read | str:
    """The spool, or why there is none to grade."""
    config = ctx.repo_root / ".hstack.yaml"
    if not config.is_file():
        return f"{config.name} is absent: this repository has no push spool"
    found = importlib.util.find_spec("push_spool")
    if found is None:
        return "scripts/push_spool is absent: this repository has no push spool"
    if found.submodule_search_locations is None:
        return f"{found.origin} is a script of this repository's own, not the package scripts/push_spool"
    from push_spool.config import load  # scripts/, only where the board runs
    from push_spool.store import Spool, entries

    settings, repo = load(config)
    spool = Spool(repo.folder(ctx.home))
    if not settings.enabled:
        return "push_spool.enabled is false"
    if not spool.folder("requests").is_dir():
        return f"nothing was ever submitted on this host ({spool.root})"
    return Read(settings, spool, entries(spool), ctx.now)


def _late(read: Read) -> list[str]:
    """The readable requests that have not ended and are older than the limit."""
    limit = timedelta(hours=read.settings.stale_hours)
    late = [entry for entry in read.entries if entry.request and not entry.error
            and not (entry.result and entry.result.final) and read.age(entry) > limit]
    return [f"{entry.id} ({entry.request.owner_session if entry.request else '?'}) {entry.state} for "
            f"{read.age(entry).total_seconds() / 3600:.1f} h" for entry in late]


def _unanswered(read: Read) -> list[str]:
    """The requests refused or failed in the last :data:`WINDOW_HOURS` whose branch has no later submission."""
    from push_spool.store import parse_stamp  # scripts/

    last = {entry.request.branch: entry.id for entry in sorted(read.entries, key=lambda entry: entry.id)
            if entry.request}
    return [f"{entry.id} ({entry.request.owner_session}) {entry.state}" for entry in read.entries
            if entry.request and entry.result and entry.state in ("refused", "failed")
            and last[entry.request.branch] == entry.id
            and read.now - parse_stamp(entry.result.updated_at, entry.id) <= timedelta(hours=WINDOW_HOURS)]


def stale_row(read: Read) -> Row:
    ended = Counter(entry.state for entry in read.entries if entry.result is not None and entry.result.final)
    broken = [entry.error.replace(f"{read.spool.root}/", "")[:200] for entry in read.entries if entry.error]
    stale, unanswered = [*broken, *_late(read)], _unanswered(read)
    told = f"; not submitted again: {'; '.join(unanswered)}" if unanswered else ""
    counts = ", ".join(f"{number} {state}" for state, number in sorted(ended.items())) or "none ended"
    value = (f"{len(read.entries)} request(s), {counts}; {len(stale)} unreadable or without a result over "
             f"{read.settings.stale_hours:g} h{': ' if stale else ''}{'; '.join(stale)}{told}")
    status = Status.FAIL if stale else Status.WARN if unanswered else Status.PASS
    return Row(STALE_ROW, SECTION, status, value[:VALUE_CHARS], STALE_TARGET, (str(read.spool.root),),
               "" if status is Status.PASS else STALE_ACTION)


def waits(read: Read) -> tuple[list[float], int]:
    """The minutes each request of the window waited, sorted, and how many of them no worker has started yet."""
    from push_spool.store import parse_stamp  # scripts/

    found, queued = [], 0
    for entry in read.entries:
        if entry.request is None or entry.error or read.age(entry) > timedelta(hours=WINDOW_HOURS):
            continue
        started = entry.result.started_at if entry.result else None
        queued += started is None
        until = parse_stamp(started, entry.id) if started else read.now
        found.append((until - parse_stamp(entry.request.created_at, entry.id)).total_seconds() / 60)
    return sorted(found), queued


def queue_row(read: Read) -> Row:
    found, queued = waits(read)
    if not found:
        return Row(QUEUE_ROW, SECTION, Status.NA, f"no request in the last {WINDOW_HOURS} h", QUEUE_TARGET)
    p90 = found[math.ceil(0.9 * len(found)) - 1]
    over = p90 > read.settings.queue_p90_minutes
    value = (f"p90 {p90:.1f} min against {read.settings.queue_p90_minutes:g}, longest {found[-1]:.1f} min, over "
             f"{len(found)} request(s) of {WINDOW_HOURS} h; {queued} not started yet, counted at their age; at most "
             f"{read.settings.max_workers} workers")
    return Row(QUEUE_ROW, SECTION, Status.WARN if over else Status.PASS, value, QUEUE_TARGET, (str(read.spool.root),),
               QUEUE_ACTION if over else "")


def collect(ctx: Context) -> list[Row]:
    try:
        read = _read(ctx)
        return _both(Status.NA, read) if isinstance(read, str) else [stale_row(read), queue_row(read)]
    except Exception as exc:  # reported loudly as UNKNOWN rows, never PASS
        return [unknown_row(STALE_ROW, SECTION, STALE_TARGET, exc), unknown_row(QUEUE_ROW, SECTION, QUEUE_TARGET, exc)]
