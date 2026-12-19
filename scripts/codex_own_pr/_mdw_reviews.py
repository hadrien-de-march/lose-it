"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from codex_own_pr._daemon_orchestrate_defer import (
    DEFERRED_MEDIUM_LABEL,
    OrchestrateDeferError,
    _bounded_sha_matches,
    build_defer_comment_body,
)
from codex_own_pr._mdw_config import (
    _AUTOMATED_REVIEW_HEADER_RE,
    _AUTOMATED_REVIEWED_SHA_RE,
    _CANONICAL_REVIEW_SHA_RE,
    _LABEL_SCAN_CACHE,
    _WATCHDOG_DEFERRER_PHRASE,
    GhRunner,
    WatchdogResult,
    _gh_json,
    _LabelScanPage,
)
from codex_own_pr._mdw_trackers import (
    _normalize_supported_review_body,
    _trusted_review_rows_args,
)
from codex_own_pr.deferral_tracker_key import (
    TrackerResolution,
    create_tracker_issue,
    ensure_tracker_label,
    lookup_or_create_tracker,
)

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_modes import _ModeSpec


def _latest_review_body(
    run_gh: GhRunner, *, pr_number: int, repo: str, current_head: str
) -> tuple[str, str]:
    """Newest trusted verdict and its effective content-publication time.

    Agent Review may publish through either ``gh pr comment`` (an issue
    comment) or ``gh pr review --comment`` (a pull-request review). GitHub
    exposes those through separate connections, so querying only ``comments``
    silently misses the latter. Creation/submission time orders publications;
    a later comment edit changes fixer currency but must not reorder an older
    verdict ahead of a newer review run.
    """

    rows = _gh_json(run_gh, _trusted_review_rows_args(pr_number=pr_number, repo=repo))
    candidates = _head_review_candidates(rows, current_head=current_head)
    _ordered_at, _index, body, published_at = max(
        candidates, default=("", -1, "", "")
    )
    if not body:
        return "", ""
    return (
        _normalize_supported_review_body(
            body, current_head=current_head, pr_number=pr_number
        ),
        published_at,
    )


def _head_review_candidates(rows: object, *, current_head: str) -> list[tuple[str, int, str, str]]:
    """``(orderedAt, index, body, publishedAt)`` for each published row that targets ``current_head``."""
    candidates: list[tuple[str, int, str, str]] = []
    for index, row in enumerate(rows if isinstance(rows, list) else []):
        if not isinstance(row, dict):
            continue
        ordered_at = str(row.get("orderedAt") or "").strip()
        published_at = str(row.get("publishedAt") or "").strip()
        if not ordered_at or not published_at:
            # A PR review without submittedAt is still pending/unpublished.
            # The merge gate and own-PR classifier exclude it, so the watchdog
            # must not manufacture a deferred tracker from that weaker shape.
            continue
        body = str(row.get("body") or "")
        if not _review_body_targets_head(body, current_head=current_head):
            continue
        candidates.append((ordered_at, index, body, published_at))
    return candidates


def _review_body_targets_head(body: str, *, current_head: str) -> bool:
    """Cheap, non-raising head filter used before strict latest-row parsing."""

    stripped = body.lstrip()
    if stripped.startswith("## Agent Review"):
        return any(
            sha.lower() == current_head.lower()
            for sha in _CANONICAL_REVIEW_SHA_RE.findall(body)
        )
    if not _AUTOMATED_REVIEW_HEADER_RE.match(stripped):
        return False
    sha_match = _AUTOMATED_REVIEWED_SHA_RE.search(body)
    return bool(
        sha_match
        and _bounded_sha_matches(sha_match.group(1), current_head)
    )


def _trusted_orchestration_snapshot(verdict_body: str) -> list[dict[str, str]]:
    """Return only the authoritative verdict for finding classification.

    A defer comment is audit prose, not durable idempotency proof: its issue may
    have been deleted or may carry the wrong label, owner, or source SHA. The
    later ``_existing_tracking_issue_any_state`` lookup is the sole authority
    for deciding whether a deferral was captured.
    """
    return [{"body": verdict_body, "createdAt": ""}]


def _ensure_deferred_medium_label(run_gh: GhRunner, *, repo: str) -> None:
    """Idempotently provision the ``deferred-medium`` label before issue creation.

    Label-migration safety (hstack#1480): a consumer provisioned under the old
    ``codex:fix`` contract lacks ``deferred-medium``, so the watchdog's FIRST
    recovery would fail at ``gh issue create --label deferred-medium``. ``gh label
    create`` exits non-zero both when the label already exists (benign) and on an
    operational failure; distinguish via stderr so a real failure surfaces rather
    than being masked by the downstream create failure. Mirrors
    ``_daemon_orchestrate_defer._ensure_deferred_medium_label`` but routes through
    the watchdog's injectable ``run_gh``. The body lives in
    ``deferral_tracker_key`` so the agent's CLI provisions it identically.
    """
    ensure_tracker_label(run_gh, repo=repo)


