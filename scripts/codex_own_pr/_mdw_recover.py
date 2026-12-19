"""Split out of medium_defer_watchdog to keep both under the size cap (#1489); medium_defer_watchdog
re-exports these names.
"""

from __future__ import annotations

import importlib
import re
import sys
from types import ModuleType
from typing import TYPE_CHECKING

import own_pr_review_state

from codex_own_pr import _mdw_theme, _open_stale_deferrals
from codex_own_pr._daemon_orchestrate_defer import (
    _MODE_SPECS,
    OrchestrateDeferError,
    _findings_blocks,
    _without_canonical_review_footer,
    build_tracking_issue_body,
    detect_orchestration_mode,
)
from codex_own_pr._mdw_config import (
    _WATCHDOG_FILER_PHRASE,
    GhRunner,
    WatchdogResult,
    _default_run_gh,
    _gh_json,
)
from codex_own_pr._mdw_policy import (
    _medium_policy_from_config,
    _verdict_finding_count,
)
from codex_own_pr._mdw_records import (
    _medium_blocks_merge_at_merge,
    _resolve_repo,
    _validated_finding_records,
)
from codex_own_pr._mdw_reviewed_closed import existing_or_reviewed_closed
from codex_own_pr._mdw_reviews import (
    _already_tracked_result,
    _file_tracker_and_cross_link,
    _latest_review_body,
    _merged_pr_payload,
    _no_trusted_verdict_result,
    _trusted_orchestration_snapshot,
)
from codex_own_pr._tracker_listing import json_pages, refusals_as
from codex_own_pr.state import resolve_daemon_agent

if TYPE_CHECKING:
    pass


