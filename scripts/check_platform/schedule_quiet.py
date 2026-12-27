"""Since when a quiet repository is awake again: what a late catch-up target owes there (``schedule_cadence``).

Without a launchd backstop the catch-up tick rides on pushes and watchdog completions. While no PR is open, no tick
comes to refresh a watchdog that has nothing to watch, so a target is held to the tick's own bound then. Its short bound
starts again when something wakes the repository: a PR opens, or a tick is created that still waits for its runner.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from check_platform.context import Context, parse_instant
from check_platform.rows import MeasureError

if TYPE_CHECKING:
    from check_platform.schedule_cadence import Run

OLDEST_PR_QUERY = ("query($owner:String!,$name:String!){repository(owner:$owner,name:$name){"
                   "pullRequests(states:OPEN,first:1,orderBy:{field:CREATED_AT,direction:ASC}){nodes{createdAt}}}}")


def read_oldest_open_pr(ctx: Context) -> datetime | None:
    """When the oldest open PR was opened, ``None`` with none open: one read the board's cache shares between rows."""
    owner, _, name = ctx.repo.partition("/")
    answer = ctx.gh.graphql(OLDEST_PR_QUERY, {"owner": owner, "name": name})
    try:
        nodes = answer["data"]["repository"]["pullRequests"]["nodes"]  # type: ignore[index]
        return parse_instant(str(nodes[0]["createdAt"])) if len(nodes) else None
    except (KeyError, TypeError, ValueError) as exc:
        raise MeasureError("gh api graphql", f"expected the oldest open PR, got {answer!r:.200}") from exc


def missed_by_a_tick(ticks: Sequence[Run], due: datetime) -> bool:
    """Whether a tick that ENDED after the target fell ``due``, however long it had queued, left it undispatched. A
    cancelled tick had no turn: a newer one took its place in the queue."""
    return any(tick.conclusion not in ("", "cancelled") and tick.updated_at > due for tick in ticks)


def quiet_bound(ctx: Context, ticks: Sequence[Run], served: datetime, due: datetime,
                bounds: tuple[timedelta, timedelta]) -> tuple[timedelta, str]:
    """The age a target last ``served`` then, and ``due`` again then, may reach, and why. ``bounds``: its own, and the
    tick's. A PR open since before it was due, or a tick waiting since then, leaves its own bound."""
    own, quiet = bounds
    opened = read_oldest_open_pr(ctx)
    woken = [tick.created_at for tick in ticks if not tick.conclusion] + ([opened] if opened else [])
    if not woken:
        return quiet, "quiet: no PR open and no tick since it fell due, so the tick's own bound holds"
    if min(woken) <= due:
        return own, ""
    return min(quiet, min(woken) - served + own), (f"quiet until {ctx.when(min(woken))}: the first PR or tick since it "
                                                   f"fell due, and its own bound counts from there")
