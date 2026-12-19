# Source part of ``_daemon_orchestrate_defer``: the defer comment, the fail-closed tracker check, and the
# deferred merge of the parent.
#
# NOT an importable module. ``_daemon_orchestrate_defer`` executes this file into ITS OWN namespace
# (``_exec_source_part``), so every name here is a module-level name of that module, looked up -- and
# monkeypatched -- there. The split keeps each file under the size cap without changing one binding.
# Deliberately no docstring: executed in the module namespace, it would overwrite that ``__doc__``.

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from codex_own_pr._daemon_defer_bodies import (
        OrchestrateDeferError,
        _theme_tracker_holds_section,
        build_defer_comment_body,
    )
    from codex_own_pr._daemon_defer_labels import _gh_pr_field
    from codex_own_pr._daemon_defer_modes import OrchestrationMode, _ModeSpec
    from codex_own_pr._daemon_defer_review import _finish_deferred_merge_held, _run_gh
    from codex_own_pr._daemon_defer_tracker_identity import _title_crosslinks_parent
    from codex_own_pr._daemon_orchestrate_defer import logger

if "_exec_source_part" not in globals():
    raise ImportError(
        f"{__name__} is a source part of codex_own_pr._daemon_orchestrate_defer, executed into that module's "
        "namespace when it loads; import codex_own_pr._daemon_orchestrate_defer instead"
    )


def _post_defer_comment(
    *, repo: str, parent_pr: int, body: str
) -> None:
    """Post the canonical defer comment on the parent PR.

    Raises ``OrchestrateDeferError`` when ``gh pr comment`` doesn't
    return a github.com comment URL — without this guard the function
    would return success while no comment exists, and
    ``pr-finish-deferred-merge.sh`` would later exit 0/no-action for
    missing current-SHA defer. The daemon would then think it had
    deferred + merged when neither happened. Hstack #780 round-2
    agent-review MEDIUM.
    """
    out = _run_gh([
        "pr", "comment", str(parent_pr), "--repo", repo, "--body", body,
    ])
    if "github.com" not in out:
        raise OrchestrateDeferError(
            f"defer comment on PR #{parent_pr} appears to have failed: "
            f"gh output did not contain a comment URL: {out[:200]!r}"
        )


def _resolve_finish_script(repo_root: str) -> Path:
    """Locate ``pr-finish-deferred-merge.sh`` in the consumer repo."""
    candidate = Path(repo_root) / "scripts" / "pr-finish-deferred-merge.sh"
    if not candidate.is_file():
        raise OrchestrateDeferError(
            f"pr-finish-deferred-merge.sh missing at {candidate}"
        )
    return candidate


def _assert_issue_exists_and_crosslinks_parent(
    *, issue_number: int, parent_pr: int, repo: str, current_head: str = ""
) -> None:
    """Fail closed unless tracking issue ``#N`` exists and cross-links parent.

    hstack#1015 (retargeted to issues by A1b / A1b): the PRIMARY
    deferred-merge path (this orchestrator) must share the invariant
    ``pr-finish-deferred-merge.sh`` enforces on the RECOVERY path (step 2 /
    exit 3): never merge the parent while the tracking issue that captures
    the deferred findings is missing or doesn't reference the parent.
    Called AFTER the defer comment is posted and BEFORE the merge is
    invoked, so on failure the parent is left OPEN with the defer comment
    present for the recovery script (or operator) to finish once the issue
    is healthy — fail closed, never fail open.

    Both OPEN and CLOSED issue states are accepted: CLOSED means the
    real-fix PR auto-produced by ``a follow-up PR`` already landed and
    closed the issue, which is a terminal-success state for the deferral
    (the merge gate accepts CLOSED issue targets the same way). A
    MISSING/404 issue is the inconsistent state this gate refuses on.

    Without this gate a transient issue-create failure (gh rate limit, a
    race) between the deferral decision and the merge could merge the
    parent with the MEDIUM/HIGH findings untracked and lost — defeating
    the entire point of deferral.
    """
    state, title = _tracking_issue_state_and_title(issue_number=issue_number, parent_pr=parent_pr, repo=repo)
    if state not in {"OPEN", "CLOSED"}:
        raise OrchestrateDeferError(
            f"tracking issue #{issue_number} for parent #{parent_pr} is "
            f"{state or '<unknown>'}, not OPEN/CLOSED — refusing to merge "
            f"parent (fail closed, hstack#1015 (A1b))"
        )
    # Cross-link assertion: the canonical tracking-issue title embeds the
    # parent number (``Deferred MEDIUM findings from #<parent>``). A title
    # that doesn't reference the parent means we resolved an unrelated issue
    # or it was retitled away from its parent — refuse rather than merge
    # against an untracked issue.
    #
    # ``_title_crosslinks_parent`` is the SAME function tracker-identity clause 4
    # applies when ADOPTING a differently-titled tracker, so acceptance is a
    # strict subset of what this gate accepts and no adopted tracker can be
    # body-refreshed here and then rejected on every retry (hstack#1566 HIGH).
    #
    # A theme tracker (theme-medium-trackers PR 4) names no parent in its title: it cross-links
    # this parent only through a COUNTED section at ``current_head``, refused when absent.
    if not _title_crosslinks_parent(title, parent_pr=parent_pr, repo=repo) and not (
        current_head and _theme_tracker_holds_section(
            issue_number=issue_number, parent_pr=parent_pr, repo=repo, title=title, current_head=current_head
        )
    ):
        raise OrchestrateDeferError(
            f"tracking issue #{issue_number} title {title!r} does not "
            f"cross-link parent #{parent_pr} — refusing to merge parent "
            f"(fail closed, hstack#1015 (A1b))"
        )


