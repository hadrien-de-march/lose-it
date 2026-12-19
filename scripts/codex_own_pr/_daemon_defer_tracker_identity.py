# Source part of ``_daemon_orchestrate_defer``: the four-clause tracker-identity predicate and its live
# re-read.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import (
        _LEGACY_TRACKER_LABEL_FOLDED,
        _TRACKER_LABELS,
        _TRACKER_LABELS_FOLDED,
        OrchestrateDeferError,
    )
    from codex_own_pr._daemon_defer_issue_rows import (
        _ISSUE_REFERENCE_RE,
        _TRACKER_LABEL_SCAN_LIMIT,
        _TRACKER_PASS_FIELDS,
        _bounded_sha_matches,
        _validate_issue_row,
        _validated_issue_number,
        _validated_page_rows,
    )
    from codex_own_pr._daemon_defer_md_fences import _TRACKING_ISSUE_FINDINGS_HEADING_RE, _TRACKING_ISSUE_SOURCE_SHA_RE
    from codex_own_pr._daemon_defer_md_visible import _visible_identity_text
    from codex_own_pr._daemon_defer_review import _ISSUE_VIEW_ABSENT, _run_gh
    from codex_own_pr._daemon_orchestrate_defer import logger, tracker_listing

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _title_crosslinks_parent(title: str, *, parent_pr: int, repo: str | None = None) -> bool:
    """Whether ``title`` cross-links parent PR ``#<parent_pr>`` (bare, or qualified with ``repo``).

    ONE definition, called by BOTH the tracker-identity predicate (clause 4) and
    the pre-merge gate ``_assert_issue_exists_and_crosslinks_parent``. The two
    cannot disagree, which is what makes an adopted differently-titled tracker
    provably able to pass that gate instead of wedging every retry on it
    (hstack#1566 review HIGH).

    The reference is matched as a WHOLE ``#<digits>`` token, never as a raw
    substring: ``"#2315" in "#23150"`` is True, and reading that as a cross-link
    selects issue #23150 as parent #2315's tracker and then REFRESHES ITS BODY,
    destroying an unrelated tracker. Both boundaries are enforced -- the token
    is bounded on the left by the ``#`` (with no digit before it) and on the
    right by a non-digit -- so ``#2315`` matches neither ``#23150`` nor
    ``#123150``. Digits are compared as the LITERAL string, so ``#02315`` is not
    parent 2315 either; that keeps acceptance a strict subset of the previous
    substring rule, i.e. the pre-merge gate still refuses every title it refused
    before and now additionally refuses the digit-boundary near-misses.
    """
    for reference in _ISSUE_REFERENCE_RE.finditer(title):
        if reference.group("number") != str(parent_pr):
            continue
        qualifier = reference.group("repo")
        # ``owner/repo#2315`` is THIS parent only when it names this repository;
        # a reference into another repository is not a cross-link to it.
        if qualifier is None or (repo is not None and qualifier.lower() == repo.lower()):
            return True
    return False


def _validated_issue_state(row: dict[str, object], *, number: int, context: str) -> str:
    """``OPEN`` or ``CLOSED`` off an already-validated row; anything else refuses.

    The type check upstream only proves ``state`` is a str, so a payload reading
    ``"UNKNOWN"`` (a gh version change, a proxy, a truncated field) survived it
    and was then compared against ``"OPEN"``, missed, and read as an ordinary
    non-match. With no other candidate the caller filed a duplicate beside the
    tracker it could not classify — the hidden-failure path this whole module
    exists to close (hstack#1566 review MEDIUM).

    A GitHub issue has exactly two states, so a third value is not a non-match:
    it is a malformed answer about an issue that may well BE the tracker. Refuse
    and name it, the same rule as the watchdog's ``_tracker_live_state``.
    """
    state = str(row.get("state") or "").upper()
    if state not in {"OPEN", "CLOSED"}:
        raise OrchestrateDeferError(
            f"{context} issue #{number} with state {row.get('state')!r:.80}, "
            "which is neither 'OPEN' nor 'CLOSED'; refusing to read an "
            "unclassifiable issue as 'not the tracker', which would file a "
            "duplicate beside it"
        )
    return state


