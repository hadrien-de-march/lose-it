"""A rate-limited deploy-evidence read waits for the limit, bounded by the shared deadline.

GitHub answers a spent bucket with HTTP 429, or with a 403 whose body says "rate limit"
and whose headers say when it clears: ``Retry-After`` seconds (the secondary limit) or
``X-RateLimit-Remaining: 0`` plus ``X-RateLimit-Reset`` (an epoch; the primary limit). A
403 that is NOT a rate limit means "this token cannot read this repository": permanent,
never waited on. The ordinary 2 s / 5 s / 15 s retry pauses of a transient read never
outlast either limit, so a limited read used to spend all of them and end UNKNOWN.

The host's ``gh`` wrapper refuses a read too, before it is sent, once the shared bucket is under the caller's class
floor (exit 75, hstack#3982), and says when the bucket refills: :func:`floor_wait` reads that figure, so such a read
waits inside the same bounds. A refill further away ends the check UNKNOWN; :func:`asked_again` then waits for it
outside the check's own budget, as long as its caller allows, and asks the whole proof again.

:func:`plan_wait` decides how long to wait, or refuses LOUDLY (never a silent shorter
wait that is limited again): a wait longer than ``rate_limit_max_wait_seconds``, or one
that would outlive what is left of the shared deadline, raises
:class:`RateLimitRefused` naming the wait, the source of the figure and the bound.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deploy_evidence_deadline import remaining  # noqa: E402
from deploy_evidence_etag import Response  # noqa: E402

#: Most waits one read makes on a rate limit; the next limited answer raises.
RATE_LIMIT_ATTEMPTS = 2
#: The wait per attempt when the answer states no time (GitHub's guidance without ``Retry-After`` is a minute).
FALLBACK_STEP_SECONDS = 20.0
#: The shortest wait: a stated ``Retry-After: 0`` still has to let the limit tick over.
MIN_WAIT_SECONDS = 1.0
#: The refusal of the ``gh`` wrapper's quota floor (``gh_quota_argv.refusal``): the refill's clock time, the seconds
#: left until it, and whether a minute is enough (its readings were out of date on arrival).
_FLOOR = re.compile(r"hstack/gh: QUOTA FLOOR - .*? The bucket resets at (\S+ \S+) \(in (\d+) s\)\. "
                    r"Retry (in a minute|after the reset)")
#: Added to the wait for a refill: the bucket is full again only once its clock second has passed on GitHub's side.
FLOOR_MARGIN_SECONDS = 5.0
#: The parts of a check's record, each with the verdict that says it could not be read.
_UNREAD = (("quality", "UNREADABLE"), ("shards", "UNKNOWN"), ("by_hand", "UNKNOWN"))


class Limit(NamedTuple):
    """The limit one read met: the wait it states and where that figure came from, and the words that name it."""

    seconds: float
    source: str
    what: str = "rate limited"
    code: str = ""
    who: str = "GitHub"
    said: str = ""


class RateLimitRefused(RuntimeError):
    """The limit cannot be waited out inside the bounds; whoever asked must treat the read as UNKNOWN."""


def is_rate_limited(response: Response) -> bool:
    """A 429, or a 403 carrying a rate-limit header AND saying "rate limit" in its body.

    Both halves are required for a 403: a header name colliding by coincidence on a real
    credential failure must not turn a permanent refusal into a wait.
    """

    if response.status == 429:
        return True
    if response.status != 403:
        return False
    marked = response.headers.get("x-ratelimit-remaining") == "0" or "retry-after" in response.headers
    return marked and "rate limit" in response.body.lower()


def stated_wait(response: Response, now: float) -> tuple[float, str] | None:
    """``(seconds, where the figure came from)`` when the answer states one, else ``None``."""

    retry_after = response.headers.get("retry-after", "").strip()
    if retry_after.isdigit():
        return float(retry_after), f"Retry-After {retry_after}s"
    reset = response.headers.get("x-ratelimit-reset", "").strip()
    if reset.isdigit() and response.headers.get("x-ratelimit-remaining") == "0":
        until = max(float(reset) - now, 0.0)
        return until, f"X-RateLimit-Reset in {until:.0f}s"
    return None


def floor_wait(text: str) -> tuple[float, str] | None:
    """The longest ``(seconds, where the figure came from)`` the floor refusals in ``text`` state, or ``None``."""

    waits = [(60.0, "this host's quota floor, whose reading was out of date") if soon == "in a minute"
             else (float(left) + FLOOR_MARGIN_SECONDS, f"this host's quota floor, bucket refills at {clock}")
             for clock, left, soon in _FLOOR.findall(text)]
    return max(waits, default=None)


def refill_wait(record: Path) -> tuple[float, str] | None:
    """The longest wait stated by the parts ``record`` could not read; ``None`` when one of them has another cause.

    A refill cures the refused reads only. Beside an unreadable waiver window, or in a check that outran its budget,
    the proof would be UNKNOWN again after the wait. Each part counts by its own message, the window by its reason.
    """

    parts = json.loads(record.read_text(encoding="utf-8"))
    causes = [str(parts[part]["message"]) for part, unread in _UNREAD if parts[part]["verdict"] == unread]
    if parts["window"]["unreadable"]:
        causes.append(str(parts["window"]["reason"]))
    waits = [wait for wait in map(floor_wait, causes) if wait is not None]
    return max(waits, default=None) if len(waits) == len(causes) and "deadline" not in parts else None


def limit_of(response: Response, attempt: int, now: Callable[[], float] = time.time) -> Limit:
    """The limit GitHub answered with before retry ``attempt`` (1-based); a step per attempt when it states no time."""

    stated = stated_wait(response, now())
    seconds, source = stated if stated is not None else (
        FALLBACK_STEP_SECONDS * attempt, f"no Retry-After or reset header, {FALLBACK_STEP_SECONDS:g}s x attempt")
    return Limit(seconds, source, code=f"HTTP {response.status}")


def met_limit(response: Response | None, stderr: str, attempt: int,
              now: Callable[[], float] = time.time) -> Limit | None:
    """The limit this read met before retry ``attempt``: GitHub's own, else the host's quota floor, else ``None``."""

    if response is not None and is_rate_limited(response):
        return limit_of(response, attempt, now)
    stated = floor_wait(stderr)
    return None if stated is None else Limit(*stated, what="refused", code="exit 75",
                                             who="this host", said=f"; {stderr.strip()}")


def plan_wait(limit: Limit, attempt: int, *, max_wait: float) -> tuple[float, str]:
    """``(seconds to wait, how that was decided)`` before retry ``attempt`` (1-based), or raise.

    Raises :class:`RateLimitRefused` for the attempt past :data:`RATE_LIMIT_ATTEMPTS`, for a
    wait above ``max_wait``, and for one that is not strictly inside the shared deadline.
    """

    if attempt > RATE_LIMIT_ATTEMPTS:
        raise RateLimitRefused(f"still rate limited after {RATE_LIMIT_ATTEMPTS} waits")
    seconds, source = max(limit.seconds, MIN_WAIT_SECONDS), limit.source
    if seconds > max_wait:
        raise RateLimitRefused(f"{limit.who} asks for {seconds:.0f}s ({source}), above rate_limit_max_wait_seconds="
                               f"{max_wait:g}s; not waiting")
    left = remaining()
    if left is not None and seconds >= left:
        raise RateLimitRefused(f"{limit.who} asks for {seconds:.0f}s ({source}) but only {left:.0f}s of the shared "
                               "deadline remain; not waiting past it")
    return seconds, source


def asked_again(check: Callable[[], tuple[str, Path]], limit: float,
                sleep: Callable[[float], None] = time.sleep) -> tuple[str, Path]:
    """``check()``'s verdict and record, asked again after each refill while the quota floor alone leaves it UNKNOWN.

    The waits add up to ``limit`` seconds at most. They stand outside the check's budget: each check is a new one,
    with a record of its own. The refill is always said, so a caller that does not wait knows when to ask again.
    """

    waited = 0.0
    while True:
        verdict, path = check()
        stated = refill_wait(path) if verdict == "UNKNOWN" else None
        if stated is None:
            return verdict, path
        seconds, source = stated
        go = waited + seconds <= limit
        print(f"deploy-evidence-gate: a read was refused by {source}; "
              + (f"asking again in {seconds:.0f}s" if go else f"ask again in {seconds:.0f}s, or let the gate wait for "
                 f"it: --wait-for-quota {waited + seconds:.0f} (now {limit:g})"), file=sys.stderr, flush=True)
        if not go:
            return verdict, path
        sleep(seconds)
        waited += seconds
