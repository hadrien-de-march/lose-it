"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import importlib
from collections.abc import Sequence
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, NoReturn

from codex_own_pr import _tracker_listing as tracker_listing
from codex_own_pr._daemon_orchestrate_defer import (
    _TRACKING_ISSUE_SOURCE_SHA_RE,
    DEFERRED_MEDIUM_LABEL,
    OrchestrateDeferError,
    _bounded_sha_matches,
    _row_tracker_label_names,
    _validate_issue_row,
    _validated_issue_rows,
)
from codex_own_pr._mdw_closing import (
    _tracker_findings_block,
)
from codex_own_pr._mdw_config import (
    _LABEL_SCAN_CACHE,
    _TRACKER_SEARCH_LIMIT,
    GhRunner,
    _gh_json,
    _LabelScanPage,
)
from codex_own_pr._mdw_records import (
    _records_mismatch_reason,
    _tracker_records_match_expected,
)
from codex_own_pr._mdw_restamps import restamped_findings_block

if TYPE_CHECKING:
    pass


def _seam() -> ModuleType:
    """``codex_own_pr.medium_defer_watchdog``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.medium_defer_watchdog")


def _tracker_candidate_queries() -> list[list[str]]:
    """The label enumerations, every state: they depend on no text matching at
    all, so they also find a tracker stamped with an ABBREVIATED Source SHA,
    which ``_bounded_sha_matches`` accepts as a 7-to-40 hex prefix (hstack#1517
    review HIGH). The head-in-body and exact-title candidates come from the
    shared listing (``_listed_candidates``), never from GitHub's issue search.
    """
    return [["--label", label] for label in (DEFERRED_MEDIUM_LABEL, "codex:fix")]


def _listed_candidates(run_gh: GhRunner, *, repo: str, title: str, current_head: str) -> list[dict[str, object]]:
    """The OPEN trackers of the shared listing whose body names this head in full
    (title-independent, hstack#1516) or whose title is exactly this deferral's.
    These were GitHub issue SEARCHES (30 a minute; starved on 2026-12-19); the
    TTL-cached listing serves discovery only, as every candidate is re-read live
    (``_reread_issue_row``) before it is acted on."""
    with tracker_listing.refusals_as(OrchestrateDeferError):
        rows = tracker_listing.open_trackers(run_gh, repo=repo)
    return [row for row in rows if row.get("title") == title or current_head in str(row.get("body", ""))]


def _refuse_saturated_label_page(
    query: Sequence[str], *, repo: str, current_head: str, limit: int
) -> NoReturn:
    """A label page that filled its window has not answered the question asked.

    Reached only after every candidate has been judged and NONE was a valid
    tracker. A saturated page cannot cause a duplicate filing once a match is
    already in hand, so refusing while holding one aborted reconciliation for a
    PR that had nothing to file (hstack#1517 review HIGH). The refusal survives
    for the genuinely-unmatched case, which is the one where an unseen tracker
    beyond the window would become a duplicate.

    The remedy names the ONE knob that shrinks the scan without breaking dedup.
    Stripping the label would shrink it too, and was recommended here until
    round 21 — but the label IS part of tracker identity, so an unlabelled
    tracker stops being found at all and the next run files a replacement for a
    finding that was already fixed (hstack#1517 review MEDIUM).
    """
    raise OrchestrateDeferError(
        f"the '{query[1]}' scan for {repo} filled its {limit}-issue window, "
        f"so a tracker for {current_head} beyond it cannot be ruled out. "
        f"Raise _TRACKER_LABEL_SCAN_LIMIT so the window covers this repo's "
        f"tracker history. Do NOT strip the '{query[1]}' label from resolved "
        "trackers to shrink the scan: the label is part of tracker identity, "
        "so an unlabelled tracker stops being found at all and the next run "
        "files a replacement for a finding that was already fixed "
        "(hstack#1517 review MEDIUM). Closing them does not shrink it either "
        "— the scan uses --state all by design, because a CLOSED tracker "
        "still proves the deferral was captured. Until the window is raised "
        "this path refuses rather than risking a duplicate"
    )


def _tracker_query_page(
    run_gh: GhRunner, *, repo: str, query: Sequence[str]
) -> _LabelScanPage:
    """One candidate query's page, failing loud rather than reading empty.

    Refuses a payload that is not a list, because treating a parsed scalar as
    "no candidates" is indistinguishable from "no tracker exists", which files
    a duplicate. The blank-stdout case is refused earlier still, at ingest in
    ``_gh_json`` (hstack#1614).

    A FULL label page is NOT refused here. Whether an unanswered window matters
    depends on what the OTHER queries found, which only the caller knows, so the
    condition is RECORDED on the page (``_LabelScanPage.saturated``, which
    ``_tracker_candidate_rows`` reads back) instead of raised on the spot
    (hstack#1517 review HIGH).

    Label scans are cached per (repo, query) — repo-wide and head-independent, so
    one enumeration answers every PR in a sweep. The cache feeds DISCOVERY only:
    a page one sweep old can merely widen or narrow the candidate list, and
    nothing is ACTED on until it has been re-read live (``_reread_issue_row``).
    A saturated page is cached like any other, carrying the window state observed
    when it was fetched, so a warm cache still refuses (it cannot "skip the
    raise" the way a cached refusal once did) and a page later grown by a local
    filing still does not (hstack#1517 review HIGH). Keyed by repo AND query so a
    second repo in one process cannot read the first one's rows; the SHA and
    title searches are not cached, being per-head by construction.
    """
    is_label_scan = query[0] == "--label"
    if is_label_scan:
        cached = _LABEL_SCAN_CACHE.get((repo, tuple(query)))
        if cached is not None:
            return cached
    limit = _seam()._TRACKER_LABEL_SCAN_LIMIT if is_label_scan else _TRACKER_SEARCH_LIMIT
    rows = _gh_json(
        run_gh,
        [
            "issue", "list", "--repo", repo, "--state", "all",
            *query,
            "--json", "number,state,title,labels,body", "--limit", str(limit),
        ],
    )
    validated = _validated_issue_rows(rows, repo=repo, query=query)
    page = _LabelScanPage(
        rows=validated, saturated=is_label_scan and len(validated) >= limit
    )
    if is_label_scan:
        _LABEL_SCAN_CACHE[(repo, tuple(query))] = page
    return page


@dataclass(frozen=True)
class _TrackerCandidates:
    """What discovery turned up, and which label windows it could not see past.

    ``saturated_queries`` is carried rather than raised so the caller can judge
    every candidate first: a saturated page is only a problem when no valid
    tracker was found (hstack#1517 review HIGH).
    """

    rows: list[dict[str, object]]
    saturated_queries: list[tuple[str, ...]]


def _tracker_candidate_rows(
    run_gh: GhRunner, *, repo: str, title: str, current_head: str
) -> _TrackerCandidates:
    """Every issue that could be the tracker for this head, once per SNAPSHOT (number, body, labels).

    Two cached pages may hold one issue before and after a re-stamp, and either may be the older: dropping the second
    by number alone lost the row that names this head, and with it the live re-read (hstack#6760 review).
    Acceptance is unchanged and still happens in the caller: label, bounded SHA
    match, finding records. Widening the candidate set cannot widen that.
    """
    seen: set[tuple[int, str]] = set()
    rows: list[dict[str, object]] = []
    saturated: list[tuple[str, ...]] = []
    pages = [_LabelScanPage(rows=_listed_candidates(run_gh, repo=repo, title=title, current_head=current_head),
                            saturated=False)]
    for query in _tracker_candidate_queries():
        page = _tracker_query_page(run_gh, repo=repo, query=query)
        if page.saturated:
            saturated.append(tuple(query))
        pages.append(page)
    for page in pages:
        for row in page.rows:
            number = row.get("number")
            if isinstance(number, int) and not isinstance(number, bool):
                snapshot = (number, repr((row.get("body"), row.get("labels"))))
                if snapshot in seen:
                    continue
                seen.add(snapshot)
            rows.append(row)
    return _TrackerCandidates(rows=rows, saturated_queries=saturated)


def _reread_issue_row(
    run_gh: GhRunner, *, repo: str, number: int
) -> dict[str, object]:
    """Re-read ONE issue so acceptance decides on live state, not a snapshot.

    Discovery may answer from a label page enumerated earlier in the sweep, and a
    row snapshotted ``OPEN`` can have been closed since. Accepting that snapshot
    reported "already tracked" and suppressed the recovery this watchdog exists
    to perform — the SILENT direction (hstack#1517 review HIGH).

    Rows are selected for re-read on IDENTITY alone (``_provisional_tracker``),
    which is what keeps this to roughly one request per PR about to be reported
    already-tracked rather than one per candidate on a repo-wide label page. It
    is also why no state or closure rule may run before it: those rules exist to
    be answered from THIS response, and answering them from the snapshot deletes
    the candidate they were going to be applied to (hstack#1517 review round 24
    HIGH).

    What remains un-re-read is a snapshot whose IDENTITY fields (label, Source
    SHA, finding records) differ from the live issue's. That direction at worst
    files a visible duplicate, never a suppressed recovery, so it does not earn a
    request.
    """
    row = _gh_json(
        run_gh,
        [
            "issue", "view", str(number), "--repo", repo,
            "--json", "number,state,title,labels,body",
        ],
    )
    return _validate_issue_row(
        row, context=f"gh issue view #{number} for {repo} returned"
    )


@dataclass(frozen=True)
class _TrackerAcceptance:
    """Everything a candidate row is judged against.

    Bundled so the identity pass over the discovered snapshots and the fuller
    pass over the live re-read read the SAME expected head and finding records.
    Acceptance is a strict superset of discovery — the same identity rules plus
    the state-dependent ones — and the two must never disagree about what
    identity means.
    """

    repo: str
    current_head: str
    expected_finding_records: tuple[str, ...]
    current_review_published_at: str


def _tracker_row_identity(row: dict[str, object]) -> int | None:
    """The issue number if the row could be a tracker at all, else ``None``.

    IDENTITY only — the number and the label. STATE is deliberately NOT read
    here: it is the field a discovery row is most likely to be stale about, and
    rejecting a candidate on a snapshot's state kept the live re-read that exists
    to correct it from ever happening (hstack#1517 review round 24 HIGH).
    ``_tracker_live_state`` reads it, off the re-read row.

    Accepts the new ``deferred-medium`` label OR the legacy ``codex:fix`` label
    (label-migration window, hstack#1480): a tracker filed before a consumer
    synced the rename still carries the old label and must still suppress
    re-recovery. Parity with the merge gate's dual-label accept.

    The label test is the producer's ``_row_tracker_label_names``, not a second
    copy: the two sites judge the SAME trackers, so a tracker one of them
    recognises must not be invisible to the other (hstack#1516). That also makes
    the match CASE-INSENSITIVE, as GitHub label names are — a repo whose label
    reads ``Deferred-Medium`` holds the same label as ``deferred-medium``, and
    reading it as unlabelled here means the watchdog files a duplicate beside a
    tracker it already had (hstack#1566 review HIGH).
    """
    number = row.get("number")
    if isinstance(number, bool):
        return None
    if isinstance(number, int):
        parsed = number
    elif isinstance(number, str) and number.isdigit():
        parsed = int(number)
    else:
        return None
    if not _row_tracker_label_names(row):
        return None
    return parsed


def _tracker_live_state(row: dict[str, object], *, number: int) -> str:
    """``OPEN`` or ``CLOSED`` off a LIVE row; anything else is a refusal.

    Split out of ``_tracker_row_identity`` so no state judgement can run against
    a discovery snapshot. Called only on a row just returned by
    ``_reread_issue_row``, and only AFTER identity matched — so the issue this
    reads is already known to be THIS head's tracker.

    That is why an unreadable state cannot leave as an ordinary non-match. GitHub
    issues are ``OPEN`` or ``CLOSED``; a third value is a malformed response
    about OUR tracker, and returning ``None`` for it made ``_accepted_tracker``
    report "not the tracker", which files a duplicate beside the real one and
    calls it a recovery (hstack#1517 review round 25 MEDIUM). A row that is
    somebody else's tracker, or no tracker at all, never gets this far.
    """
    raw_state = row.get("state")
    state = str(raw_state or "").upper()
    if state not in {"OPEN", "CLOSED"}:
        raise OrchestrateDeferError(
            f"issue #{number} matches this head on label, Source SHA and finding "
            f"records but reports state {raw_state!r:.80}, and a GitHub issue is "
            "OPEN or CLOSED. Refusing to read an unreadable state as 'not the "
            "tracker', which would file a duplicate beside it"
        )
    return state


def _refuse_two_source_shas(number: int, source_shas: list[str]) -> NoReturn:
    """A tracker records exactly one head; two makes it unreadable.

    NOT an ordinary non-match. Folding corruption into the same rejection as
    "this tracker is for another head" let a body carrying two identical
    current-head lines fall through to filing a duplicate while reporting
    success (hstack#1517 review MEDIUM). Refuse, name the issue, and let ``main``
    count it per PR.
    """
    raise OrchestrateDeferError(
        f"issue #{number} records {len(source_shas)} "
        f"'**Source SHA:**' values ({', '.join(source_shas)!r:.120}) and a "
        "tracker has exactly one. Refusing to guess which head it speaks "
        "for — fix the issue body to a single Source SHA"
    )


def _tracker_head_mismatch(
    *,
    row: dict[str, object],
    number: int,
    spec: _TrackerAcceptance,
) -> str | None:
    """``None`` if this row's BODY proves the deferral for ``spec.current_head``.

    Otherwise the REASON it does not, in this path's own vocabulary — the same
    three distinctions the code already made, returned instead of collapsed into
    a bare ``False`` so a rejected tracker can be logged with the reason rather
    than disappearing (hstack#1526). Discovery ignores the reason and reads only
    whether one came back.

    BODY only, and no gh call: the Source SHA and the finding records. Whether a
    tracker that records this head still DISCHARGES the deferral is a different
    question, answered from live state in ``_accepted_tracker``.

    NO parent check. Identity is the label (``_tracker_row_identity``), the
    Source SHA and the finding records -- the shape `main` used, minus its
    exact-title gate, which is what hstack#1516 is about.

    Every rule that read the tracker's own PROSE to decide whose it was got
    imitated by that prose: a `Parent PR:` line planted in a finding, a fenced
    block showing a whole metadata section, a fence opened after the heading. The
    body is fully attacker-controlled and Markdown gave the regexes no boundary
    to stand on, so the reading is gone rather than narrowed a fifth time
    (hstack#1517, DECIDED option B).

    Accepted residual: two PRs sharing a head SHA AND an identical finding set
    would match each other's tracker. That needs two PRs off one head against
    different bases with the same findings. The alternative failed four times,
    and each failure SUPPRESSED a recovery -- the silent direction -- where this
    one at worst files a visible duplicate. Identity is re-opened as a
    producer-side change on #1516.

    Owner is NOT part of tracker identity (codex-free decouple): it is a courtesy
    pointer recorded only when one resolves, so it must not gate the match. A
    tracker filed ownerless (interactive flow, or a repo with no resolvable
    daemon owner) must still be recognised on the next sweep -- otherwise the
    watchdog files a duplicate.
    """
    body = str(row.get("body") or "")
    source_shas = _TRACKING_ISSUE_SOURCE_SHA_RE.findall(body)
    # The `any(...)` guard keeps the two-Source-SHA refusal PROPORTIONATE. The
    # candidate set includes a repo-wide LABEL scan, so without it a single
    # malformed issue belonging to some other PR aborted every PR in the sweep —
    # one corrupt body anywhere becoming a fleet-wide outage (hstack#1517 review
    # HIGH). Corruption is only ours to refuse when the tracker claims OUR head;
    # otherwise it is somebody else's tracker and an ordinary non-match.
    if len(source_shas) > 1 and any(
        _bounded_sha_matches(sha, spec.current_head) for sha in source_shas
    ):
        _refuse_two_source_shas(number, source_shas)
    if not source_shas or not _bounded_sha_matches(source_shas[0], spec.current_head):
        return "its '**Source SHA:**' does not record this head"
    findings_block = restamped_findings_block(body, current_head=spec.current_head, issue_number=number)
    if findings_block is None:
        findings_block = _tracker_findings_block(body, issue_number=number)
    if findings_block is None:
        return "its body has no parseable findings section"
    if not _tracker_records_match_expected(
        findings_block, spec.expected_finding_records
    ):
        return _records_mismatch_reason(findings_block, spec.expected_finding_records)
    return None
