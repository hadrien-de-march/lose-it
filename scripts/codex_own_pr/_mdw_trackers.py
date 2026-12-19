"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import importlib
import json
from collections import Counter
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING

from disposition_evidence import DispositionError, merged_disposition

from codex_own_pr._daemon_orchestrate_defer import (
    DEFERRED_MEDIUM_LABEL,
    OrchestrateDeferError,
)
from codex_own_pr._mdw_candidates import (
    _refuse_saturated_label_page,
    _reread_issue_row,
    _tracker_candidate_rows,
    _tracker_head_mismatch,
    _tracker_live_state,
    _tracker_row_identity,
    _TrackerAcceptance,
    _TrackerCandidates,
)
from codex_own_pr._mdw_closing import (
    _closed_tracker_has_merged_fix,
)
from codex_own_pr._mdw_config import (
    _AUTOMATED_LEADING_SEVERITY_RE,
    _AUTOMATED_REVIEW_HEADER_RE,
    _AUTOMATED_REVIEWED_SHA_RE,
    _AUTOMATED_VERDICT_RE,
    _CANONICAL_REVIEW_SHA_RE,
    _CANONICAL_SEVERITY_HEADER_RE,
    _TRUSTED_AGENT_REVIEW_LOGINS,
    GhRunner,
    _log,
)

if TYPE_CHECKING:
    pass


