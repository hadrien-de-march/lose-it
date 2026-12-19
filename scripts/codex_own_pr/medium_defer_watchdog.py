"""Post-merge MEDIUM-deferral watchdog.

Catches the gate-BYPASS failure mode: a PR merged via a path that skips the
script merge gate (the GitHub web UI, ``gh pr merge --admin``, the REST API,
or any manual merge) whose latest agent-review verdict required a Rule-3
MEDIUM deferral that never produced a valid ``deferred-medium`` tracking issue — an
audit comment may exist even though its issue was deleted or has invalid
owner/label/source-SHA metadata — so ``a follow-up PR`` never fixed the finding.

Why a *post-merge* watchdog (and not a stronger pre-merge gate):
``guarded-gh-pr-merge.sh`` ALREADY refuses to merge a PR whose current-head
verdict has ``HIGH=0`` + ``MEDIUM>=1`` without a verified deferral cross-link
(its hstack#1104 currency/owner/deferred-medium-label checks). But fleet repos have
NO GitHub branch protection, so a UI/admin/manual merge bypasses that gate
entirely and no pre-merge check can observe it. This watchdog is the
post-merge tripwire — the exact pattern ``draft-watchdog.yml`` uses for the
analogous draft-bypass problem (CLAUDE.md "Git Workflow").

Motivating incident: lose-it#3844 — Agent Review FAIL with one
MEDIUM, the handler narrated a deferral but executed none of Rule 3, the
parent merged via the UI, and the MEDIUM was dropped (the buggy guard stayed
on ``main`` with no tracking issue and no real-fix PR).

On a merged PR the watchdog reuses the canonical codex-daemon deferral
producer — ``detect_orchestration_mode`` (the Rule-2/3 decision matrix),
``_MODE_SPECS``, ``_findings_blocks``, and the shared issue/comment body
builders — to FILE the ``deferred-medium`` tracking issue the merge should have
produced (recording the resolvable daemon owner as a courtesy pointer when one
resolves). Medium-defer is codex-free (2026-07-21): there is no auto-fixer to
dispatch — the OPEN ``deferred-medium`` issue is the whole durable artifact, and
the finding is later resolved by a normal follow-up PR off post-merge ``main``
(the A1b parent-own-code flow: merge parent first, then fix off ``main``).

The watchdog does NOT merge anything — the parent is already merged. It only
reconciles. Scope is deliberately the *recoverable* deferral cases
``detect_orchestration_mode`` returns (``medium-only`` when the consumer's
pre-merge-base ``review.medium_blocks_merge`` policy made deferral mandatory; the
``ultramerge``-gated HIGH/mixed modes when the label is present). A PR merged
with an unaddressed HIGH and NO ``ultramerge`` label is a *wrongful merge*
(CLAUDE.md Rule 7) with a different remediation (revert/escalate, not file a
fix issue), so ``detect_orchestration_mode`` returns ``None`` for it and this
watchdog leaves it alone by design.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

# Re-exported: these names lived here before the size-cap split (#1489); callers import them from here.
# Kept for callers that read these names off this module (#1489).
from codex_own_pr._daemon_orchestrate_defer import OrchestrateDeferError as OrchestrateDeferError
from codex_own_pr._mdw_candidates import _refuse_two_source_shas as _refuse_two_source_shas
from codex_own_pr._mdw_candidates import _reread_issue_row as _reread_issue_row
from codex_own_pr._mdw_candidates import _tracker_live_state as _tracker_live_state
from codex_own_pr._mdw_cli import _build_parser as _build_parser
from codex_own_pr._mdw_cli import main as main
from codex_own_pr._mdw_closing import _bare_bullet_findings_block as _bare_bullet_findings_block
from codex_own_pr._mdw_closing import _hand_filed_findings_block as _hand_filed_findings_block
from codex_own_pr._mdw_config import _ATX_HEADING_RE as _ATX_HEADING_RE
from codex_own_pr._mdw_config import _AUTOMATED_REVIEW_HEADER_RE as _AUTOMATED_REVIEW_HEADER_RE
from codex_own_pr._mdw_config import _FINDING_RECORD_RE as _FINDING_RECORD_RE
from codex_own_pr._mdw_config import _LABEL_SCAN_CACHE as _LABEL_SCAN_CACHE
from codex_own_pr._mdw_config import _TRACKER_LABEL_SCAN_LIMIT as _TRACKER_LABEL_SCAN_LIMIT
from codex_own_pr._mdw_config import _TRACKER_SEARCH_LIMIT as _TRACKER_SEARCH_LIMIT
from codex_own_pr._mdw_config import _TRACKER_SEVERITY_HEADING_LEVEL as _TRACKER_SEVERITY_HEADING_LEVEL
from codex_own_pr._mdw_config import _TRACKER_SEVERITY_HEADING_RE as _TRACKER_SEVERITY_HEADING_RE
from codex_own_pr._mdw_config import _TRACKING_FINDINGS_HEADING_LEVEL as _TRACKING_FINDINGS_HEADING_LEVEL
from codex_own_pr._mdw_config import _TRACKING_FINDINGS_HEADING_RE as _TRACKING_FINDINGS_HEADING_RE
from codex_own_pr._mdw_config import _TRUSTED_AGENT_REVIEW_LOGINS as _TRUSTED_AGENT_REVIEW_LOGINS
from codex_own_pr._mdw_config import GhRunner as GhRunner
from codex_own_pr._mdw_config import WatchdogResult as WatchdogResult
from codex_own_pr._mdw_config import _default_run_gh as _default_run_gh
from codex_own_pr._mdw_config import _fence_mask as _fence_mask
from codex_own_pr._mdw_config import _gh_json as _gh_json
from codex_own_pr._mdw_config import _LabelScanPage as _LabelScanPage
from codex_own_pr._mdw_config import _log as _log
from codex_own_pr._mdw_config import reset_label_scan_cache as reset_label_scan_cache
from codex_own_pr._mdw_policy import _citation_count as _citation_count
from codex_own_pr._mdw_policy import _finding_records as _finding_records
from codex_own_pr._mdw_policy import _markdown_sections as _markdown_sections
from codex_own_pr._mdw_policy import _medium_policy_from_config as _medium_policy_from_config
from codex_own_pr._mdw_policy import _tracker_record_parses as _tracker_record_parses
from codex_own_pr._mdw_records import _REJECTION_RECORD_CHARS as _REJECTION_RECORD_CHARS
from codex_own_pr._mdw_records import _premerge_base_sha as _premerge_base_sha
from codex_own_pr._mdw_records import _records_mismatch_reason as _records_mismatch_reason
from codex_own_pr._mdw_records import _resolve_repo as _resolve_repo
from codex_own_pr._mdw_records import _tracker_records_match_expected as _tracker_records_match_expected
from codex_own_pr._mdw_records import _validated_finding_records as _validated_finding_records
from codex_own_pr._mdw_recover import _fetch_open_pr as _fetch_open_pr
from codex_own_pr._mdw_recover import _recent_merged_prs as _recent_merged_prs
from codex_own_pr._mdw_recover import recover_dropped_defer as recover_dropped_defer
from codex_own_pr._mdw_reviews import _create_tracking_issue as _create_tracking_issue
from codex_own_pr._mdw_reviews import _ensure_deferred_medium_label as _ensure_deferred_medium_label
from codex_own_pr._mdw_reviews import _latest_review_body as _latest_review_body
from codex_own_pr._mdw_reviews import _post_defer_comment as _post_defer_comment
from codex_own_pr._mdw_reviews import _record_created_tracker as _record_created_tracker
from codex_own_pr._mdw_trackers import _accepted_tracker as _accepted_tracker
from codex_own_pr._mdw_trackers import _existing_tracking_issue_any_state as _existing_tracking_issue_any_state
from codex_own_pr._mdw_trackers import _normalize_supported_review_body as _normalize_supported_review_body
from codex_own_pr._mdw_trackers import _TrackerRejection as _TrackerRejection

if __name__ == "__main__":
    raise SystemExit(main())