def _row_tracker_label_names(row: dict[str, object]) -> set[str]:
    """The accepted tracker labels this (already validated) row carries, FOLDED.

    Case-folded because GitHub label names are case-insensitive; see
    ``_TRACKER_LABELS_FOLDED``. Callers therefore compare against the folded
    spellings (``{"codex:fix"}``), never against a repo's own casing.
    """
    labels = row.get("labels")
    if not isinstance(labels, list):
        return set()
    names = {
        str(label.get("name") if isinstance(label, dict) else label).casefold()
        for label in labels
    }
    return names & _TRACKER_LABELS_FOLDED


def _body_records_head(*, body: str, number: int, current_head: str) -> bool:
    """Whether the body's ``**Source SHA:**`` FIELD records ``current_head``.

    A FIELD read, anchored to its own line, not a substring test over the whole
    body (hstack#1566 review HIGH): the stamp may be ABBREVIATED (a 7-to-40 hex
    prefix, which a substring test rejects and then duplicates), and a foreign
    tracker may QUOTE our full stamp inside a sentence or record it beside its
    OWN Source SHA (which a substring test adopts and then overwrites).

    Two distinct fields where one claims OUR head is a corrupt tracker for this
    deferral, not an ordinary non-match -- refuse rather than guess which one
    speaks for it. Same rule, same reason, as the watchdog's two-Source-SHA
    refusal.
    """
    found = _TRACKING_ISSUE_SOURCE_SHA_RE.findall(body)
    if len(found) > 1 and any(
        _bounded_sha_matches(sha, current_head) for sha in found
    ):
        raise OrchestrateDeferError(
            f"issue #{number} carries {len(found)} '**Source SHA:**' fields "
            f"({', '.join(found[:4])}) and one of them claims head "
            f"{current_head}; refusing to guess which one speaks for the tracker"
        )
    return bool(found) and _bounded_sha_matches(found[0], current_head)


def _tracker_mismatch_reason(
    row: dict[str, object], *, parent_pr: int, current_head: str, context: str, repo: str | None = None
) -> str | None:
    """Why ``row`` is NOT this deferral's tracker, clause by clause, or None when it is.

    THE predicate, in the order the section comment above states it, returning
    the first failing clause WITH the observed value so a live re-read that
    refuses a discovery match can be diagnosed from the log alone (round-37
    review of hstack#1566). Rows reaching here are already validated, so every
    field read is total.
    """
    number = _validated_issue_number(row, context=context, position="")
    state = _validated_issue_state(row, number=number, context=context)
    if state != "OPEN":
        return f"its state is {state}, not OPEN"
    title = str(row.get("title") or "")
    if not _title_crosslinks_parent(title, parent_pr=parent_pr, repo=repo):
        return f"its title {title!r} no longer cross-links parent #{parent_pr}"
    carried = _row_tracker_label_names(row)
    if not carried:
        return "it carries no tracker label"
    prose = _visible_identity_text(str(row.get("body") or ""))
    if carried == {_LEGACY_TRACKER_LABEL_FOLDED} and not _TRACKING_ISSUE_FINDINGS_HEADING_RE.search(prose):
        return "it carries only the legacy label and its visible body has no findings heading"
    if not _body_records_head(body=prose, number=number, current_head=current_head):
        stamps = _TRACKING_ISSUE_SOURCE_SHA_RE.findall(prose)
        return f"its visible body records Source SHA {stamps!r}, not head {current_head}"
    return None


def _row_is_this_deferrals_tracker(
    row: dict[str, object], *, parent_pr: int, current_head: str, context: str, repo: str | None = None
) -> bool:
    """THE predicate; see ``_tracker_mismatch_reason`` for the clauses and their reasons."""
    return (
        _tracker_mismatch_reason(row, parent_pr=parent_pr, current_head=current_head, context=context, repo=repo)
        is None
    )


@dataclass(frozen=True)
class _TrackerQuery:
    """One discovery query, and whether it can DECIDE the tracker predicate.

    ``decides_predicate`` is the field the saturation rule turns on. A label
    enumeration decides: carrying a tracker label is clause 2 of the predicate,
    so a COMPLETE label page that yields no match is a PROOF that no row can
    qualify -- an exhaustive, positive result, not a gap. The SHA-in-body search
    only CORROBORATES: it is a text search that can miss an abbreviated stamp,
    so it can add a tracker the label pages already covered, never rule one out.
    """

    parts: tuple[str, ...]
    limit: int
    decides_predicate: bool


