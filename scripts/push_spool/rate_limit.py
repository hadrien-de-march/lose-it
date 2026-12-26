"""GitHub's rate limit in a push's output: was it the ONLY thing that refused the push, and when may it be tried again.

A push that failed on the rate limit alone is not the author's to fix, so it goes back in the queue, spends none of its
attempts and is due after the limit ends. In the reference consumer, on 2026-12-15, every push of the window failed
after three tries within minutes; on 2026-12-18 two pushes whose every guard had passed were refused on the lease's own
read, four minutes before the bucket refilled.

* WHICH: a push that gave no result (exit 75) and names the limit; a push that failed (any other exit) and whose every
  failure line is the limit's, git's closing line, or the head of a "could not read GitHub" message. A guard, a test, a
  conflict or another owner's lease names itself on a line of its own, and such a push is refused at once.
* WHEN: the latest refill the output names (``gh_backoff.py``'s clock time, the quota floor's "in N s"), else that of a
  bucket ``gh api rate_limit`` reads at zero, else :data:`NO_REFILL_SECONDS` from now. That endpoint is believed only
  about an empty bucket: under a secondary limit it shows room. When it gives no answer, the reason says so.
* HOW LONG: :data:`WALL_SECONDS` from the first refused try; then the request fails, naming the limit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from zoneinfo import ZoneInfo

#: GitHub's own words, lowercased, and the two refusals of the ``gh`` wrapper's quota floor.
MARKERS: Final = ("api rate limit already exceeded", "api rate limit exceeded", "primary rate limit exhausted",
                  "secondary rate limit", "http 429", "hstack/gh: quota floor - ", "hstack/gh: quota unknown - ")
#: A line that holds one of these says a push failed.
FAILURE_MARKERS: Final = ("REFUSED", "FAILED", "BLOCKED", "NOT PUSHED", "error:", "rejected", " FAIL ")
#: Lines that name no cause of their own: git's last words, and the messages that quote the ``gh`` answer as the cause.
TRAILERS: Final = (
    "error: failed to push some refs",
    "hstack/pr-writer-lease: BLOCKED - could not verify whether branch",
    "hstack/pre-push: BLOCKED - could not list open PRs for branch",
    "hstack/pre-push: BLOCKED - could not classify PR #",
)
_CLOCK: Final = re.compile(r"bucket resets (\d{2}):(\d{2}):(\d{2}) (Paris|UTC)")
_IN_SECONDS: Final = re.compile(r"hstack/gh: QUOTA (?:FLOOR|UNKNOWN) - .*?\(in (\d+) s\)")
_ZONES: Final = {"Paris": "Europe/Paris", "UTC": "UTC"}
#: Clock difference between GitHub and this host, and the bucket's own refill.
SLACK_SECONDS: Final = 30
NO_REFILL_SECONDS: Final = 300
#: GitHub's buckets refill within the hour: a later time is a misread.
MAX_WAIT_SECONDS: Final = 3700
WALL_SECONDS: Final = 3 * 3600


@dataclass(frozen=True)
class Limit:
    """The line that named the limit, and when it ends (None: no line said)."""

    line: str
    ends: datetime | None = None


def _says_limit(line: str) -> bool:
    lowered = line.lower()
    return any(marker in lowered for marker in MARKERS)


def _other_failure(line: str) -> bool:
    return any(mark in line for mark in FAILURE_MARKERS) and not _says_limit(line) and not line.startswith(TRAILERS)


def _at_clock(match: re.Match[str], now: datetime) -> datetime:
    """The instant nearest ``now`` at that time of day: tomorrow's just before midnight, yesterday's just after."""
    here = now.astimezone(ZoneInfo(_ZONES[match[4]]))
    at = here.replace(hour=int(match[1]), minute=int(match[2]), second=int(match[3]), microsecond=0)
    if at < here - timedelta(hours=12):
        at += timedelta(days=1)
    elif at > here + timedelta(hours=12):
        at -= timedelta(days=1)
    return at.astimezone(UTC)


def named(text: str, now: datetime) -> Limit | None:
    """The limit ``text`` names, whatever else it says; None when it names none."""
    limited = [line.strip() for line in text.splitlines() if _says_limit(line)]
    if not limited:
        return None
    ends = [_at_clock(match, now) for match in _CLOCK.finditer(text)]
    ends += [now + timedelta(seconds=int(match[1])) for match in _IN_SECONDS.finditer(text)]
    return Limit(limited[-1][:200], max(ends, default=None))


def only(text: str, now: datetime) -> Limit | None:
    """The limit when ``text`` names it and no other failure, else None."""
    if any(_other_failure(line.strip()) for line in text.splitlines()):
        return None
    return named(text, now)


def empty_bucket_refill(answer: str) -> datetime | None:
    """When the empty buckets of a ``gh api rate_limit`` answer refill (the later one); None when none is empty.
    Anything but such an answer is a ValueError."""
    try:
        buckets = [json.loads(answer)["resources"][name] for name in ("core", "graphql")]
        refills = [int(bucket["reset"]) for bucket in buckets if int(bucket["remaining"]) <= 0]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"no count of the calls left in {answer.strip()[:200]!r}") from exc
    return datetime.fromtimestamp(max(refills), tz=UTC) if refills else None


def due(limit: Limit, now: datetime) -> datetime:
    if limit.ends is None:
        return now + timedelta(seconds=NO_REFILL_SECONDS)
    at = limit.ends + timedelta(seconds=SLACK_SECONDS)
    return min(max(at, now), now + timedelta(seconds=MAX_WAIT_SECONDS))
