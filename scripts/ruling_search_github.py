#!/usr/bin/env python3
"""GitHub half of ``find_existing_ruling.py``: the bounded issue/PR search.

Two properties here are load-bearing and were both defects once.

**Pull requests are searched EXPLICITLY.** ``gh search issues`` EXCLUDES pull
requests unless ``--include-prs`` is passed. A ruling most often lives in a PR
COMMENT — the #8652 ruling that motivated this whole tool did — so an
issues-only query would have returned a confident zero for the exact case the
tool exists to catch (agent-review HIGH on PR #8698).

**Every ``gh`` response is SCHEMA-CHECKED, and a malformed one names the repo
and the query.** An exit-0 blank body, a ``[null]``, or a row with no identity
would otherwise pass through as a *successful empty search*, which is
indistinguishable from "no ruling exists" — the same failure class as the
missing PRs, not incidental polish. Anything unexpected raises loudly.

**A comment-scope hit carries the COMMENT, not the thread** (issue #8709). The
search API answers with thread METADATA only, so a ruling living in a comment
was reported with the thread's title and ``updatedAt`` — a 2026-09-01 ruling on
a thread last touched 2026-09-09 read as 2026-09-09. A wrong date is worse than
a missing one, because the reader's whole question is whether an existing ruling
supersedes theirs. So the matched threads' comment BODIES are fetched, scored
like any other context window, and reported at the comment's own ``created_at``
and URL. That fetch is BOUNDED (:data:`GH_COMMENT_THREAD_CAP` threads x
:data:`GH_COMMENTS_PER_THREAD` comments), the bound is printed with the result,
and a thread whose comments could not be read is named under FAILED — the run
exits non-zero rather than reporting a smaller, quieter result set.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ruling_search_comments import (  # noqa: E402 — same bootstrap
    GH_COMMENT_THREAD_CAP,
    GH_COMMENTS_PER_THREAD,
    _comment_hits,
    _comments_command,
    _thread_comment_hits,
    harvest_comment_rulings,
)
from ruling_search_core import (  # noqa: E402 — sys.path bootstrap must precede the import
    Hit,
    RulingSearchError,
    SearchReport,
    _run,
    score_window,
)
from ruling_search_gh_payload import (  # noqa: E402 — same bootstrap
    _gh_location,
    _gh_rows,
    _iso_date,
    _parse_json,
)

#: Names moved to ``ruling_search_comments`` / ``ruling_search_gh_payload`` by
#: the file-cap split are re-exported here, so callers that reach them through
#: this module keep working.
__all__ = [
    "GH_COMMENTS_PER_THREAD",
    "GH_COMMENT_THREAD_CAP",
    "GH_SEARCH_PHRASES",
    "GH_TERM_CAP",
    "_comment_hits",
    "_comments_command",
    "_gh_location",
    "_gh_rows",
    "_iso_date",
    "_parse_json",
    "_thread_comment_hits",
    "gh_terms",
    "harvest_comment_rulings",
    "resolve_repo",
    "search_github",
]

# The ``gh`` search phrases. Kept to the three dominant spellings plus the
# ``DECIDED`` settlement sentinel on purpose: each is one API round trip against
# a rate limit, and the long tail of hyphenated variants does not appear in
# prose written into an issue or a PR comment. The in-tree sweep is the
# exhaustive one. ``DECIDED`` is here because an interactively answered prompt
# is recorded ONLY as a ``DECIDED: <choice>`` PR comment (hstack#943), which
# none of the three ``operator ...`` phrases would match. GitHub search ignores
# punctuation, so the phrase is the bare word; the comment-body scan then
# applies the exact, case-sensitive line-start ``DECIDED:`` marker.
GH_SEARCH_PHRASES: tuple[str, ...] = (
    "operator ruling",
    "operator directive",
    "operator decision",
    "DECIDED",
)

# GitHub's issue search does NOT cover comments unless asked: the default scope
# is title and body. A ruling most often lives in a PR COMMENT — which is
# exactly the #8652 shape — so both scopes are queried explicitly rather than
# trusting a default that would have missed the case this tool exists for.
GH_COMMENT_SCOPE = "in:comments"
GH_SEARCH_SCOPES: tuple[str, ...] = ("in:title,body", GH_COMMENT_SCOPE)

# ``gh search issues`` excludes pull requests unless this flag is given. Named
# rather than inlined so the reported completeness line and the command are
# provably the same fact.
GH_INCLUDE_PRS = "--include-prs"

# How many topic terms are ANDed onto a GitHub query. GitHub ANDs every term, so
# a long topic narrows the search to nothing and reports a confident zero —
# measured: `"operator ruling" quarantine grain` returns [] on this repo while
# both the phrase and the topic are all over it. Two terms is the compromise,
# and the count is REPORTED with the result so a zero is read correctly.
GH_TERM_CAP = 2


def gh_terms(terms: list[str]) -> list[str]:
    """The ``GH_TERM_CAP`` most specific topic terms, deterministically chosen."""
    return sorted(set(terms), key=lambda term: (-len(term), term))[:GH_TERM_CAP]


def _gh_query(phrase: str, terms: list[str], scope: str) -> str:
    return " ".join([f'"{phrase}"', *gh_terms(terms), scope])


def _gh_command(repo: str, query: str, limit: int) -> list[str]:
    return [
        "gh",
        "search",
        "issues",
        query,
        GH_INCLUDE_PRS,
        "--repo",
        repo,
        "--limit",
        str(limit),
        "--json",
        "number,title,url,updatedAt,state,isPullRequest",
    ]


def _gh_search(repo: str, phrase: str, terms: list[str], limit: int, cwd: Path,
               scope: str) -> list[dict[str, object]]:
    query = _gh_query(phrase, terms, scope)
    raw = _run(_gh_command(repo, query, limit), cwd)
    return _gh_rows(raw, f"repo={repo!r} query={query!r}")


def _gh_hit(row: dict[str, object], phrase: str, terms: list[str], symbol: str | None,
            context: str) -> Hit:
    title = str(row.get("title") or "")
    updated = str(row.get("updatedAt") or "")
    kind = "PR" if row.get("isPullRequest") else "issue"
    state = str(row.get("state") or "")
    return Hit(
        source="github",
        location=_gh_location(row, context),
        date=_iso_date(updated),
        score=score_window(title, terms, symbol, False) + 1,
        # The date on a THREAD row is its last update, which is NOT when any
        # ruling in it was made — say so on the line, because the reader is
        # deciding whether an existing ruling supersedes their question and a
        # wrong date answers that wrongly. The comment-level hits harvested by
        # :func:`harvest_comment_rulings` carry the real one.
        text=(
            f"[{kind} {state}] {title}\n"
            f"  matched phrase: {phrase!r} (title/body/comments)\n"
            f"  date above is the THREAD's last update ({updated or 'unknown'}), "
            "NOT the date of any ruling in it"
        ),
    )


def _record_github_bounds(report: SearchReport, repo: str, terms: list[str], limit: int,
                          queries: int, distinct: int) -> None:
    """State the bound WITH the result, so a zero is never read as completeness."""
    report.searched.append(
        f"github: {queries} queries against {repo} — phrases "
        f"{list(GH_SEARCH_PHRASES)} x scopes {list(GH_SEARCH_SCOPES)}, each ANDed with "
        f"the {len(gh_terms(terms))} most specific topic terms {gh_terms(terms)}, "
        f"each passing {GH_INCLUDE_PRS} so PULL REQUESTS are searched too (gh excludes "
        f"them by default), BOUNDED at --gh-limit={limit} results EACH (so at most "
        f"{queries * limit} threads; {distinct} distinct returned)"
    )
    report.not_searched.append(
        f"github: any thread ranked below the {limit}-result bound per query; any ruling "
        f"written with a marker outside {list(GH_SEARCH_PHRASES)}; and — because GitHub "
        f"ANDs every term — any thread that does not contain BOTH {gh_terms(terms)}. A "
        "zero here means 'no indexed thread matched those exact terms', NEVER 'no ruling "
        "exists'."
    )


def _record_comment_bounds(
    report: SearchReport, matched: int, read: int, unreadable: int,
) -> None:
    """State what the comment fetch covered, and what the bound left out.

    ``matched`` is EVERY ``in:comments`` row this run saw, including one
    whose ``number`` could not be read (``unreadable``, issue #9332) — never
    just the ones that made it into the fetch list, or the ratio flatters a
    coverage this run did not actually achieve.
    """
    report.searched.append(
        f"github comments: the comment BODIES of {read} of {matched} "
        f"{GH_COMMENT_SCOPE} thread(s) were read and dated by the COMMENT's own "
        f"created_at — BOUNDED at {GH_COMMENT_THREAD_CAP} threads x "
        f"{GH_COMMENTS_PER_THREAD} comments"
    )
    if matched > GH_COMMENT_THREAD_CAP:
        report.not_searched.append(
            f"github comments: {matched - GH_COMMENT_THREAD_CAP} matched thread(s) "
            f"beyond the {GH_COMMENT_THREAD_CAP}-thread fetch bound had NO comment body "
            "read — their rulings are reported at the THREAD's date or not at all"
        )
    if unreadable:
        report.not_searched.append(
            f"github comments: {unreadable} of {matched} {GH_COMMENT_SCOPE} row(s) "
            "carried no usable integer `number` and could NOT be queued for a "
            "comment-body fetch — their comment bodies were NOT read and are "
            "counted above (issue #9332)"
        )


def _register_comment_scope_row(
    row: dict[str, object], threads: list[int], unreadable: set[str],
    report: SearchReport, context: str,
) -> None:
    """Queue an ``in:comments`` search row for its comment-body fetch — or, if
    its ``number`` cannot be read, record the row as UNREADABLE rather than
    silently dropping it from both the fetch list and the coverage count
    (issue #9332). A row this run cannot fetch is a row this run did NOT
    search, never a row that counts as covered by omission.
    """
    number = row.get("number")
    if isinstance(number, int):
        if number not in threads:
            threads.append(number)
        return
    identity = _gh_location(row, context)
    if identity in unreadable:
        return
    unreadable.add(identity)
    message = (
        f"github: a {GH_COMMENT_SCOPE} search row for {context} carried no usable "
        f"integer `number` (got {number!r} at {identity}) — its comment bodies "
        f"could NOT be fetched and are NOT read as 'no ruling'"
    )
    report.not_searched.append(message)
    # This is a malformed API response, not merely an untried bound (unlike
    # the GH_COMMENT_THREAD_CAP truncation above) — record it in `failures`
    # too so `main()` exits non-zero and prints the INCOMPLETE stderr
    # diagnostic. Without this, a caller reading only the exit code sees a
    # clean 0 for a search that silently dropped a row it could not resolve
    # (agent-review MEDIUM, tracker #10406).
    report.failures.append(message)


def _collect_thread_hits(repo: str, terms: list[str], symbol: str | None, limit: int,
                         cwd: Path, report: SearchReport, seen: set[str],
                         threads: list[int]) -> tuple[int, int]:
    """Run every phrase x scope query, appending thread hits.

    Returns ``(queries, unreadable_comment_rows)`` — the second is how many
    DISTINCT ``in:comments`` rows could not be queued for a comment fetch
    (issue #9332), which the caller must fold into the comment-coverage
    denominator.
    """
    queries = 0
    unreadable: set[str] = set()
    for phrase in GH_SEARCH_PHRASES:
        for scope in GH_SEARCH_SCOPES:
            queries += 1
            context = f"repo={repo!r} query={_gh_query(phrase, terms, scope)!r}"
            for row in _gh_search(repo, phrase, terms, limit, cwd, scope):
                if scope == GH_COMMENT_SCOPE:
                    _register_comment_scope_row(
                        row, threads, unreadable, report, context,
                    )
                hit = _gh_hit(row, phrase, terms, symbol, context)
                if hit.location in seen:
                    continue
                seen.add(hit.location)
                report.hits.append(hit)
    return queries, len(unreadable)


def search_github(repo: str, terms: list[str], symbol: str | None, limit: int, cwd: Path,
                  report: SearchReport) -> None:
    """Bounded search of issue/PR titles, bodies and comments for the same markers."""
    if shutil.which("gh") is None:
        raise RulingSearchError(
            "`gh` is not on PATH, so no issue or PR comment could be searched. "
            "Re-run with --no-gh to search the tree only — and read the result as "
            "TREE-ONLY, never as 'no ruling exists'."
        )
    seen: set[str] = set()
    comment_threads: list[int] = []
    queries, unreadable = _collect_thread_hits(
        repo, terms, symbol, limit, cwd, report, seen, comment_threads,
    )
    distinct = len(seen)
    read = harvest_comment_rulings(repo, comment_threads, terms, symbol, cwd, report, seen)
    _record_github_bounds(report, repo, terms, limit, queries, distinct)
    _record_comment_bounds(
        report, len(comment_threads) + unreadable, read, unreadable,
    )


def resolve_repo(cwd: Path) -> str:
    """The ``owner/name`` slug, or a loud failure — never a silent empty string."""
    raw = _run(["gh", "repo", "view", "--json", "nameWithOwner"], cwd)
    data = _parse_json(raw, "gh repo view", f"cwd={str(cwd)!r}")
    if not isinstance(data, dict):
        raise RulingSearchError(
            f"`gh repo view` returned {type(data).__name__} for cwd={str(cwd)!r}, "
            "expected an object with nameWithOwner — pass --repo"
        )
    slug = data.get("nameWithOwner")
    if not isinstance(slug, str) or not slug.strip():
        raise RulingSearchError(
            f"`gh repo view` returned no usable nameWithOwner for cwd={str(cwd)!r} "
            f"(got {slug!r}) — pass --repo"
        )
    return slug.strip()
