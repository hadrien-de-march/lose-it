#!/usr/bin/env python3
"""A spent GitHub bucket is a deferral, not a failure: the one reading the merge janitor's steps share.

Ported from the reference consumer (qtp-reference-2026-12/retire-janitor-tick). A step whose only trouble is a spent
bucket exits :data:`SPENT_EXIT`, and ``merge-janitor-tick.sh`` ends the tick "OK (deferred: quota floor)"; its next run
retries. Any other error, alone or beside a spent bucket, is a failure, the wrapper's ``QUOTA UNKNOWN`` included.
The code that made the call decides, from its exit status and its whole stderr, never from a shortened error text.

GraphQL has a bucket of its own, which the REST endpoint ``rate_limit`` under-reports: on 2026-12-15 it read about 4,400
calls left while ``rateLimit { remaining }`` read 0, and pushes and merges were refused. A probe GitHub never answered
is no spent bucket: the pass runs, and the log says the bucket is unread. One GitHub refused for another reason, or
whose answer makes no sense, is a failure.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh_backoff import AMBIGUOUS_MARKERS, PRIMARY_MARKERS, SECONDARY_MARKERS, transient_cause

#: A step's exit when only a spent bucket stopped it; the gh wrapper's own refusal exits with it too.
SPENT_EXIT: Final = 75
#: How the gh wrapper words its refusal (``.safety-hooks/bin/gh_quota_argv.py``), also when a helper quotes it.
FLOOR_REFUSAL: Final = "hstack/gh: QUOTA FLOOR - "
#: GitHub's words for a spent bucket, lowercased; a GraphQL answer names the type ``RATE_LIMITED``.
GITHUB_SPENT: Final = (*SECONDARY_MARKERS, *AMBIGUOUS_MARKERS, *PRIMARY_MARKERS, "rate_limited")
#: It reads only the bucket, so it costs at most 1 point.
PROBE_QUERY: Final = "query { rateLimit { remaining limit resetAt } }"
#: How often one pass asks the probe; the tries share the caller's bound.
PROBE_TRIES: Final = 2

Completed = subprocess.CompletedProcess[str]
#: ``(argv, timeout)`` -> the finished call; tests pass a fake.
Runner = Callable[[list[str], float], Completed]


def met_spent_bucket(done: Completed) -> bool:
    """Whether a FAILED call met a spent bucket: the floor's refusal, one a helper quotes, or GitHub's own answer."""
    if done.returncode == 0:
        return False
    said = done.stderr or ""
    return FLOOR_REFUSAL in said or any(marker in said.lower() for marker in GITHUB_SPENT)


class SpentBucketError(RuntimeError):
    """What a tool raises its own error ``from`` when the GitHub call that failed had met a spent bucket."""


def spent_cause(done: Completed) -> SpentBucketError | None:
    """The cause to raise ``from`` after the FAILED call *done*: the spent bucket, or None for any other failure."""
    return SpentBucketError(f"gh exited {done.returncode} on a spent GitHub bucket") if met_spent_bucket(done) else None


def is_spent(exc: BaseException | None) -> bool:
    """Whether *exc*, or an error it was raised ``from``, is a spent bucket."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:  # an error can be its own cause
        if isinstance(exc, SpentBucketError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__
    return False


class GraphqlDeferred(RuntimeError):
    """The GraphQL bucket is under the floor or spent: put the pass off, and say why."""


class GraphqlUnreadable(RuntimeError):
    """The probe failed, or answered nonsense, and nothing says that the bucket is spent: the pass fails."""


@dataclass(frozen=True)
class GraphqlReading:
    """One ``rateLimit`` answer."""

    remaining: int
    limit: int
    reset_at: datetime

    def describe(self, tz: str) -> str:
        return (f"GraphQL remaining={self.remaining}/{self.limit}; reset "
                f"{self.reset_at.astimezone(ZoneInfo(tz)):%Y-%m-%d %H:%M:%S} {tz}")


def parse_probe(stdout: str) -> GraphqlReading:
    """The reading in a ``rateLimit`` answer; any other answer raises, naming what is wrong with it."""
    try:
        payload = json.loads(stdout)
        if isinstance(payload, dict) and payload.get("errors"):
            said = json.dumps(payload["errors"])
            kind = GraphqlDeferred if any(marker in said.lower() for marker in GITHUB_SPENT) else GraphqlUnreadable
            raise kind(f"the GraphQL probe answered errors {said[:300]}")
        rate = payload["data"]["rateLimit"]
        remaining, limit = rate["remaining"], rate["limit"]
        reset_at = datetime.fromisoformat(rate["resetAt"])
    except (ValueError, KeyError, TypeError) as exc:
        raise GraphqlUnreadable(f"the GraphQL probe gave no reading ({type(exc).__name__}): {stdout[:200]!r}") from exc
    if type(remaining) is not int or type(limit) is not int or not 0 <= remaining <= limit or reset_at.tzinfo is None:
        raise GraphqlUnreadable(f"the GraphQL probe answered an invalid reading: {json.dumps(rate)[:200]}")
    return GraphqlReading(remaining, limit, reset_at)


def _call(argv: list[str], timeout: float) -> Completed:
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=timeout)


def _probe(gh_bin: str, max_seconds: float, run: Runner) -> Completed | str:
    """The probe's answer, or, when none came in :data:`PROBE_TRIES` tries, why the last one failed."""
    cause = ""
    for _attempt in range(PROBE_TRIES):
        try:
            done = run([gh_bin, "api", "graphql", "-f", f"query={PROBE_QUERY}"], max_seconds / PROBE_TRIES)
        except subprocess.TimeoutExpired as exc:
            cause = f"no answer in {exc.timeout:.0f} s"
            continue
        except OSError as exc:  # gh itself cannot start: there is no answer to wait for
            raise GraphqlUnreadable(f"the GraphQL probe could not run: {type(exc).__name__}: {exc}") from exc
        dropped = transient_cause(done)
        if dropped is None:
            return done
        cause = dropped
    return cause


def check_graphql(gh_bin: str, *, max_seconds: float, floor: int, tz: str = "UTC", run: Runner = _call) -> str:
    """The reading, in words, when the bucket holds ``floor`` points or more or cannot be reached; else raise."""
    done = _probe(gh_bin, max_seconds, run)
    if isinstance(done, str):
        return f"GraphQL bucket UNREAD ({done}): the pass runs"
    if done.returncode != 0:
        said = (done.stderr or done.stdout).strip()[:300]
        if met_spent_bucket(done):
            raise GraphqlDeferred(f"the GraphQL bucket is spent: {said}")
        raise GraphqlUnreadable(f"the GraphQL bucket could not be read (exit {done.returncode}): {said}")
    reading = parse_probe(done.stdout)
    if reading.remaining < floor:
        raise GraphqlDeferred(f"{reading.describe(tz)} is under the floor of {floor}")
    return f"{reading.describe(tz)}; floor {floor}"