def _seam() -> ModuleType:
    """``codex_own_pr.medium_defer_watchdog``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.medium_defer_watchdog")


def _provisional_tracker(
    row: dict[str, object], spec: _TrackerAcceptance
) -> int | None:
    """The issue number if this row is worth re-reading live, else ``None``.

    IDENTITY only — label, Source SHA, finding records — which is what makes a
    row THIS head's tracker. No gh call, so it is affordable across a full
    repo-wide label page.

    Nothing about whether that tracker still DISCHARGES the deferral is decided
    here. The closure judgement used to run in this pass, and it rejected a
    differently-titled, abbreviated-SHA tracker that discovery had cached as
    CLOSED and that was REOPENED during the sweep: neither text query returns
    such a row, so the rejection removed the only candidate, the live re-read
    that would have seen it OPEN never happened, and the watchdog filed a
    duplicate beside it (hstack#1517 review round 24 HIGH).
    """
    number = _tracker_row_identity(row)
    if number is None:
        return None
    if _tracker_head_mismatch(row=row, number=number, spec=spec) is not None:
        return None
    return number


@dataclass(frozen=True)
class _TrackerRejection:
    """Why a provisionally-matched tracker did not survive its live re-read.

    Carried out of ``_accepted_tracker`` instead of folded into ``None`` so the
    caller can LOG the discard. The rejection is correct in every case — a
    tracker whose live body no longer records this head, or which was closed by
    hand without a merged fix or reviewed disposition does not discharge the deferral —
    but discarding it silently left the operator with a filed duplicate and no
    trace of the tracker it was filed beside (hstack#1526).
    """

    number: int
    reason: str

    def log(self, *, current_head: str) -> None:
        """Report the discard, so a duplicate filed afterwards has provenance."""
        _log(
            f"issue #{self.number} matched this head on the discovered snapshot "
            f"but its live re-read rejected it: {self.reason}. It does not "
            f"suppress recovery for {current_head[:12]}"
        )


def _accepted_tracker(
    run_gh: GhRunner,
    row: dict[str, object],
    spec: _TrackerAcceptance,
    *,
    number: int,
) -> tuple[int, str] | _TrackerRejection:
    """``(number, state)`` if this LIVE row IS the tracker for the head.

    Called ONLY on a row just returned by ``_reread_issue_row``. It re-applies
    the identity judgement against the fresh body, reads the live state (a state
    this path cannot read is a refusal, not a non-match — ``_tracker_live_state``)
    and adds the one remaining rule: a CLOSED tracker needs a merged fix PR or a reviewed disposition.

    ``number`` is the issue the re-read ASKED for, so a rejection can name it
    even when the live row is the one that stopped identifying as a tracker.
    """
    if _tracker_row_identity(row) != number:
        return _TrackerRejection(
            number,
            "the live row no longer identifies as a tracker (its number or its "
            f"{DEFERRED_MEDIUM_LABEL}/codex:fix label changed since discovery)",
        )
    mismatch = _tracker_head_mismatch(row=row, number=number, spec=spec)
    if mismatch is not None:
        return _TrackerRejection(number, mismatch)
    state = _tracker_live_state(row, number=number)
    undischarged = _undischarged_closed_rejection(run_gh, state, spec=spec, number=number)
    if undischarged is not None:
        return undischarged
    return number, state


def _undischarged_closed_rejection(
    run_gh: GhRunner, state: str, *, spec: _TrackerAcceptance, number: int
) -> _TrackerRejection | None:
    """A rejection when ``state`` is CLOSED with no merged closing fix PR."""
    if state != "CLOSED" or _closed_tracker_has_merged_fix(
        run_gh,
        repo=spec.repo,
        issue_number=number,
        current_review_published_at=spec.current_review_published_at,
    ):
        return None
    try:
        if merged_disposition(run_gh, spec.repo, number, after=spec.current_review_published_at):
            return None
    except DispositionError as exc:
        raise OrchestrateDeferError(str(exc)) from exc
    return _TrackerRejection(
        number,
        "it is CLOSED and GitHub links no merged closing fix PR newer than "
        "the current-head verdict (neither through the PR-reference "
        "connection nor through the closing commit), and no reviewed disposition "
        "covers its current text, so the deferral is "
        "not discharged",
    )


def _existing_tracking_issue_any_state(
    run_gh: GhRunner,
    *,
    repo: str,
    title: str,
    current_head: str,
    expected_finding_records: tuple[str, ...],
    current_review_published_at: str,
) -> tuple[int, str] | None:
    """Return the lowest-numbered valid tracker for the current head.

    A colliding OPEN or CLOSED issue suppresses recovery only when it carries
    the ``deferred-medium`` label, the exact current Source SHA, and the same
    complete finding records as the authoritative verdict. A CLOSED tracker
    additionally requires a GitHub-linked merged closing PR or reviewed disposition. This is the same
    durable intake contract a newly created tracker records.

    Identity is deliberately NOT the title (hstack#1516). Title is the one
    field that varies between producers — a hand-filed tracker reads
    ``Deferred MEDIUM from #738: <summary>`` where this watchdog would write
    ``Deferred MEDIUM findings from #738`` — so gating on it made every
    differently-worded tracker invisible and the watchdog self-recovered a
    duplicate beside it. Observed on five parents in one consumer inside a day.
    The Source SHA already identifies the parent head uniquely, which is why
    dropping the title gate does not widen what can match.

    The STATE is returned (not just the number) so the caller can RETRY a
    failed ``a follow-up PR`` dispatch for an OPEN tracker on a later sweep —
    without it, an issue whose initial dispatch failed would be seen as
    "already tracked" forever and never get a real-fix run.

    Two passes, because DISCOVERY and ACCEPTANCE have different freshness needs
    (hstack#1517 review HIGH). Discovery may answer from the cached repo-wide
    label pages, so it judges IDENTITY only — label, Source SHA, finding records
    — and every state-dependent and closure-dependent judgement waits for the
    live re-read of the ONE issue about to be acted on. A row snapshotted
    ``OPEN`` and closed since is therefore judged as the CLOSED issue it now is
    and, lacking a merged closing PR, stops suppressing the recovery it used to
    suppress; a row snapshotted ``CLOSED`` and REOPENED since still reaches that
    re-read, where it is accepted (hstack#1517 review round 24 HIGH — judging
    closure on the snapshot dropped such a row before the re-read could correct
    it, and for a differently-titled, abbreviated-SHA tracker the cached label
    page is the only thing that returns it at all).

    A saturated label window is refused only once every candidate has been
    judged and none was valid: while a valid tracker is in hand no duplicate can
    be filed, so there is nothing for the unseen remainder of the page to change.
    """

    spec = _TrackerAcceptance(
        repo=repo,
        current_head=current_head,
        expected_finding_records=expected_finding_records,
        current_review_published_at=current_review_published_at,
    )
    candidates = _tracker_candidate_rows(
        run_gh, repo=repo, title=title, current_head=current_head
    )
    confirmed = _first_live_confirmed_tracker(run_gh, candidates, spec)
    if confirmed is not None:
        return confirmed
    if candidates.saturated_queries:
        _refuse_saturated_label_page(
            candidates.saturated_queries[0],
            repo=repo,
            current_head=current_head,
            limit=_seam()._TRACKER_LABEL_SCAN_LIMIT,
        )
    return None


def _first_live_confirmed_tracker(
    run_gh: GhRunner, candidates: _TrackerCandidates, spec: _TrackerAcceptance
) -> tuple[int, str] | None:
    """Judge identity on the (possibly cached) rows, then accept on a live re-read, lowest number first."""
    provisional: set[int] = set()
    for row in candidates.rows:
        number = _provisional_tracker(row, spec)
        if number is not None:
            provisional.add(number)
    for number in sorted(provisional):
        live = _reread_issue_row(run_gh, repo=spec.repo, number=number)
        confirmed = _accepted_tracker(run_gh, live, spec, number=number)
        if not isinstance(confirmed, _TrackerRejection):
            return confirmed
        confirmed.log(current_head=spec.current_head)
    return None


def _trusted_review_rows_args(*, pr_number: int, repo: str) -> list[str]:
    """``gh pr view`` argv listing every trusted-bot verdict publication (comments AND reviews)."""
    trusted_actor_filter = " or ".join(
        f".author.login == {json.dumps(login)}"
        for login in _TRUSTED_AGENT_REVIEW_LOGINS
    )
    return [
        "pr", "view", str(pr_number), "--repo", repo,
        "--json", "comments,reviews",
        "--jq",
        '[((.comments // [])[] | '
        '{author: .author, body: .body, '
        'orderedAt: .createdAt, '
        'publishedAt: (.updatedAt // .createdAt)}), '
        '((.reviews // [])[] | '
        '{author: .author, body: .body, orderedAt: .submittedAt, '
        'publishedAt: .submittedAt})] '
        '| map('
        # Trust only the agent-review bot, mirroring the authoritative gate
        # guarded-gh-pr-merge.sh (AGENT_REVIEW_BOT_LOGINS); both objects
        # expose the author as .author.login (hstack#1241).
        f"select({trusted_actor_filter}) "
        '| select(.body | test("^(## Agent Review|Automated [A-Za-z0-9_-]+/[A-Za-z0-9_-]+ review for #[0-9]+)")))',
    ]


def _normalize_supported_review_body(
    body: str, *, current_head: str, pr_number: int
) -> str:
    """Normalize canonical and QTP verdicts into the shared section format."""
    stripped = body.lstrip()
    if stripped.startswith("## Agent Review"):
        return _validated_canonical_review(body, current_head=current_head, pr_number=pr_number)
    if not _AUTOMATED_REVIEW_HEADER_RE.match(stripped):
        return ""

    if not _automated_review_names_head(body, current_head):
        return ""

    verdict_match = _AUTOMATED_VERDICT_RE.search(body)
    if verdict_match is None:
        raise OrchestrateDeferError(
            f"PR #{pr_number} head {current_head[:8]} has a trusted Automated "
            "agent/engine review with no parseable `Verdict: **PASS|FAIL**` "
            "field; refusing to invent a verdict"
        )
    verdict = verdict_match.group(1)
    findings = _automated_review_findings(body, current_head=current_head, pr_number=pr_number)
    if verdict == "FAIL" and not any(findings.values()):
        raise OrchestrateDeferError(
            f"PR #{pr_number} head {current_head[:8]} has a trusted Automated "
            "agent/engine FAIL verdict with no structured severity findings; "
            "refusing to normalize a truncated review publication"
        )
    return _render_normalized_review(verdict, current_head, findings)


def _automated_review_names_head(body: str, current_head: str) -> bool:
    sha_match = _AUTOMATED_REVIEWED_SHA_RE.search(body)
    reviewed_sha = sha_match.group(1).lower() if sha_match else ""
    head_lower = current_head.lower()
    return bool(reviewed_sha and head_lower) and (
        head_lower.startswith(reviewed_sha) or reviewed_sha.startswith(head_lower)
    )


def _validated_canonical_review(body: str, *, current_head: str, pr_number: int) -> str:
    """A canonical ``## Agent Review`` body for exactly ``current_head``, or ``""``; refuses ambiguous ones."""
    sha_matches = _CANONICAL_REVIEW_SHA_RE.findall(body)
    unique_sha_matches = sorted({sha.lower() for sha in sha_matches})
    if len(unique_sha_matches) > 1:
        raise OrchestrateDeferError(
            f"PR #{pr_number} head {current_head[:12]} has conflicting "
            "**SHA:** fields: " + ", ".join(unique_sha_matches)
        )
    if len(sha_matches) > 1:
        raise OrchestrateDeferError(
            f"PR #{pr_number} head {current_head[:12]} has duplicate "
            f"**SHA:** fields for {unique_sha_matches[0]}"
        )
    if not (
        len(sha_matches) == 1
        and sha_matches[0].lower() == current_head.lower()
    ):
        return ""
    _require_canonical_severity_headers(body, current_head=current_head, pr_number=pr_number)
    return body


def _require_canonical_severity_headers(body: str, *, current_head: str, pr_number: int) -> None:
    severity_counts = Counter(match["severity"] for match in _CANONICAL_SEVERITY_HEADER_RE.finditer(body))
    required_severities = {"DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW"}
    missing_severities = sorted(required_severities - severity_counts.keys())
    duplicate_severities = sorted(
        severity for severity, count in severity_counts.items() if count > 1
    )
    if missing_severities or duplicate_severities:
        problems: list[str] = []
        if missing_severities:
            problems.append("missing " + ", ".join(missing_severities))
        if duplicate_severities:
            problems.append("duplicate " + ", ".join(duplicate_severities))
        raise OrchestrateDeferError(
            f"PR #{pr_number} head {current_head[:8]} has malformed canonical "
            f"severity headers ({'; '.join(problems)}); refusing to classify "
            "an incomplete or ambiguous Agent Review verdict"
        )


def _automated_review_findings(body: str, *, current_head: str, pr_number: int) -> dict[str, list[str]]:
    findings: dict[str, list[str]] = {
        severity: [] for severity in ("DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW")
    }
    for raw_line in body.splitlines():
        tagged = _AUTOMATED_LEADING_SEVERITY_RE.match(raw_line)
        if tagged is None:
            continue
        severity = tagged.group(1).upper().replace(" ", "_")
        finding = tagged.group(2).strip()
        if not finding:
            raise OrchestrateDeferError(
                f"PR #{pr_number} head {current_head[:8]} has an empty structured "
                f"QTP {severity} finding; refusing to normalize a truncated "
                "review publication"
            )
        if finding and not finding.startswith("-"):
            finding = f"- {finding}"
        if finding:
            findings[severity].append(finding)
    return findings


def _render_normalized_review(verdict: str, current_head: str, findings: dict[str, list[str]]) -> str:
    lines = [f"## Agent Review — {verdict}", f"**SHA:** `{current_head}`", ""]
    for severity in ("DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW"):
        section_findings = findings[severity]
        lines.append(f"### {severity} ({len(section_findings)})")
        lines.extend(section_findings or ["_None._"])
        lines.append("")
    return "\n".join(lines)
