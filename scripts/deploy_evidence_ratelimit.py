"""A rate-limited deploy-evidence read waits for the limit, bounded by the shared deadline.

GitHub answers a spent bucket with HTTP 429, or with a 403 whose body says "rate limit"
and whose headers say when it clears: ``Retry-After`` seconds (the secondary limit) or
``X-RateLimit-Remaining: 0`` plus ``X-RateLimit-Reset`` (an epoch; the primary limit). A
403 that is NOT a rate limit means "this token cannot read this repository": permanent,
never waited on. The ordinary 2 s / 5 s / 15 s retry pauses of a transient read never
outlast either limit, so a limited read used to spend all of them and end UNKNOWN.

:func:`plan_wait` decides how long to wait, or refuses LOUDLY (never a silent shorter
wait that is limited again): a wait longer than ``rate_limit_max_wait_seconds``, or one
that would outlive what is left of the shared deadline, raises
:class:`RateLimitRefused` naming the wait, the source of the figure and the bound.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from deploy_evidence_deadline import remaining
from deploy_evidence_etag import Response

#: Most waits one read makes on a rate limit; the next limited answer raises.
RATE_LIMIT_ATTEMPTS = 2
#: The wait per attempt when the answer states no time (GitHub's guidance without ``Retry-After`` is a minute).
FALLBACK_STEP_SECONDS = 20.0
#: The shortest wait: a stated ``Retry-After: 0`` still has to let the limit tick over.
MIN_WAIT_SECONDS = 1.0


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


def plan_wait(
    response: Response, attempt: int, *, max_wait: float, now: Callable[[], float] = time.time
) -> tuple[float, str]:
    """``(seconds to wait, how that was decided)`` before retry ``attempt`` (1-based), or raise.

    Raises :class:`RateLimitRefused` for the attempt past :data:`RATE_LIMIT_ATTEMPTS`, for a
    wait above ``max_wait``, and for one that is not strictly inside the shared deadline.
    """

    if attempt > RATE_LIMIT_ATTEMPTS:
        raise RateLimitRefused(f"still rate limited after {RATE_LIMIT_ATTEMPTS} waits")
    stated = stated_wait(response, now())
    seconds, source = stated if stated is not None else (
        FALLBACK_STEP_SECONDS * attempt, f"no Retry-After or reset header, {FALLBACK_STEP_SECONDS:g}s x attempt")
    seconds = max(seconds, MIN_WAIT_SECONDS)
    if seconds > max_wait:
        raise RateLimitRefused(f"GitHub asks for {seconds:.0f}s ({source}), above rate_limit_max_wait_seconds="
                               f"{max_wait:g}s; not waiting")
    left = remaining()
    if left is not None and seconds >= left:
        raise RateLimitRefused(f"GitHub asks for {seconds:.0f}s ({source}) but only {left:.0f}s of the shared "
                               "deadline remain; not waiting past it")
    return seconds, source
