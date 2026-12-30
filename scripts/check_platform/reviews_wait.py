"""``review_wait_p90``: how long a merged PR's reviews waited for their verdict.

Per FRESH verdict, its time minus its start (:data:`DEFINITION`, since 2026-11-27): a head's FIRST verdict from the
creation of the head's pull_request-event CI run, the run that dispatches Agent Review; a LATER verdict of the same
head (a re-review after a FAIL, a body edit or a rerun) from its own Agent Review attempt. Until then every verdict
counted from the head's earliest check suite of any event, so a re-review carried the author's fix time and a
push-event suite could start before the PR existed. A start that cannot be read (a head a force-push dropped, no
pull_request run, no attempt since the previous verdict) measures nothing, and the value counts those by reason.

FAIL over :data:`WAIT_P90_MAX_SECONDS`. The verdicts graded are the first of these that applies, with the whole window
beside them, so that an outage that is over is not read as today's wait for a week:

1. this repository's own verdicts of the last 24 h, from :data:`MIN_REVIEWS` of them on;
2. the whole window, when it is within the target;
3. the last 24 h of every repository on the shared review machines, this one's included (``reviews_pool.day``), from
   :data:`MIN_REVIEWS` verdicts on. A repository with three to six reviews a day never reaches the first rule, and the
   p90 of so few is the slowest one. The machines are shared, so their wait of today is its wait of today, but only
   when the median of its own newest :data:`OWN_NEWEST` verdicts is within the target too: a delay of its own (a slow
   job before the review) does not show at the machines;
4. the whole window, over the target.

Guard tests: tests/test_check_platform/test_check_platform_reviews_wait.py
"""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from check_platform import reviews_listing, reviews_pool, reviews_read
from check_platform.context import Context, parse_instant
from check_platform.reviews_read import MIN_REVIEWS, Review
from check_platform.rows import Row, Status

SECTION = "reviews"
ROW = "review_wait_p90"
WAIT_P90_MAX_SECONDS = 300
#: Its own newest verdicts that must agree before the shared machines' day stands for this repository's.
OWN_NEWEST = 3
DAY = timedelta(hours=24)
WINDOW = f"merged in the last {reviews_listing.WINDOW_DAYS} days"
#: Named in the row's value, so a drop after 2026-11-27 reads as a metric change, not a speed gain.
DEFINITION = ("definition of 2026-11-27: a first verdict waits from its head's pull_request CI run, a re-review from "
              "its own Agent Review attempt")
TARGET = f"reviewer wait p90 <= {WAIT_P90_MAX_SECONDS // 60} min"
ACTION = ("the tail is the head waiting for a review runner: read `ci_agent_review_latency` and `pool_queue_wait` for "
          "where it queued")


@dataclass(frozen=True)
class Own:
    """This repository's measured waits, in seconds: the window's, the last 24 h's, and the newest ones."""

    window: tuple[float, ...]
    today: tuple[float, ...]
    newest: tuple[float, ...]

    @property
    def needs_the_pool(self) -> bool:
        """Too few verdicts today to grade alone, over a window that is past the target."""
        return bool(self.window) and len(self.today) < MIN_REVIEWS and p90(self.window) > WAIT_P90_MAX_SECONDS

    @property
    def newest_within(self) -> bool:
        return len(self.newest) == OWN_NEWEST and statistics.median(self.newest) <= WAIT_P90_MAX_SECONDS


def own(reviews: Sequence[Review], now: datetime) -> Own:
    measured = [(review.at, review.wait_seconds) for review in reviews
                if review.fresh and review.wait_seconds is not None]
    dated = sorted(((parse_instant(at), wait) for at, wait in measured if at), reverse=True)
    return Own(tuple(wait for _at, wait in measured), tuple(wait for at, wait in dated if now - at < DAY),
               tuple(wait for _at, wait in dated[:OWN_NEWEST]))


def p90(values: Sequence[float]) -> float:
    """Nearest rank, so the value is one a verdict really waited."""
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * 9 // 10) - 1)]


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f} min"


def _spread(waits: Sequence[float], rules: str = "") -> str:
    return f"p90 {_minutes(p90(waits))} (median {_minutes(statistics.median(waits))}, n={len(waits)}{rules})"


def pool_day(ctx: Context, reviews: Sequence[Review]) -> reviews_pool.Day:
    """The shared machines' last 24 h; not read when this repository's own verdicts settle the grade."""
    mine = own(reviews, ctx.now)
    return reviews_pool.day(ctx) if mine.needs_the_pool and mine.newest_within else reviews_pool.Day()


def _gaps(fresh: Sequence[Review]) -> str:
    gaps = Counter(r.unmeasured for r in fresh if r.wait_seconds is None)
    named = ", ".join(f"{gaps[key]} {text}" for key, text in reviews_read.UNMEASURED.items() if gaps[key])
    return f"; {sum(gaps.values())} not measured: {named}" if gaps else ""


def _graded(mine: Own, day: reviews_pool.Day, window: str) -> tuple[Sequence[float], str]:
    """The waits to grade and the row's value; ``window`` is the whole window's part of it."""
    if len(mine.today) >= MIN_REVIEWS:
        return mine.today, f"{_spread(mine.today)} in the last 24 h; {WINDOW}: {window}"
    if not (mine.needs_the_pool and mine.newest_within):
        return mine.window, window
    if day.unread:
        return mine.window, f"{window}; the shared review machines' last 24 h could not be read: {day.unread}"
    shared = (*mine.today, *day.waits)
    if len(shared) < MIN_REVIEWS:
        return mine.window, window
    repos = day.repos + bool(mine.today)  # this one counts only with a verdict of its own among those graded
    return shared, (f"{_spread(shared)} in the last 24 h over {repos} {'repository' if repos == 1 else 'repositories'} "
                    f"of the shared review machines, {len(mine.today)} of these verdicts its own; its newest "
                    f"{OWN_NEWEST}: median {_minutes(statistics.median(mine.newest))}; its own, {WINDOW}: {window}")


def row(reviews: Sequence[Review], now: datetime, day: reviews_pool.Day) -> Row:
    fresh = [r for r in reviews if r.fresh]
    mine, note = own(reviews, now), _gaps(fresh)
    if not mine.window:
        return Row(ROW, SECTION, Status.NA, f"no fresh verdict {WINDOW} has a measurable wait{note}; {DEFINITION}",
                   TARGET)
    rules = Counter(r.rule for r in fresh if r.wait_seconds is not None)
    split = f": {rules['first']} first, {rules['rereview']} re-review"
    waits, value = _graded(mine, day, f"{_spread(mine.window, split)}{note}; {DEFINITION}")
    if p90(waits) <= WAIT_P90_MAX_SECONDS:
        return Row(ROW, SECTION, Status.PASS, value, TARGET)
    return Row(ROW, SECTION, Status.FAIL, value, TARGET, (), ACTION)