def _seam() -> ModuleType:
    """``codex_own_pr.medium_defer_watchdog``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.medium_defer_watchdog")


def recover_dropped_defer(
    *, pr_number: int, repo_root: str, repo: str | None = None, run_gh: GhRunner = _default_run_gh,
    owner_slug: str | None = None,
) -> WatchdogResult:
    """Detect and recover a deferral dropped when a merged PR bypassed the gate.

    Idempotent: a re-run that finds an existing ``deferred-medium`` tracking issue
    for the same parent+severity returns ``already-tracked`` without filing a
    duplicate, so the per-merge ``pull_request: closed`` trigger and the daily
    cron sweep can both run safely.

    ``run_gh`` and ``owner_slug`` are injectable for testing — production
    passes neither (the real gh runner and ``resolve_daemon_agent`` are used).
    """
    if repo is None:
        repo = _resolve_repo(run_gh)
    pr = _merged_pr_payload(run_gh, pr_number=pr_number, repo=repo)
    skipped = _unreconcilable_pr(pr_number, pr)
    if skipped is not None:
        return skipped
    current_head = str(pr.get("headRefOid") or "")

    # Resolve the authoritative current-head verdict BEFORE asking the shared
    # mode detector to classify it. The raw PR snapshot also contains
    # user-authored comments/reviews; feeding those author-stripped bodies to
    # the detector lets an untrusted clean verdict or a merely textual
    # ``MEDIUMs deferred to issue #N`` claim suppress mandatory recovery.
    # ``_latest_review_body`` filters both publication channels to the trusted
    # Agent Review bot and binds the verdict to ``current_head``. The detector
    # receives only that verdict. Defer-comment prose, regardless of author,
    # cannot suppress the durable tracking-issue metadata validation below.
    verdict_body, review_published_at = _latest_review_body(
        run_gh, pr_number=pr_number, repo=repo, current_head=current_head
    )
    if not verdict_body:
        return _no_trusted_verdict_result(pr_number, current_head)
    mode = _merged_head_mode(pr, verdict_body, current_head=current_head)
    no_action = _no_recovery_needed(run_gh, repo=repo, pr_number=pr_number, pr=pr, mode=mode,
                                    verdict_body=verdict_body)
    if no_action is not None:
        return no_action
    assert mode is not None  # _no_recovery_needed answered every None mode
    return _recover_with_tracker(
        run_gh, repo=repo, repo_root=repo_root, pr_number=pr_number, pr=pr, mode=mode,
        verdict_body=verdict_body, current_head=current_head, review_published_at=review_published_at,
        owner_slug=owner_slug,
    )


def _unreconcilable_pr(pr_number: int, pr: dict[str, object]) -> WatchdogResult | None:
    state = str(pr.get("state") or "").upper()
    if state != "MERGED":
        return WatchdogResult(
            pr_number, "skipped",
            f"PR state={state or 'UNKNOWN'!r}, not MERGED — the watchdog only "
            "reconciles merged PRs",
        )
    if not str(pr.get("headRefOid") or ""):
        return WatchdogResult(pr_number, "skipped", "PR has no headRefOid")
    return None


def _merged_head_mode(pr: dict[str, object], verdict_body: str, *, current_head: str) -> str | None:
    """The orchestration mode of the trusted verdict (after strict finding validation)."""
    has_ultramerge = any(
        (label.get("name") if isinstance(label, dict) else label) == "ultramerge"
        for label in (pr.get("labels") or [])
    )
    _validated_finding_records(
        verdict_body,
        ("DESIGN_CONFLICT", "HIGH", "MEDIUM", "LOW"),
    )
    return detect_orchestration_mode(
        snapshot_comments=_trusted_orchestration_snapshot(verdict_body),
        snapshot_title=str(pr.get("title") or ""),
        snapshot_head_ref=str(pr.get("headRefName") or ""),
        current_head=current_head,
        has_ultramerge_label=has_ultramerge,
    )


def _no_recovery_needed(
    run_gh: GhRunner, *, repo: str, pr_number: int, pr: dict[str, object], mode: str | None, verdict_body: str
) -> WatchdogResult | None:
    """The no-action result when nothing was dropped; ``None`` when a tracker must exist."""
    if mode is None:
        return _no_deferrable_findings_result(pr_number, verdict_body)
    if mode == "medium-only":
        # No MEDIUM==0 guard here any more: detect_orchestration_mode only
        # returns "medium-only" when MEDIUM > 0, so the old branch had become
        # unreachable. It moved into the `mode is None` arm above.
        if not _medium_blocks_merge_at_merge(
            run_gh, repo=repo, pr_number=pr_number, merge_commit_sha=_merge_commit_sha(pr, pr_number=pr_number),
        ):
            # MEDIUM was advisory (hstack#1301) in THIS PR's pre-merge base.
            # The current default-branch policy is irrelevant: a later policy
            # change must neither manufacture trackers for old advisory merges
            # nor suppress recovery for old strict-policy bypasses.
            return WatchdogResult(
                pr_number, "no-action",
                "merged head carries only advisory MEDIUM findings under the "
                "PR pre-merge base policy (hstack#1301); MEDIUM did not gate "
                "that merge, so there is no dropped deferral to recover",
            )
    return None


def _no_deferrable_findings_result(pr_number: int, verdict_body: str) -> WatchdogResult:
    # A LOW-only head now routes HERE rather than to "medium-only"
    # (operator ruling 2026-09-18), so the precise reason has to be
    # reported from this branch or it is lost. The generic sentence below
    # would tell the operator the merged head was "clean", which is a
    # different fact from "carried advisory findings and needed no
    # deferral" — and it is the second that explains why the watchdog took
    # no action.
    # "LOW findings only" must MEAN only. This arm is also reached for a
    # HIGH-without-ultramerge or DESIGN_CONFLICT head, and reporting those
    # as advisory-LOW would hide a wrongful merge from the operator
    # reading the watchdog result — the one reader who is looking for
    # exactly that. So every other severity has to be zero before the
    # claim is made; otherwise fall through to the generic sentence, which
    # names those cases explicitly.
    if (
        _verdict_finding_count(verdict_body, "LOW") > 0
        and _verdict_finding_count(verdict_body, "HIGH") == 0
        and _verdict_finding_count(verdict_body, "MEDIUM") == 0
        and _verdict_finding_count(verdict_body, "DESIGN_CONFLICT") == 0
    ):
        return WatchdogResult(
            pr_number, "no-action",
            "merged head carries LOW findings only; LOW is advisory under "
            "both review.medium_blocks_merge policies",
        )
    return WatchdogResult(
        pr_number, "no-action",
        "merged head has no undeferred deferrable findings (clean / "
        "DESIGN_CONFLICT / follow-up PR / "
        "HIGH-without-ultramerge wrongful merge handled elsewhere)",
    )


def _merge_commit_sha(pr: dict[str, object], *, pr_number: int) -> str:
    merge_commit = pr.get("mergeCommit")
    merge_commit_sha = str(
        merge_commit.get("oid") if isinstance(merge_commit, dict) else ""
    )
    if not re.fullmatch(r"[0-9a-fA-F]{40,64}", merge_commit_sha):
        raise OrchestrateDeferError(
            f"PR #{pr_number} has no valid mergeCommit.oid; cannot derive "
            "the review.medium_blocks_merge policy from its pre-merge base"
        )
    return merge_commit_sha


def _recover_with_tracker(
    run_gh: GhRunner, *, repo: str, repo_root: str, pr_number: int, pr: dict[str, object], mode: str,
    verdict_body: str, current_head: str, review_published_at: str, owner_slug: str | None,
) -> WatchdogResult:
    """Reuse an existing valid tracker, or file one and post the defer cross-link."""
    spec = _MODE_SPECS[mode]
    issue_title = f"{spec.issue_title_prefix}{pr_number}"
    # Owner is a COURTESY pointer recorded on the issue body when it resolves.
    # Medium-defer is codex-free (2026-07-21): a plain ownerless
    # ``deferred-medium`` tracker is accepted by the merge gate, so an unresolved
    # owner must NOT block recovery — filing the issue is the whole point of the
    # watchdog. An empty slug is fine (parity with the daemon, which also no
    # longer fails closed on a missing owner).
    resolved_owner = (owner_slug if owner_slug is not None else resolve_daemon_agent(repo_root, default="")).strip()
    expected_finding_records = _validated_finding_records(verdict_body, spec.verdict_sections)
    findings_block = _findings_blocks(_without_canonical_review_footer(verdict_body), spec.verdict_sections)
    # Theme mode at the pre-merge base: the deferral is a SECTION, never a per-parent tracker (theme PR 3).
    themed = _theme_route(run_gh, repo=repo, pr_number=pr_number, pr=pr, mode=mode, verdict_body=verdict_body,
                          current_head=current_head, findings_block=findings_block, owner=resolved_owner)
    if themed is not None:
        return themed
    # ONE lookup, not two (hstack#1517): a re-read is stale the instant it returns and re-paginated both labels
    # per PR; the residual is a VISIBLE duplicate, never a suppressed recovery (`_record_created_tracker`).
    existing = existing_or_reviewed_closed(
        run_gh, repo=repo, title=issue_title, current_head=current_head,
        expected_finding_records=expected_finding_records, current_review_published_at=review_published_at,
        verdict_body=verdict_body, sections=spec.verdict_sections,
    )
    if existing is not None:
        return _already_tracked_result(pr_number, existing, issue_title)
    issue_body = build_tracking_issue_body(
        spec=spec, pr_number=pr_number, current_head=current_head, owner_slug=resolved_owner,
        findings_block=findings_block, parent_ref=str(pr.get("url") or f"#{pr_number}"),
        filer_phrase=_WATCHDOG_FILER_PHRASE,
    )
    return _file_tracker_and_cross_link(
        run_gh, repo=repo, pr_number=pr_number, spec=spec, issue_title=issue_title, issue_body=issue_body,
        current_head=current_head, findings_block=findings_block,
    )


def _theme_route(
    run_gh: GhRunner, *, repo: str, pr_number: int, pr: dict[str, object], mode: str, verdict_body: str,
    current_head: str, findings_block: str, owner: str,
) -> WatchdogResult | None:
    """The section recovery when a MEDIUM-only merge's pre-merge base is in theme mode; else ``None``."""
    if mode != "medium-only":
        return None
    policy = _mdw_theme.theme_policy_at_merge(
        run_gh, repo=repo, pr_number=pr_number, merge_commit_sha=_merge_commit_sha(pr, pr_number=pr_number))
    if policy.mode != "theme":
        return None
    return _mdw_theme.recover_theme_section(
        run_gh, repo=repo, pr_number=pr_number, spec=_MODE_SPECS[mode], verdict_body=verdict_body,
        current_head=current_head, findings_block=findings_block, owner=owner, policy=policy)


