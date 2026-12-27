"""Which reviewer rungs answered elsewhere in the shared pool, for the ``review_healthy_rungs`` row.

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
Guard tests: tests/test_check_platform/test_check_platform_reviews_pool.py
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import timedelta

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
class Pool:
    answers: tuple[Answer, ...] = ()
    unread: str = ""  #: why the pool could not be read; the row says so and grades what this repository proves


def _engine(rung: str) -> str:
    return rung.partition(":")[0]


def engine_count(rungs: Iterable[str]) -> int:
    """How many logins ``rungs`` prove: two models of one engine are one."""
    return len({_engine(rung) for rung in rungs})


def members(ctx: Context) -> frozenset[str]:
    """hstack's repository and every repository its board lists, at ``origin/main`` of the trusted source."""
    source = trusted_hstack(ctx.home, ctx.now.timestamp(), ctx.board.trusted_source_max_age_hours).source
    texts = read_blobs(source, [EVIDENCE_JSON, BOARD_JSON])
    where = f"read the pool's repositories in {source.root} at {source.sha[:12]}"
    try:
        listed = json.loads(texts[BOARD_JSON])["consumers"]
        return frozenset({str(json.loads(texts[EVIDENCE_JSON])["repo"]), *(str(entry["repo"]) for entry in listed)})
    except (KeyError, TypeError, ValueError) as exc:
        raise MeasureError(where, f"{EVIDENCE_JSON} or {BOARD_JSON} is unusable: {type(exc).__name__}: {exc}") from exc


def _elsewhere(ctx: Context) -> Iterator[tuple[str, Review]]:
    """The fresh, named verdicts other pool repositories kept on this host, published inside the window."""
    since, pool = ctx.now - timedelta(days=WINDOW_DAYS), members(ctx) - {ctx.repo}
    for key, text in shared(FAMILY).written_since(since.timestamp()):
        repo = repo_of(key)
        if repo is None or repo not in pool:
            continue
        for review in kept_reviews(key, text):
            if review.fresh and review.rung != UNNAMED and review.at and parse_instant(review.at) >= since:
                yield repo, review


def answered(ctx: Context, known: Iterable[str], wanted: int) -> Pool:
    """Up to ``wanted`` rungs of engines not among ``known``; reads nothing when none is wanted."""
    if wanted <= 0:
        return Pool()
    engines, found = {_engine(rung) for rung in known}, []
    try:
        for repo, review in _elsewhere(ctx):
            if _engine(review.rung) in engines:
                continue
            engines.add(_engine(review.rung))
            found.append(Answer(review.rung, repo, review.at))
            if len(found) == wanted:
                break
    except (MeasureError, ImmutableCacheError, OSError) as exc:
        return Pool(tuple(found), f"{type(exc).__name__}: {exc}")
    return Pool(tuple(found))
