# Source part of ``_daemon_orchestrate_defer``: finding this deferral's tracker by Source SHA and by exact
# title.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import OrchestrateDeferError
    from codex_own_pr._daemon_defer_issue_rows import (
        _TITLE_PASS_FIELDS,
        _TRACKER_SEARCH_LIMIT,
        _TRACKER_SEARCH_WIDEN_FACTOR,
        _refuse_saturated_page,
        _validated_issue_number,
        _validated_page_rows,
    )
    from codex_own_pr._daemon_defer_modes import OrchestrationMode
    from codex_own_pr._daemon_defer_review import _run_gh
    from codex_own_pr._daemon_defer_tracker_identity import (
        _reread_live_tracker_row,
        _resolve_tracker_query,
        _tracker_in_one_page,
        _tracker_queries,
        _TrackerQuery,
        _validated_issue_state,
    )
    from codex_own_pr._daemon_orchestrate_defer import (
        _first_open_title_match,
        _open_issues_by_title,
        _refresh_tracking_issue,
        logger,
    )

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _existing_open_issue_by_source_sha(
    *, repo: str, parent_pr: int, current_head: str
) -> int | None:
    """An OPEN tracker for THIS head and parent that the title search cannot see.

    The title search below is keyed on the title this producer is about to use,
    so a tracker for the same deferral filed under ANY other wording is invisible
    to it -- by hand, or by a different producer -- and the producer files a
    duplicate beside it. Observed as six duplicate pairs across five parent PRs
    in one consumer repo within a day (hstack#1516).

    Acceptance is ``_row_is_this_deferrals_tracker`` and nothing else; see the
    section comment above it for the four clauses and why each is load-bearing.
    The title pass stays PRIMARY and unchanged -- it is the documented
    parent+title idempotency (hstack#894/#1104) and this only widens what is
    visible when it finds nothing.

    Queries are asked in order and the FIRST page holding a match answers, which
    also spares the repo-wide label enumerations on the common path.

    SATURATION IS JUDGED BY WHICH OBSERVATION DECIDES THE PREDICATE, not by
    which search happened to fill its window (hstack#1566 review
    DESIGN_CONFLICT). A refusal exists to say "I could not look", so it is
    honest only while the question is genuinely UNANSWERED:

    * A LABEL enumeration that saturated leaves the predicate UNDECIDED -- the
      label set IS clause 2, so a qualifying row may sit unseen past the window.
      Refuse.
    * Both label enumerations COMPLETE and holding no match DECIDES it: nothing
      in the repo can satisfy the predicate. Return "no tracker" whatever the
      SHA-in-body search did, because a corroborating signal cannot overturn a
      proof. Refusing on it deadlocked tracker creation -- and the parent merge
      behind it -- for any head SHA quoted by 20 unrelated OPEN issues, a thing
      a long-lived PR accumulates naturally.

    Same rule the watchdog already applies at its own fetch site, where only a
    label scan is allowed to record saturation at all.
    """
    undecided: list[_TrackerQuery] = []
    for query in _tracker_queries():
        resolved = _resolve_tracker_query(query, current_head=current_head)
        winner, page_saturated = _tracker_in_one_page(
            repo=repo,
            query=list(resolved.parts),
            limit=resolved.limit,
            parent_pr=parent_pr,
            current_head=current_head,
        )
        if winner is not None:
            return winner
        if page_saturated and resolved.decides_predicate:
            undecided.append(resolved)
    if undecided:
        _refuse_saturated_page(
            repo=repo,
            query=undecided[0].parts,
            limit=undecided[0].limit,
            what=f"an OPEN tracker for parent #{parent_pr} at head {current_head}",
        )
    return None


def _exact_title_matches(
    rows: list[dict[str, object]], *, title: str, context: str
) -> tuple[list[int], list[int]]:
    """The exact-title rows split into (OPEN, CLOSED) numbers, oldest first.

    Split out of ``_existing_open_issue_by_title`` so that function stays under
    the fleet's 30-line limit (hstack#1566 review MEDIUM), and so BOTH passes
    read a row's state through ``_validated_issue_state`` in a place small
    enough to see it: an unclassifiable state refuses here rather than falling
    out of both lists in silence and filing a duplicate under the very title it
    just matched.
    """
    open_matches: list[int] = []
    closed_matches: list[int] = []
    for row in rows:
        if row.get("title") != title:
            continue
        number = _validated_issue_number(row, context=context, position="")
        if _validated_issue_state(row, number=number, context=context) == "OPEN":
            open_matches.append(number)
        else:
            closed_matches.append(number)
    # Deterministic: oldest number wins when a race left duplicates.
    return sorted(open_matches), sorted(closed_matches)


def _title_match_live_status(*, repo: str, number: int, title: str) -> str | None:
    """None when issue ``number`` is still OPEN under exactly ``title`` on a live re-read, else why it is not."""
    row = _reread_live_tracker_row(repo=repo, number=number)
    if row is None:
        return "gone on the live re-read"
    context = f"gh issue view for {repo} issue #{number} returned"
    returned = _validated_issue_number(row, context=context, position="")
    if returned != number:
        raise OrchestrateDeferError(
            f"re-reading tracking issue #{number} in {repo!r} returned issue #{returned} "
            "instead. Refusing to reuse a title match off a response for a different issue"
        )
    state = _validated_issue_state(row, number=number, context=context)
    if state != "OPEN":
        return f"state {state}"
    observed = str(row.get("title") or "")
    if observed != title:
        return f"retitled to {observed!r}"
    return None