def _recent_merged_prs(run_gh: GhRunner, *, repo: str, limit: int) -> list[int]:
    """Enumerate the sweep targets, refusing a payload that is not a list.

    Reading a non-list as "no merged PRs" makes the whole sweep a no-op that
    still exits 0 — the sweep-scale version of the ingest defect (hstack#1614).
    ``gh pr list --json`` prints a JSON array for an empty result, so anything
    else means the enumeration did not happen.
    """

    rows = _gh_json(
        run_gh,
        [
            "pr", "list", "--repo", repo, "--state", "merged",
            "--limit", str(limit), "--json", "number",
        ],
    )
    if not isinstance(rows, list):
        raise OrchestrateDeferError(
            f"gh pr list for {repo} returned {type(rows).__name__}, not a list "
            f"({rows!r:.200}); refusing to sweep zero PRs on an unreadable "
            "target enumeration"
        )
    # Refuse a malformed ROW, do not drop it. A shape filter here reads
    # exactly like "that PR was not merged": ``[null]`` or
    # ``[{"number": "12"}]`` would yield no targets and the sweep would
    # exit 0 having checked nothing — the per-row form of the very
    # conflation this module was fixed for (hstack#1614 review MEDIUM).
    return [_merged_row_number(row, index=index, repo=repo) for index, row in enumerate(rows)]


