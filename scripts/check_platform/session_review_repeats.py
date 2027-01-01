"""Section ``reviews``: what a server reviewer says of the session reviews that it repeated, and which it still owes.

A session review that was drawn, or lent in a server reviewer's place, is reviewed once more by a server reviewer, and
both are compared (docs/session-review.md, "The second look"). The rung rows grade how much each reviewer finds. Only
this row says whether a session's review missed what a server found in the SAME change. The audit of the session
reviews counts it in each pass (``scripts/session_review_audit_numbers.py``); the row reads that file and makes no
GitHub call.

* NA: the audit never ran on this host, ``review.session.mode`` is off, or under ``MIN_REVIEWS`` are compared and
  nothing below applies;
* UNKNOWN: the numbers are missing, unreadable or older than two hours, eight missed passes;
* FAIL: the lower end of the interval of the reviews that missed a HIGH lies over :data:`MISSES_MOST`. A review
  counts once, however many it missed: its record keeps the result, not the findings;
* WARN: a drawn review waits for its comparison for more than :data:`OWED_HOURS`;
* PASS otherwise.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from check_platform.context import Context, guarded
from check_platform.reviews_interval import rate_interval
from check_platform.reviews_read import MIN_REVIEWS
from check_platform.rows import Row, Status
from check_platform.session_review_watch import OLD_SECONDS, audit_file, switched_off

SECTION: Final = "reviews"
PLACE: Final = 40
ROW: Final = "session_review_repeats"
SCHEMA: Final = 1  # session_review_audit_numbers.SCHEMA
#: UNVALIDATED: a judgement. A server reviewer reports about 0.2 HIGHs per review, so where each lies in a review of
#: its own, a miss in 5 % of the reviews is a quarter of them.
MISSES_MOST: Final = 0.05
CONFIDENCE: Final = 0.95
#: One comparison runs at a time, two an hour, and none for a day after one that failed.
OWED_HOURS: Final = 48
TARGET: Final = (f"a HIGH missed in at most {MISSES_MOST:.0%} of the repeated session reviews, and each drawn one "
                 f"compared within {OWED_HOURS} h")
COUNTS: Final = ("days", "accepted", "lent", "drawn", "compared", "agree", "miss", "extra", "no_need", "owed")
GUIDE: Final = 'docs/session-review.md, "The second look"'


@dataclass(frozen=True)
class Numbers:
    """What the audit wrote: its counts, when it wrote them, and the time of the oldest owed review (0: none)."""

    counts: dict[str, int]
    at: datetime
    oldest_owed: float


def numbers_file(repo: str) -> Path:
    """The file of the audit's numbers (``session_review_audit_numbers.path_of``)."""
    state = audit_file(repo)
    return state.with_name("numbers." + state.name.split(".", 1)[1])


def read(path: Path) -> Numbers:
    """The numbers of one file; ``ValueError`` names what is wrong with it."""
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        raise ValueError(f"{path} is not of schema {SCHEMA}")
    counts = {name: raw.get(name) for name in COUNTS}
    times = [raw.get(name) for name in ("at", "oldest_owed")]
    if any(type(value) is not int or value < 0 for value in counts.values()) \
            or any(type(value) not in (int, float) or value < 0 for value in times):
        raise ValueError(f"{path} holds no count or no time where one belongs")
    return Numbers({name: int(value or 0) for name, value in counts.items()},
                   datetime.fromtimestamp(float(times[0] or 0), UTC), float(times[1] or 0))


def _value(ctx: Context, said: Numbers, interval: str) -> str:
    got = said.counts
    parts = [f"{got['compared']} session reviews compared with a server's: {got['agree']} agree, {got['miss']} missed "
             f"a HIGH, {got['extra']} found one that the server did not"]
    if interval:
        parts.append(f"share of reviews that missed one or more: {interval}")
    if got["owed"]:
        since = datetime.fromtimestamp(said.oldest_owed, UTC)
        parts.append(f"{got['owed']} of {got['drawn']} drawn ones not compared yet, the oldest since {ctx.when(since)}")
    if got["no_need"]:
        parts.append(f"{got['no_need']} need none (not merged, or merged with another head)")
    return "; ".join(parts) + (f"; {got['accepted']} accepted in {got['days']} days, {got['lent']} of them lent; "
                               f"counted {ctx.when(said.at)}")


def _graded(ctx: Context, said: Numbers) -> Row:
    compared, missed = said.counts["compared"], said.counts["miss"]
    interval = rate_interval(missed, compared, CONFIDENCE) if compared else None
    value = _value(ctx, said, interval.text(MISSES_MOST) if interval else "")
    if interval and interval.above(MISSES_MOST):
        return Row(ROW, SECTION, Status.FAIL, value, TARGET, (), "read the missed HIGHs, each in its repair issue "
                   '("a server review found a HIGH"), and repair what the session reviewer\'s brief leaves out; until '
                   "then `review.session.mode: shadow` lets the server decide")
    if said.counts["owed"] and ctx.now.timestamp() - said.oldest_owed > OWED_HOURS * 3600:
        return Row(ROW, SECTION, Status.WARN, value, TARGET, (), "the last line `second look:` in the log of the "
                   f"session review audit says why no comparison starts; {GUIDE} says what it needs")
    if compared < MIN_REVIEWS:
        return Row(ROW, SECTION, Status.NA, f"{value}; under {MIN_REVIEWS} compared, not graded", TARGET)
    return Row(ROW, SECTION, Status.PASS, value, TARGET)


def _row(ctx: Context) -> Row:
    if not audit_file(ctx.repo).exists():
        return Row(ROW, SECTION, Status.NA, "the audit of the session reviews never ran on this host", TARGET)
    if switched_off(ctx.repo_root):
        return Row(ROW, SECTION, Status.NA, "review.session.mode is off", TARGET)
    file = numbers_file(ctx.repo)
    said = read(file) if file.exists() else None
    if said is None or ctx.now.timestamp() - said.at.timestamp() > OLD_SECONDS:
        found = f"the last numbers of the audit are of {ctx.when(said.at)}" if said else f"the audit wrote no {file}"
        return Row(ROW, SECTION, Status.UNKNOWN, found, TARGET, (), "read the log of the session review audit for its "
                   "last failure, and load the job again with `python3 scripts/session_review_audit.py install`")
    return _graded(ctx, said)


def collect(ctx: Context) -> list[Row]:
    """The one row."""
    return guarded(ROW, SECTION, TARGET, lambda: _row(ctx))
