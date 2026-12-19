#!/usr/bin/env python3
"""Comment-body half of ``find_existing_ruling.py``'s GitHub search.

Split out of ``ruling_search_github.py`` by RESPONSIBILITY so no module of the
tool reaches the 400-line file cap: the search module decides WHICH threads
match; this one reads those threads' comment BODIES and dates each ruling by its
own comment. ``ruling_search_github.py`` re-imports every name here.

**A comment-scope hit carries the COMMENT, not the thread.** The search API
answers with thread METADATA only, so a ruling living in a comment would be
reported with the thread's ``updatedAt`` — a wrong date, worse than a missing
one, because the reader's question is whether an existing ruling supersedes
theirs. The fetch is BOUNDED (:data:`GH_COMMENT_THREAD_CAP` threads x
:data:`GH_COMMENTS_PER_THREAD` comments), the bound is printed with the result,
and a thread whose comments could not be read is named under FAILED.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ruling_search_core import (  # noqa: E402 — sys.path bootstrap must precede the import
    Hit,
    RulingSearchError,
    SearchReport,
    _run,
    scan_text,
)
from ruling_search_gh_payload import _gh_rows, _iso_date  # noqa: E402 — same bootstrap

# How many DISTINCT comment-scope threads have their comment bodies fetched.
# Each is one more `gh` round trip against the same rate limit the searches
# share, so it is bounded — and, like every other bound here, REPORTED with the
# result rather than silently applied. Threads are taken in the order GitHub's
# relevance ranking returned them.
GH_COMMENT_THREAD_CAP = 10

# Comments read per thread, in ONE page — no ``--paginate``. A thread holding
# more than this is reported as PARTIALLY read; it is never silently truncated.
GH_COMMENTS_PER_THREAD = 100


def _comments_command(repo: str, number: int) -> list[str]:
    """One page of a thread's top-level comments.

    The ``issues`` endpoint is deliberate and is NOT a bug on a pull request: a
    PR's top-level comments ARE issue comments, so one uniform call covers both
    kinds — which matters because the motivating #8652 ruling lives in a PR
    comment.
    """
    return [
        "gh",
        "api",
        f"repos/{repo}/issues/{number}/comments?per_page={GH_COMMENTS_PER_THREAD}",
    ]


def _comment_hits(row: dict[str, object], terms: list[str], symbol: str | None,
                  context: str) -> list[tuple[str, Hit]]:
    """Every ruling marker in ONE comment body, dated by that comment, with its identity.

    Each hit is paired with ``<comment url>:<marker line>``, the marker's
    identity. The reported ``location`` is the comment URL alone (the link a
    reader follows), which every marker in the comment shares — and two
    adjacent markers can share a context window too — so neither can key a
    dedupe without collapsing distinct rulings.

    A row missing its body or its URL raises rather than being dropped: a
    comment this run could not read is not a comment with no ruling in it.
    """
    body = row.get("body")
    url = row.get("html_url")
    if not isinstance(body, str) or not isinstance(url, str) or not url.strip():
        raise RulingSearchError(
            f"`gh api` returned a comment with no usable body/html_url for {context}: "
            f"{row!r} — a comment that cannot be read is never read as 'no ruling'"
        )
    created = _iso_date(row.get("created_at"))
    return [
        (hit.location, replace(hit, location=url.strip(), date=created))
        for hit in scan_text("github", url.strip(), body, terms, symbol, False)
    ]


def _thread_comment_hits(repo: str, number: int, terms: list[str], symbol: str | None,
                         cwd: Path) -> tuple[list[tuple[str, Hit]], int]:
    """The (identity, hit) pairs in one thread's comments, and how many comments were read."""
    context = f"repo={repo!r} thread=#{number}"
    raw = _run(_comments_command(repo, number), cwd)
    rows = _gh_rows(raw, context, what="gh api issues/comments")
    hits: list[tuple[str, Hit]] = []
    for row in rows:
        hits.extend(_comment_hits(row, terms, symbol, context))
    return hits, len(rows)


def harvest_comment_rulings(repo: str, threads: list[int], terms: list[str],
                            symbol: str | None, cwd: Path, report: SearchReport,
                            seen: set[str]) -> int:
    """Add a comment-dated hit for every ruling marker in the matched threads.

    Returns how many threads were actually read. A thread whose comments could
    not be fetched is recorded in ``report.failures`` — so the run exits
    non-zero and NAMES it — and the sweep continues, keeping every hit already
    harvested. One rate-limited thread must not turn the whole search into a
    quiet, smaller result set.
    """
    read = 0
    for number in threads[:GH_COMMENT_THREAD_CAP]:
        try:
            hits, count = _thread_comment_hits(repo, number, terms, symbol, cwd)
        except RulingSearchError as exc:
            report.failures.append(
                f"github: comment bodies of #{number} in {repo} could NOT be read: {exc}. "
                "This run makes NO claim about the rulings in that thread."
            )
            continue
        read += 1
        if count >= GH_COMMENTS_PER_THREAD:
            report.not_searched.append(
                f"github: thread #{number} has at least {count} comments and only the "
                f"first {GH_COMMENTS_PER_THREAD} were read — later ones were NOT searched"
            )
        for key, hit in hits:
            # Keyed on the MARKER's identity (comment URL + line), never the
            # URL alone or the context window: every hit in one comment carries
            # that comment's URL, and adjacent markers share a window, so either
            # key kept one ruling and silently hid another. A re-read of the
            # same marker still collapses to one row.
            if key in seen:
                continue
            seen.add(key)
            report.hits.append(hit)
    return read