def _tracking_issue_state_and_title(*, issue_number: int, parent_pr: int, repo: str) -> tuple[str, str]:
    """Issue ``#N``'s upper-cased state and its title, read live; an unreadable answer fails closed."""
    try:
        raw = _run_gh([
            "issue", "view", str(issue_number), "--repo", repo,
            "--json", "state,title",
        ])
    except OrchestrateDeferError as exc:
        raise OrchestrateDeferError(
            f"cannot confirm tracking issue #{issue_number} exists before "
            f"merging parent #{parent_pr} (fail closed, hstack#1015 (A1b)): "
            f"{exc}"
        ) from exc
    try:
        data = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise OrchestrateDeferError(
            f"cannot parse tracking issue #{issue_number} state/title before "
            f"merging parent #{parent_pr} (fail closed, hstack#1015 (A1b)): "
            f"{exc}"
        ) from exc
    return str(data.get("state") or "").upper(), str(data.get("title") or "")


def _defer_and_merge_parent(
    *, spec: _ModeSpec, pr_number: int, mode: OrchestrationMode, repo: str, repo_root: str, current_head: str,
    issue_number: int, findings_block: str,
) -> bool:
    """Post the defer comment, confirm the tracker, then merge the parent; False when an operator hold stops it."""
    defer_body = build_defer_comment_body(
        spec=spec, issue_number=issue_number, current_head=current_head, findings_block=findings_block
    )
    _post_defer_comment(repo=repo, parent_pr=pr_number, body=defer_body)

    # Fail-closed gate (hstack#1015, retargeted to issues by A1b): the
    # defer comment is now on the parent; confirm the tracking issue that
    # captures the deferred findings EXISTS (OPEN or CLOSED) and
    # cross-links this parent BEFORE invoking the merge. On failure this
    # raises and the caller falls through to the LLM session, leaving the
    # parent OPEN with the defer comment present so the recovery script
    # (or operator) can finish once the issue is healthy — never merge a
    # parent whose deferred findings are untracked.
    _assert_issue_exists_and_crosslinks_parent(
        issue_number=issue_number, parent_pr=pr_number, repo=repo, current_head=current_head
    )
    if not _run_finish_deferred_merge(pr_number=pr_number, repo=repo, repo_root=repo_root):
        return False
    _confirm_parent_merged(pr_number=pr_number, repo=repo)
    logger.info(
        "orchestrate-defer: PR #%d mode=%s — daemon defer complete: "
        "tracking-issue=#%d, parent merged",
        pr_number, mode, issue_number,
    )
    return True


def _run_finish_deferred_merge(*, pr_number: int, repo: str, repo_root: str) -> bool:
    """Run ``pr-finish-deferred-merge.sh``, relaying its output; False when a do-not-merge hold stopped it."""
    finish_script = _resolve_finish_script(repo_root)
    result = subprocess.run(
        ["bash", str(finish_script), str(pr_number),
         "--repo", repo, "--lease-repo-root", repo_root],
        capture_output=True, text=True, check=False,
    )
    for line in result.stdout.splitlines():
        logger.info("orchestrate-defer: PR #%d finish: %s", pr_number, line)
    if _finish_deferred_merge_held(result):
        for line in result.stderr.splitlines():
            logger.info("orchestrate-defer: PR #%d finish held: %s", pr_number, line)
        logger.info(
            "PR #%d held by do-not-merge (operator hold); skipping merge, will resume if removed.",
            pr_number,
        )
        return False
    for line in result.stderr.splitlines():
        logger.warning("orchestrate-defer: PR #%d finish err: %s", pr_number, line)
    if result.returncode != 0:
        raise OrchestrateDeferError(
            f"pr-finish-deferred-merge.sh exited rc={result.returncode}"
        )
    return True


def _confirm_parent_merged(*, pr_number: int, repo: str) -> None:
    """Refuse unless the parent PR now reads MERGED (the finish script's rc=0 is not proof)."""
    # Round-3 HIGH fix: pr-finish-deferred-merge.sh ALSO exits 0
    # on its idempotent no-action path (e.g. "no canonical deferral
    # comment referencing current head — no action"). A bare
    # rc=0 check would treat that as success, return True to the
    # caller, and the caller would skip the LLM session while
    # the parent remains OPEN. Confirm the merge actually
    # happened by re-fetching the PR state.
    try:
        post_state = _gh_pr_field(
            pr_number=pr_number, repo=repo, field="state"
        ).strip().upper()
    except OrchestrateDeferError:
        post_state = "UNKNOWN"
    if post_state != "MERGED":
        raise OrchestrateDeferError(
            f"pr-finish-deferred-merge.sh exited 0 but PR #{pr_number} "
            f"is still {post_state!r} — recovery likely took its "
            f"no-action path (defer comment mismatch / preflight "
            f"refused). Caller MUST fall through to LLM session "
            f"rather than treating this as a successful merge."
        )