def _create_tracking_issue(
    run_gh: GhRunner, *, repo: str, title: str, body: str
) -> int:
    number = create_tracker_issue(run_gh, repo=repo, title=title, body=body)
    # The new tracker is APPENDED to every cached label page for this repo, not
    # cleared from it.
    #
    # Why it must be recorded at all: the cache was justified on the argument that
    # within-sweep staleness could not bite, because a tracker filed for PR A
    # named A in its designated line and so could never be read as PR B's. Option
    # B DELETED that parent check, which falsified the argument — identity is now
    # label + SHA + findings, so a tracker filed mid-sweep CAN match another swept
    # PR, and a page cached before it was filed hides it. GitHub's search index
    # also lags, so the title and SHA queries may miss it too, leaving the label
    # scan as the only path that could have seen it.
    #
    # Why appended rather than cleared: clearing re-paginated both repo-wide
    # enumerations after EVERY recovery, so a sweep that recovers many PRs pays
    # the ~1000 requests the cache exists to avoid (hstack#1517 review). The row
    # is built from what was just written, which is exactly what a re-read would
    # return for it, so the page stays a faithful view without another request.
    _record_created_tracker(
        repo=repo, number=number, title=title, body=body
    )
    return number


def _record_created_tracker(
    *, repo: str, number: int, title: str, body: str
) -> None:
    """Add a just-filed tracker to every cached label page for ``repo``.

    Only pages whose LABEL the new issue actually carries are touched — it is
    created with ``DEFERRED_MEDIUM_LABEL`` and no other, so a cached
    ``codex:fix`` page must not gain a row it would not return.

    The page's ``saturated`` state is carried over untouched: it describes what
    the FETCH saw, and a row this process appended says nothing about whether
    GitHub filled the window (hstack#1517 review HIGH).
    """
    row: dict[str, object] = {
        "number": number,
        "state": "OPEN",
        "title": title,
        "labels": [{"name": DEFERRED_MEDIUM_LABEL}],
        "body": body,
    }
    for key in list(_LABEL_SCAN_CACHE):
        cached_repo, query = key
        if cached_repo != repo:
            continue
        if DEFERRED_MEDIUM_LABEL not in query:
            continue
        page = _LABEL_SCAN_CACHE[key]
        _LABEL_SCAN_CACHE[key] = _LabelScanPage(
            rows=[*page.rows, row], saturated=page.saturated
        )


def _reused_title_tracker_result(
    run_gh: GhRunner,
    *,
    repo: str,
    pr_number: int,
    reused: TrackerResolution,
    current_head: str,
    issue_body: str,
) -> WatchdogResult:
    """Report an exact-title reuse, with this head's findings recorded on it.

    Reached only when the identity pass above did NOT accept the issue: its
    body does not prove this head's findings (unparseable shape, an earlier
    head, different findings). Reusing it by title ends the duplicate, and the
    canonical body is added as a comment -- never over the author's text -- so
    the merged head's findings are still recorded verbatim. That keeps the
    anti-forgery property the identity pass exists for: a tracker's own prose
    can stop a SECOND ISSUE, never the record of the verdict's findings.
    """
    posted = _record_head_on_reused_tracker(
        run_gh, repo=repo, reused=reused, current_head=current_head, issue_body=issue_body
    )
    detail = (
        f"OPEN tracking issue #{reused.number} already carries the exact title "
        f"for PR #{pr_number} -- reused it instead of filing a duplicate"
        + (f"; recorded head {current_head[:12]}'s findings on it" if posted else "")
    )
    return WatchdogResult(pr_number, "already-tracked", detail, tracking_issue=reused.number)


