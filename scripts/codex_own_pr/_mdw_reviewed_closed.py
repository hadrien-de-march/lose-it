"""A CLOSED tracker that omits only advisory LOW records is still judged by its closure proof (hstack#6340).

The identity pass (``_existing_tracking_issue_any_state``) matches a tracker's finding records to the
verdict's EXACTLY, and for the ``medium-only`` mode the verdict's records include its LOW findings. A
hand-filed tracker that records the MEDIUMs only never matched, so while it was OPEN the exact-title
reuse (hstack#1691) kept it, and once it was closed after a merged reviewed disposition nothing did:
the closure proof (``_undischarged_closed_rejection``) was never reached and the watchdog re-filed.
"""

from __future__ import annotations

from collections import Counter

from codex_own_pr._daemon_orchestrate_defer import (
    _TRACKING_ISSUE_SOURCE_SHA_RE,
    _bounded_sha_matches,
)
from codex_own_pr._mdw_candidates import (
    _refuse_saturated_label_page,
    _reread_issue_row,
    _seam,
    _tracker_candidate_rows,
    _tracker_live_state,
    _tracker_row_identity,
    _TrackerAcceptance,
    _TrackerCandidates,
)
from codex_own_pr._mdw_closing import _tracker_findings_block
from codex_own_pr._mdw_config import GhRunner, _log
from codex_own_pr._mdw_policy import _tracker_record_parses
from codex_own_pr._mdw_records import _comparable_record, _validated_finding_records
from codex_own_pr._mdw_restamps import restamped_findings_block
from codex_own_pr._mdw_trackers import _first_live_confirmed_tracker, _undischarged_closed_rejection

# The one severity a tracker may leave out: LOW is advisory under both review.medium_blocks_merge policies.
_ADVISORY = "LOW"


def _records_cover_blocking(block: str, expected: tuple[str, ...], blocking: tuple[str, ...]) -> bool:
    """Some reading of ``block`` holds every blocking record, nothing the verdict does not declare, and omits some.

    An exact match is NOT this pass's: the identity pass already judged it, and judging it again doubled its reads.
    """
    allowed = Counter(_comparable_record(record) for record in expected)
    required = Counter(_comparable_record(record) for record in blocking)
    readings = (Counter(_comparable_record(record) for record in parse) for parse in _tracker_record_parses(block))
    return any(required <= reading < allowed for reading in readings)


def _omits_only_advisory(row: dict[str, object], *, number: int, spec: _TrackerAcceptance,
                         blocking: tuple[str, ...]) -> bool:
    """The body records this head's single Source SHA and covers every blocking finding."""
    body = str(row.get("body") or "")
    shas = _TRACKING_ISSUE_SOURCE_SHA_RE.findall(body)
    if len(shas) != 1 or not _bounded_sha_matches(shas[0], spec.current_head):
        return False
    block = restamped_findings_block(body, current_head=spec.current_head, issue_number=number)
    if block is None:
        block = _tracker_findings_block(body, issue_number=number)
    return block is not None and _records_cover_blocking(block, spec.expected_finding_records, blocking)


def _reviewed_closed_tracker(
    run_gh: GhRunner, spec: _TrackerAcceptance, *, candidates: _TrackerCandidates, blocking: tuple[str, ...]
) -> tuple[int, str] | None:
    """The lowest CLOSED tracker whose live body omits only LOW records and whose closure is proven."""
    # Identity from the discovered snapshots keeps the re-reads to the few trackers that record this head; one issue
    # may have several snapshots (hstack#6760 review), and any of them that matches earns the live re-read.
    provisional = {
        n for row in candidates.rows if (n := _tracker_row_identity(row)) is not None
        and _omits_only_advisory(row, number=n, spec=spec, blocking=blocking)
    }
    for number in sorted(provisional):
        live = _reread_issue_row(run_gh, repo=spec.repo, number=number)
        if _tracker_row_identity(live) != number or not _omits_only_advisory(
            live, number=number, spec=spec, blocking=blocking
        ):
            _log(
                f"issue #{number} matched this head on the discovered snapshot but its live re-read no longer "
                f"records it with every blocking finding. It does not suppress recovery for {spec.current_head[:12]}"
            )
            continue
        if _tracker_live_state(live, number=number) != "CLOSED":
            continue
        rejection = _undischarged_closed_rejection(run_gh, "CLOSED", spec=spec, number=number)
        if rejection is None:
            return number, "CLOSED"
        rejection.log(current_head=spec.current_head)
    return None


def existing_or_reviewed_closed(
    run_gh: GhRunner,
    *,
    repo: str,
    title: str,
    current_head: str,
    expected_finding_records: tuple[str, ...],
    current_review_published_at: str,
    verdict_body: str,
    sections: tuple[str, ...],
) -> tuple[int, str] | None:
    """The tracker for this head: an exact-record one, else a reviewed CLOSED one omitting only LOW records.

    ONE discovery snapshot serves both passes, and a saturated label window is refused only when both miss,
    as in ``_existing_tracking_issue_any_state``.
    """
    spec = _TrackerAcceptance(
        repo=repo, current_head=current_head, expected_finding_records=expected_finding_records,
        current_review_published_at=current_review_published_at,
    )
    candidates = _tracker_candidate_rows(run_gh, repo=repo, title=title, current_head=current_head)
    found = _first_live_confirmed_tracker(run_gh, candidates, spec)
    blocking_sections = tuple(section for section in sections if section != _ADVISORY)
    if found is None and blocking_sections and blocking_sections != sections:
        blocking = _validated_finding_records(verdict_body, blocking_sections)
        found = _reviewed_closed_tracker(run_gh, spec, candidates=candidates, blocking=blocking)
    if found is None and candidates.saturated_queries:
        _refuse_saturated_label_page(
            candidates.saturated_queries[0], repo=repo, current_head=current_head,
            limit=_seam()._TRACKER_LABEL_SCAN_LIMIT,
        )
    return found