def _title_match_still_open(*, repo: str, number: int, title: str) -> bool:
    """Whether issue ``number`` is STILL open under the EXACT ``title``, read live.

    The exact-title branch refreshed straight from the list snapshot, while
    only the stamped branch re-read the live issue: an issue that CLOSED
    between discovery and the refresh was written to, and the merge gate then
    accepted CLOSED as terminal with the current findings recorded only in a
    resolved tracker (round-26 review HIGH on hstack#1566). Same fail-safe
    direction as the stamped branch: a negative answer costs a fresh tracker;
    what the re-read could not READ raises.
    """
    return _title_match_live_status(repo=repo, number=number, title=title) is None


def _existing_open_issue_by_title(*, repo: str, title: str) -> int | None:
    """The oldest OPEN tracking issue with the exact title, if any (see ``_open_issues_by_title``)."""
    matches = _open_issues_by_title(repo=repo, title=title)
    return matches[0] if matches else None


def _reuse_open_title_match(
    *, parent_pr: int, mode: OrchestrationMode, repo: str, title: str, issue_body: str
) -> int | None:
    """The oldest OPEN exact-title tracker that survives the live re-read, refreshed; None when there is none."""
    candidates = _open_issues_by_title(repo=repo, title=title)
    existing, not_reusable = _first_open_title_match(repo=repo, candidates=candidates, title=title)
    if existing is not None:
        logger.info(
            "orchestrate-defer: PR #%d mode=%s — reusing OPEN "
            "title-matched tracking issue #%d (%s); refreshing its "
            "body to the current findings",
            parent_pr, mode, existing, title,
        )
        _refresh_tracking_issue(repo=repo, number=existing, body=issue_body)
        return existing
    if candidates:
        # SAID OUT LOUD, as on the stamped path: the list snapshot offered
        # this issue and the live re-read found it closed, retitled or gone,
        # so the TITLE no longer proves it is ours. The title pass is a
        # shortcut for a tracker of an EARLIER head (stale Source SHA, same
        # title); the structural pass below is the authority and reads the
        # live row itself: a CLOSED issue fails it, a merely retitled issue
        # that still carries the tracker label, THIS head's Source-SHA
        # field and the parent cross-link still passes it and is refreshed
        # -- that is the title-independent identity this PR exists for, and
        # the refresh is append-only, so a wrong match costs a demoted
        # section, never lost writing. Anything else gets a fresh tracker
        # (round-31 review of hstack#1566: the earlier wording promised a
        # fresh tracker unconditionally, which the structural pass did not
        # keep).
        logger.warning(
            "orchestrate-defer: issue(s) %s in %s matched the title search for "
            "parent #%d but none is still OPEN under the exact title %r on the live re-read "
            "(%s); not writing to any on the strength of the title -- one is reused only if the "
            "title-independent identity (label, this head's Source SHA, parent cross-link) "
            "still proves it on the live row, otherwise a FRESH tracker is filed",
            candidates, repo, parent_pr, title, "; ".join(not_reusable),
        )
    return None


def _exact_title_page(*, repo: str, query: list[str], title: str) -> list[dict[str, object]]:
    """The exact-title rows, enumerated: a page that fills its window is re-asked once wider, then refused.

    A full page is not an answer WHATEVER it holds. The OPEN matches on it
    are only candidates -- every one is live-checked, and every one can have
    closed or been retitled since the list -- so returning them off a full
    page let the caller fall through to the SHA pass and file a duplicate
    beside a same-title tracker standing past the window (round-48 review of
    hstack#1566). Same rule as the title-independent pass, applied to the
    pass that runs first; the page is asked once more, wider, so a repo whose
    tracker history merely fills the first window still gets an answer.
    """
    limit = _TRACKER_SEARCH_LIMIT
    rows = _validated_page_rows(repo=repo, query=query, fields=_TITLE_PASS_FIELDS, limit=limit)
    if len(rows) >= limit:
        limit = _TRACKER_SEARCH_LIMIT * _TRACKER_SEARCH_WIDEN_FACTOR
        rows = _validated_page_rows(repo=repo, query=query, fields=_TITLE_PASS_FIELDS, limit=limit)
    if len(rows) >= limit:
        _refuse_saturated_page(repo=repo, query=query, limit=limit, what=f"the exact title {title!r}")
    return rows


def _current_issue_body(*, repo: str, number: int) -> str:
    """The body issue ``number`` carries right now, or "" when it has none."""
    raw = _run_gh(["issue", "view", str(number), "--repo", repo, "--json", "number,body"])
    try:
        loaded = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"gh issue view {number} in {repo} returned unparseable JSON while reading the body to "
            f"preserve ({exc}); raw response (first 300 bytes): {raw[:300]!r}"
        ) from exc
    # The field must be PRESENT and a string. ``{}`` is a successful response
    # that did not carry the body, and reading it as "empty body" would let the
    # refresh below overwrite an issue it never read -- the exact loss the
    # preserve step exists to rule out (round-24 review HIGH on hstack#1566).
    if not isinstance(loaded, dict) or not isinstance(loaded.get("body"), str):
        raise OrchestrateDeferError(
            f"gh issue view {number} in {repo} returned no string body field while reading the "
            f"text to preserve; refusing to refresh over an unread body: {raw[:200]!r}"
        )
    # The answer must name the issue asked for: a stale or crossed response
    # would have the refresh preserve SOME body and overwrite this issue with
    # it, which defeats the append-only guarantee (round-34 review of
    # hstack#1566).
    if loaded.get("number") != number:
        raise OrchestrateDeferError(
            f"gh issue view {number} in {repo} answered for issue {loaded.get('number')!r} while "
            f"reading the body to preserve; refusing to refresh #{number} over another issue's body"
        )
    return str(loaded["body"])