#: The Source-SHA pass's source: the shared open-tracker listing (``_tracker_listing``), never the issue search.
_LISTING_QUERY = "listing:open-deferred-medium"


def _listed_rows_quoting(*, repo: str, current_head: str) -> list[dict[str, object]]:
    """The listed OPEN trackers whose body quotes ``current_head``, through the TTL cache: the title pass just listed
    live under the claim, and this pass only corroborates (the label pages decide; a candidate is re-read live)."""
    with tracker_listing.refusals_as(OrchestrateDeferError):
        rows = tracker_listing.open_trackers(lambda args: _run_gh(list(args)), repo=repo)
    return [row for row in rows if current_head in str(row.get("body", ""))]


def _tracker_queries() -> list[_TrackerQuery]:
    """The query forms that can surface a tracker, each with its window.

    Three shapes, because no single one covers the field. The listed trackers
    whose body quotes the full head are title-independent and find a tracker
    filed under a different wording; that match is local, on the shared
    listing, never GitHub's issue search. It does NOT cover an ABBREVIATED
    Source SHA, so the LABEL enumerations close that gap, depending on no text
    matching at all. The same three shapes the watchdog settled on in
    hstack#1517.
    """
    return [
        _TrackerQuery(
            parts=(_LISTING_QUERY,),
            limit=tracker_listing.MAX_LISTED,
            decides_predicate=False,
        ),
        *(
            _TrackerQuery(
                parts=("--state", "open", "--label", label),
                limit=_TRACKER_LABEL_SCAN_LIMIT,
                decides_predicate=True,
            )
            for label in _TRACKER_LABELS
        ),
    ]


def _tracker_in_one_page(
    *, repo: str, query: Sequence[str], limit: int, parent_pr: int, current_head: str
) -> tuple[int | None, bool]:
    """One resolved query's page: the winning tracker, and whether it saturated.

    Split out of ``_existing_open_issue_by_source_sha`` so each unit stays under
    the fleet's 30-line limit (hstack#1566 review MEDIUM): this one judges ONE
    page, the caller sequences the query forms and owns the saturation refusal.

    The saturation flag is reported, not raised on, because this function cannot
    see whether the window mattered: that depends on whether the page was one
    that DECIDES the predicate (``_TrackerQuery.decides_predicate``) and on
    whether a later query answered. The caller owns that judgement. The flag is
    ``False`` whenever a match was found, since a full window cannot cause a
    duplicate filing once a tracker is in hand.
    """
    context = f"gh issue list for {repo} with {list(query)!r} returned"
    rows = (
        _listed_rows_quoting(repo=repo, current_head=current_head)
        if list(query) == [_LISTING_QUERY]
        else _validated_page_rows(repo=repo, query=query, fields=_TRACKER_PASS_FIELDS, limit=limit)
    )
    matches = [
        _validated_issue_number(row, context=context, position="")
        for row in rows
        if _row_is_this_deferrals_tracker(
            row, parent_pr=parent_pr, current_head=current_head, context=context, repo=repo
        )
    ]
    if not matches:
        return None, len(rows) >= limit
    # Deterministic, exactly like the title pass: oldest number wins.
    winner = min(matches)
    logger.info(
        "orchestrate-defer: OPEN tracker #%d cross-links parent #%d and already "
        "carries the Source SHA %s under a title this producer would not have "
        "searched for -- reusing it instead of filing a duplicate beside it "
        "(hstack#1516).",
        winner, parent_pr, current_head,
    )
    return winner, False