def _record_head_on_reused_tracker(
    run_gh: GhRunner,
    *,
    repo: str,
    reused: TrackerResolution,
    current_head: str,
    issue_body: str,
) -> bool:
    """Comment ``issue_body`` onto ``reused`` unless that exact comment is already there.

    Exact equality, not a marker line: a comment that merely QUOTES this head's
    Source SHA must not stand in for the findings (the same reason defer-comment
    prose cannot suppress recovery). Equality is also what makes a re-sweep a
    no-op.
    """
    note = (
        "The post-merge MEDIUM-deferral watchdog reused this tracker by its exact "
        "title (hstack#1691); its body does not record the verdict's findings for "
        f"merged head `{current_head}`, so they are recorded here.\n\n{issue_body}"
    )
    view = _gh_json(
        run_gh, ["issue", "view", str(reused.number), "--repo", repo, "--json", "comments"]
    )
    comments = view.get("comments") if isinstance(view, dict) else None
    if not isinstance(comments, list):
        raise OrchestrateDeferError(
            f"gh issue view #{reused.number} in {repo} returned no comments list "
            f"({view!r:.120}); refusing to guess whether head {current_head[:12]} "
            "is already recorded on it"
        )
    if any(isinstance(c, dict) and str(c.get("body") or "").strip() == note.strip() for c in comments):
        return False
    run_gh(["issue", "comment", str(reused.number), "--repo", repo, "--body", note])
    return True


def _post_defer_comment(
    run_gh: GhRunner, *, repo: str, pr_number: int, body: str
) -> None:
    out = run_gh(["pr", "comment", str(pr_number), "--repo", repo, "--body", body])
    if "github.com" not in out:
        raise OrchestrateDeferError(
            f"defer audit comment on PR #{pr_number} appears to have failed: "
            f"gh output did not contain a comment URL: {out[:200]!r}"
        )


def _no_trusted_verdict_result(pr_number: int, current_head: str) -> WatchdogResult:
    return WatchdogResult(
        pr_number, "skipped",
        f"no trusted ## Agent Review verdict or Automated agent/engine verdict found for merged head "
        f"{current_head[:8]} — cannot classify or extract findings",
    )


def _merged_pr_payload(run_gh: GhRunner, *, pr_number: int, repo: str) -> dict[str, object]:
    pr = _gh_json(
        run_gh,
        [
            "pr", "view", str(pr_number), "--repo", repo,
            "--json",
            "state,headRefOid,title,headRefName,url,labels,comments,reviews,mergeCommit",
        ],
    )
    if not isinstance(pr, dict):
        raise OrchestrateDeferError(
            f"unexpected gh pr view payload for PR #{pr_number}: {pr!r:.120}"
        )
    return pr


def _already_tracked_result(pr_number: int, existing: tuple[int, str], issue_title: str) -> WatchdogResult:
    existing_number, existing_state = existing
        # An existing same-title tracker (OPEN or CLOSED) means the deferral is
        # already captured. Medium-defer is codex-free (2026-07-21): there is no
        # auto-fixer to (re-)dispatch — the OPEN tracker is the durable artifact
        # and the finding is resolved by a normal follow-up PR at the owner's
        # discretion. So a same-title match is simply idempotent: no duplicate,
        # nothing to dispatch.
    detail = (
        f"tracking issue #{existing_number} ({existing_state}) already "
        f"exists for {issue_title!r} — deferral already captured; no "
        "duplicate filed"
    )
    return WatchdogResult(
        pr_number, "already-tracked", detail,
        tracking_issue=existing_number,
    )


def _file_tracker_and_cross_link(
    run_gh: GhRunner, *, repo: str, pr_number: int, spec: _ModeSpec, issue_title: str, issue_body: str,
    current_head: str, findings_block: str,
) -> WatchdogResult:
    # The SHARED key (hstack#1691): an OPEN issue under the exact title Rule 3.1
    # prescribes is the tracker, whoever filed it and however its body is
    # shaped. The identity pass above reads the BODY, and the agent's tracker
    # can be one it does not parse -- TravelVibeManager #208 carried the
    # verdict's own "### MEDIUM (1)" heading, and the watchdog filed #209 beside
    # it two minutes later. The agent's CLI calls this same function, so the
    # second producer reuses the first one's tracker in either order.
    resolution = lookup_or_create_tracker(
        run_gh, repo=repo, title=issue_title,
        create=lambda: _create_tracking_issue(
            run_gh, repo=repo, title=issue_title, body=issue_body
        ),
    )
    if not resolution.created:
        return _reused_title_tracker_result(
            run_gh, repo=repo, pr_number=pr_number, reused=resolution,
            current_head=current_head, issue_body=issue_body,
        )
    issue_number = resolution.number
    defer_body = build_defer_comment_body(
        spec=spec, issue_number=issue_number, current_head=current_head, findings_block=findings_block,
        deferrer_phrase=_WATCHDOG_DEFERRER_PHRASE,
    )
    _post_defer_comment(run_gh, repo=repo, pr_number=pr_number, body=defer_body)
    detail = (
        f"PR merged WITHOUT its required {spec.severity_uc} deferral; filed "
        f"deferred-medium tracking issue #{issue_number}"
    )
    return WatchdogResult(pr_number, "recovered", detail, tracking_issue=issue_number)
