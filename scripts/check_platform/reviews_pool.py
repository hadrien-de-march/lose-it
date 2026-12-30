"""What the shared pool's other repositories prove for this one: which reviewer rungs answered
(``review_healthy_rungs``), and how long a review waited today at the machines they share (``review_wait_p90``).

One login per reviewer engine serves every repository of the pool, so a rung another repository's review proved is
proved here too. A quiet repository rarely needs its second rung, because the first one answers; its board then read
one rung and warned of a single point of failure that did not exist (TravelVibeManager, 23 December 2026: codex alone
answered there, while grok answered in FriendsVibeManager that morning).

It makes no GitHub call. Every board of a host keeps its repository's reviews in one shared store
(``gh_immutable_cache``, the ``reviews`` folder), and this reads what the others kept, newest first, until enough
rungs are found. A kept verdict counts only when:

* its repository is hstack's own or one hstack lists (``check_platform.consumers``), read at ``origin/main`` of the
  trusted hstack source the ``consumers`` section uses: a host can also hold repositories outside the pool;
* it is fresh, names its rung, and was published inside the window;
* its ENGINE has not answered already: two models of one engine share one login, so they fail together.

It proves the rung, not that this repository's own cascade lists it (AGENT_REVIEW_REVIEWERS).

The day's waits (:func:`day`) come from the same store, limited to the repositories whose reviews run on the shared
machines, which hstack's board lists (``check_platform.pool_app_coverage.members``): a repository with review
machines of its own says nothing about them, and is told nothing by them. A PR that was updated after its merge is
kept once per update, so each verdict counts once.
Guard tests: tests/test_check_platform/test_check_platform_reviews_pool.py
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from check_platform.consumer_census import read_blobs, trusted_hstack
from check_platform.context import Context, parse_instant
from check_platform.gh_immutable_cache import ImmutableCacheError, shared
from check_platform.reviews_listing import WINDOW_DAYS
from check_platform.reviews_read import FAMILY, UNNAMED, Review, kept_reviews, repo_of
from check_platform.rows import MeasureError

#: hstack's own rendered configs: its repository, and the repositories its board lists.
EVIDENCE_JSON = "scripts/deploy_evidence_config.json"
BOARD_JSON = "scripts/check_platform/config.json"


@dataclass(frozen=True)
class Answer:
    """A rung another repository of the pool proved: that repository, and when the verdict was published."""

    rung: str
    repo: str
    at: str


@dataclass(frozen=True)
class Day:
    """The waits, in seconds, of the last 24 h at the shared review machines, in the pool's OTHER repositories."""

    waits: tuple[float, ...] = ()
    repos: int = 0  #: how many repositories they come from
    unread: str = ""  #: why they could not be read; the row says so and grades this repository's own window


@dataclass(frozen=True)
class Pool:
    answers: tuple[Answer, ...] = ()
    unread: str = ""  #: why the pool could not be read; the row says so and grades what this repository proves
    day: Day = Day()


def _engine(rung: str) -> str:
    return rung.partition(":")[0]


def engine_count(rungs: Iterable[str]) -> int:
    """How many logins ``rungs`` prove: two models of one engine are one."""
    return len({_engine(rung) for rung in rungs})


def _hstack_board(ctx: Context) -> tuple[str, dict[str, object], str]:
    """hstack's repository, its board's settings, and where they were read: ``origin/main`` of the trusted source."""
    source = trusted_hstack(ctx.home, ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours).source
    texts = read_blobs(source, [EVIDENCE_JSON, BOARD_JSON])
    where = f"read the pool's repositories in {source.root} at {source.sha[:12]}"
    try:
        board = json.loads(texts[BOARD_JSON])
        if not isinstance(board, dict):
            raise TypeError(f"{BOARD_JSON} is {type(board).__name__}, not a mapping")
        return str(json.loads(texts[EVIDENCE_JSON])["repo"]), board, where
    except (KeyError, TypeError, ValueError) as exc:
        raise _unusable(where, exc) from exc


def _unusable(where: str, exc: Exception) -> MeasureError:
    return MeasureError(where, f"{EVIDENCE_JSON} or {BOARD_JSON} is unusable: {type(exc).__name__}: {exc}")


def members(ctx: Context) -> frozenset[str]:
    """hstack's repository and every repository its board lists, in lower case."""
    hstack, board, where = _hstack_board(ctx)
    try:
        listed = board["consumers"]
        if not isinstance(listed, list):
            raise TypeError("consumers is no list")
        return frozenset({hstack.lower(), *(str(entry["repo"]).lower() for entry in listed)})
    except (KeyError, TypeError) as exc:
        raise _unusable(where, exc) from exc


def machine_members(ctx: Context) -> frozenset[str]:
    """The repositories whose reviews run on the shared machines, in lower case."""
    _hstack, board, where = _hstack_board(ctx)
    try:
        coverage = board["pool_app_coverage"]
        listed = coverage.get("members") if isinstance(coverage, dict) else None
        if not isinstance(listed, list):
            raise TypeError("pool_app_coverage.members is no list")
        return frozenset(str(repo).lower() for repo in listed)
    except (KeyError, TypeError) as exc:
        raise _unusable(where, exc) from exc


def _elsewhere(pool: frozenset[str], since: datetime) -> Iterator[tuple[str, Review]]:
    """The fresh verdicts the repositories of ``pool`` kept on this host, published at or after ``since``."""
    for key, text in shared(FAMILY).written_since(since.timestamp()):
        repo = repo_of(key)
        if repo is None or repo.lower() not in pool:
            continue
        for review in kept_reviews(key, text):
            if review.fresh and review.at and parse_instant(review.at) >= since:
                yield repo, review


def answered(ctx: Context, known: Iterable[str], wanted: int) -> Pool:
    """Up to ``wanted`` rungs of engines not among ``known``; reads nothing when none is wanted."""
    if wanted <= 0:
        return Pool()
    engines, found = {_engine(rung) for rung in known}, []
    try:
        others = members(ctx) - {ctx.repo.lower()}
        for repo, review in _elsewhere(others, ctx.now - timedelta(days=WINDOW_DAYS)):
            if review.rung == UNNAMED or _engine(review.rung) in engines:
                continue
            engines.add(_engine(review.rung))
            found.append(Answer(review.rung, repo, review.at))
            if len(found) == wanted:
                break
    except (MeasureError, ImmutableCacheError, OSError) as exc:
        return Pool(tuple(found), f"{type(exc).__name__}: {exc}")
    return Pool(tuple(found))


def day(ctx: Context) -> Day:
    """The other repositories' measured waits of the last 24 h, a verdict of exactly 24 h ago left out as
    ``reviews_wait.own`` leaves it out; empty for a repository that does not use the shared machines."""
    me, since = ctx.repo.lower(), ctx.now - timedelta(hours=24)
    waits: dict[tuple[str, int, str, str], float] = {}
    try:
        pool = machine_members(ctx)
        if me not in pool:
            return Day()
        for repo, review in _elsewhere(pool - {me}, since):
            if review.wait_seconds is not None and parse_instant(review.at) > since:
                waits[repo.lower(), review.pr, review.head, review.at] = review.wait_seconds
    except (MeasureError, ImmutableCacheError, OSError) as exc:
        return Day(unread=f"{type(exc).__name__}: {exc}")
    return Day(tuple(waits.values()), len({repo for repo, *_rest in waits}))