def _reread_live_tracker_row(
    *, repo: str, number: int
) -> dict[str, object] | None:
    """The LIVE row for issue ``number``, or ``None`` when the issue is gone.

    Split from the predicate for the 30-line cap (review of hstack#1566), and
    because reading is a different job from judging: this decides only whether
    there IS a row to judge.

    An issue that is GONE is the one gh failure that answers the caller
    question -- it is not our tracker any more -- so it returns None. Every
    OTHER gh failure is operational: a network blip, an auth fault or a rate
    limit says nothing about whether this issue is still our tracker, and
    swallowing one sent the caller on to ``create_issue()``, so a broken
    environment produced a DUPLICATE tracker and a zero exit. Those raise.

    Unparseable or misshapen output raises for the same reason: gh EXITED ZERO,
    so nothing in that response says the tracker changed. The row is validated
    through ``_validate_issue_row`` -- the SAME narrowing a list page gets -- so
    a successful response with, say, ``labels`` as an object is refused here
    rather than silently reading as "no labels" and filing a duplicate.
    """
    try:
        raw = _run_gh([
            "issue", "view", str(number), "--repo", repo,
            "--json", ",".join(_TRACKER_PASS_FIELDS),
        ])
        row = json.loads(raw)
    except OrchestrateDeferError as exc:
        if not _ISSUE_VIEW_ABSENT.search(str(exc)):
            raise
        logger.warning(
            "orchestrate-defer: tracking issue #%d is gone from %s (%s); filing a "
            "fresh tracker rather than overwriting an issue that no longer exists",
            number, repo, exc,
        )
        return None
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"could not parse the live re-read of tracking issue #{number} in "
            f"{repo!r}: {exc}. Refusing to decide whether to overwrite it off "
            "output this scan could not read"
        ) from exc
    return _validate_issue_row(
        row, context=f"gh issue view for {repo} issue #{number} returned"
    )


def _still_this_deferrals_tracker_reason(
    *, repo: str, number: int, parent_pr: int, current_head: str
) -> str | None:
    """Re-ask THE predicate of the LIVE issue, immediately before writing to it.

    Discovery reads a ``gh issue list`` page and the refresh that follows
    OVERWRITES a body. In between, another actor can close the issue, drop its
    tracker label, retitle it, or repurpose it — and the four identity clauses
    then hold of a snapshot rather than of the thing being written to, which is
    the only place they mean anything (hstack#1566 review round 8 HIGH).

    A negative answer is NOT an error: it means this issue stopped being our
    tracker, so the caller falls through to filing a fresh one. That costs a
    duplicate tracker, which is this whole guard's chosen failure direction —
    overwriting a stranger destroys writing that cannot be recovered.

    An issue that is GONE is False for the same reason. Everything the re-read
    could not READ raises instead -- see ``_reread_live_tracker_row``.

    NOTE this narrows the window; it cannot close it. The forge offers no
    conditional body update, so a check and a write are two calls whatever order
    they are made in. Escalated on the PR thread rather than narrowed again.
    """
    row = _reread_live_tracker_row(repo=repo, number=number)
    if row is None:
        return "the issue is gone"
    context = f"gh issue view for {repo} issue #{number} returned"
    # The row must be the issue that was ASKED for. Every clause below reads
    # fields OF THE ROW, so a response carrying a different issue -- a stale
    # cache, a redirect, a gh bug -- satisfied the predicate on #740 and
    # authorised overwriting #739 (round-9 review HIGH). Identity is the one
    # thing the predicate cannot check for itself, because it is not a property
    # of the row.
    #
    # It RAISES rather than answering False: a response for the wrong issue is
    # an invalid re-read, not a genuine predicate miss, and returning False sent
    # the caller on to file a duplicate at exit 0 over what is a broken forge
    # answer (round-11 review MEDIUM).
    returned = _validated_issue_number(row, context=context, position="")
    if returned != number:
        raise OrchestrateDeferError(
            f"re-reading tracking issue #{number} in {repo!r} returned issue "
            f"#{returned} instead. Refusing to decide whether to overwrite it off "
            "a response for a different issue"
        )
    return _tracker_mismatch_reason(
        row, parent_pr=parent_pr, current_head=current_head, context=context, repo=repo
    )


def _still_this_deferrals_tracker(
    *, repo: str, number: int, parent_pr: int, current_head: str
) -> bool:
    """True when the LIVE issue is still this deferral's tracker.

    ``_still_this_deferrals_tracker_reason`` says why not.
    """
    return (
        _still_this_deferrals_tracker_reason(repo=repo, number=number, parent_pr=parent_pr, current_head=current_head)
        is None
    )

def _resolve_tracker_query(query: _TrackerQuery, *, current_head: str) -> _TrackerQuery:
    """``query`` with its ``SHA_IN_BODY`` placeholder replaced by the search clause for ``current_head``."""
    parts = tuple(f"{current_head} in:body" if part == "SHA_IN_BODY" else part for part in query.parts)
    return _TrackerQuery(parts=parts, limit=query.limit, decides_predicate=query.decides_predicate)
