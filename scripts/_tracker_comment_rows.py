"""A deferral tracker's comment rows over REST, behind the shared ETag cache (hstack#6943).

BEFORE: ``deferral_tracker_listing.theme_state`` read every OPEN theme tracker's comments with
``gh issue view <n> --json comments``, one GraphQL query per tracker on every duplicate check and every pickup. On
2026-12-21 the repository held 133 open theme trackers (about 100 of them new that day, split from 4 over-cap ones),
so one check cost about 135 queries that no cache could answer, and ``check_deferral_duplicate.py`` became the
account's top GraphQL caller (801 calls in one hour, 14:00-15:00 Paris, by the local gh call ledger).

NOW the comments come from ``repos/<repo>/issues/<n>/comments`` through :mod:`_gh_rest_etag_cache`: every page
carries ``If-None-Match`` with the ETag of the body cached last time, an UNCHANGED tracker answers ``304 Not
Modified`` (no quota; the gh call ledger records the 304 as free, hstack#6796) and a CHANGED one answers 200 and is
read whole. The cache never serves a body without asking GitHub (it has no poll floor), so a section posted a moment
ago is never hidden by a cached copy: the duplicate check reads the same tracker state the GraphQL read gave. Rows
are translated to the ``gh issue view --json comments`` shape by ``_own_pr_review_state_rest.comment_row`` (a bot's
``[bot]`` login suffix dropped as GraphQL drops it), so the section, seal and writer checks downstream are unchanged.

Transport: ``$HSTACK_TRACKER_COMMENTS_TRANSPORT`` is ``rest`` (the default) or ``graphql`` (the legacy read; a kill
switch, and the transport of a test whose ``gh`` stub models only ``gh issue view``). REST refused by GitHub's rate
limit fails CLOSED (the GraphQL read is the same account's quota); REST unavailable for any other reason is named on
stderr and the legacy read answers instead.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _gh_rest_etag_cache as rest_cache
from _deferral_theme_sections import ThemeSectionError
from _own_pr_review_state_rest import comment_row
from gh_quota_deferral import SpentBucketError

#: ``rest`` (the default) or ``graphql``: which transport :func:`comment_rows` reads first.
TRANSPORT_ENV = "HSTACK_TRACKER_COMMENTS_TRANSPORT"
TRANSPORTS = ("rest", "graphql")

#: The ``gh`` runner of the REST reads; tests replace it here.
run_rest: rest_cache.Runner = rest_cache.run_gh

#: Trackers one listing reads at once over REST. Measured on hstack 2026-12-21 (133 open theme trackers): one at a
#: time took 193 s (each ``gh api`` run spends about 1.5 s starting up and passing the quota floor) against 101 s for
#: the GraphQL reads it replaces. Eight at a time stays far below GitHub's concurrent-request ceiling (100), and the
#: reads are GETs, mostly free 304s. The legacy GraphQL transport keeps reading one at a time, as before.
READ_WORKERS = 8


def transport() -> str:
    """``$HSTACK_TRACKER_COMMENTS_TRANSPORT``, ``rest`` when unset; any other value refuses, naming it."""
    chosen = os.environ.get(TRANSPORT_ENV) or "rest"
    if chosen not in TRANSPORTS:
        raise ThemeSectionError(f"{TRANSPORT_ENV}={chosen!r} is neither 'rest' nor 'graphql'")
    return chosen


def read_workers() -> int:
    """How many trackers a listing reads at once: :data:`READ_WORKERS` over REST, 1 over the legacy transport."""
    return 1 if transport() == "graphql" else READ_WORKERS


def rest_comment_rows(repo: str, number: int) -> list[Mapping[str, object]]:
    """Every comment of ``repo#number`` over conditional REST, in the ``gh issue view --json comments`` shape."""
    rows = rest_cache.get_all(f"repos/{repo}/issues/{number}/comments", run=run_rest)
    if not all(isinstance(row, dict) for row in rows):
        raise rest_cache.RestUnavailable(f"repos/{repo}/issues/{number}/comments: a row is not a JSON object")
    return [comment_row(row) for row in rows if isinstance(row, dict)]


def comment_rows(
    repo: str, number: int, legacy: Callable[[], list[Mapping[str, object]]]
) -> list[Mapping[str, object]]:
    """``repo#number``'s comment rows: REST first, else (named on stderr) *legacy*, the ``gh issue view`` read."""
    if transport() == "graphql":
        return legacy()
    try:
        return rest_comment_rows(repo, number)
    except rest_cache.RestRateLimited as exc:
        raise ThemeSectionError(f"the REST read of {repo}#{number}'s comments was refused by GitHub's rate limit "
                                f"({exc}); not falling back to GraphQL, the same account's quota"
                                ) from SpentBucketError(str(exc))
    except rest_cache.RestUnavailable as exc:
        print(f"deferral tracker reader: REST read of {repo}#{number}'s comments unavailable ({exc}); reading them "
              "over GraphQL instead", file=sys.stderr)
        return legacy()