def _merged_row_number(row: object, *, index: int, repo: str) -> int:
    if not isinstance(row, dict):
        raise OrchestrateDeferError(
            f"gh pr list for {repo} returned a {type(row).__name__} row at "
            f"index {index} ({row!r:.120}); expected an object with an "
            "integer 'number'. Refusing to read a malformed row as a PR "
            "that needs no sweep"
        )
    number = row.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise OrchestrateDeferError(
            f"gh pr list for {repo} returned row {index} whose 'number' is "
            f"{type(number).__name__} ({number!r:.120}); expected an "
            "integer. Refusing to skip a PR whose identity could not be "
            "read"
        )
    return number


def _open_prs_recently_updated(run_gh: GhRunner, *, repo: str, limit: int) -> list[int]:
    """The *limit* most-recently-updated OPEN PRs, refusing an unreadable listing. Read through the REST pulls
    listing, never ``gh pr list --search``: GitHub's search has its own 30-a-minute limit, which starved every
    deferral path of a consumer on 2026-12-19."""
    url = f"repos/{repo}/pulls?state=open&sort=updated&direction=desc&per_page={min(limit, 100)}"
    raw = run_gh(["api", url, "--paginate"] if limit > 100 else ["api", url])
    with refusals_as(OrchestrateDeferError):
        pages = json_pages(raw, f"the open PR listing of {repo}")
    rows: object = [row for page in pages for row in page][:limit]
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("number"), int)
        and not isinstance(row.get("number"), bool)
        for row in rows
    ):
        raise OrchestrateDeferError(
            f"the open PR listing of {repo} returned {rows!r:.200}; "
            "expected a list of objects with an integer 'number'. Refusing to "
            "sweep zero PRs on an unreadable target enumeration"
        )
    return [int(row["number"]) for row in rows]


def _medium_blocks_merge_on_base(run_gh: GhRunner, *, repo: str, base: str) -> bool:
    """``review.medium_blocks_merge`` as an OPEN PR's base branch sets it NOW.

    The gate reads the knob from ``origin/<base>:.hstack.yaml`` at merge time,
    so the tip of the base branch -- not the PR head -- is the policy that will
    refuse this PR (a PR cannot lower its own gate).
    """
    source = f"{repo}@{base}:.hstack.yaml (base of an open PR)"
    try:
        config_text = run_gh(
            [
                "api", "-H", "Accept: application/vnd.github.raw+json",
                f"repos/{repo}/contents/.hstack.yaml?ref={base}",
            ]
        )
    except OrchestrateDeferError as exc:
        raise OrchestrateDeferError(f"could not read {source}: {exc}") from exc
    return _medium_policy_from_config(config_text, source=source)


def _fetch_open_pr(pr_number: int, *, repo: str) -> dict[str, object]:
    """``own_pr_review_state``'s own fetcher, its ``SystemExit`` made an error."""
    try:
        return own_pr_review_state._fetch_pr_data(pr_number, repo)
    except SystemExit as exc:
        raise OrchestrateDeferError(str(exc)) from exc


def _run_open_stale_sweep(run_gh: GhRunner, *, repo: str, limit: int) -> int:
    """Report every open PR a STALE deferral blocks (hstack#1573); rc 1 if any.

    Report-only by design: see ``_open_stale_deferrals`` for why the watchdog
    never re-stamps a deferral itself.
    """
    targets = _open_prs_recently_updated(run_gh, repo=repo, limit=limit)
    stale, errors = _open_stale_deferrals.scan_open_stale(
        targets,
        fetch_pr=lambda number: _seam()._fetch_open_pr(number, repo=repo),
        policy_for_base=lambda base: _medium_blocks_merge_on_base(
            run_gh, repo=repo, base=base
        ),
    )
    for line in errors:
        print(f"medium-defer-watchdog: open-stale ERROR {line}", file=sys.stderr)
    for found in stale:
        print(_open_stale_deferrals.format_stale_report(found))
    print(
        f"medium-defer-watchdog: open-stale sweep read {len(targets)} open PR(s): "
        f"{len(stale)} blocked by a stale deferral, {len(errors)} unreadable."
    )
    return 1 if stale or errors else 0
