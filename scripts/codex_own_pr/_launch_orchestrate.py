"""Orchestrated defer dispatch and recovery for try-launch (split out of _daemon_try_launch, which re-
exports these names; #1489).
"""

from __future__ import annotations

import importlib
import logging
import os
import subprocess
from collections.abc import Callable
from types import ModuleType

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.snapshots import PRSnapshot
from codex_own_pr.state import (
    DaemonConfig,
    resolve_daemon_agent,
)

logger = logging.getLogger("codex_own_pr.daemon")


def _seam() -> ModuleType:
    """``codex_own_pr._daemon_try_launch``, looked up at call time.

    Tests monkeypatch names on it, and these callers lived there before the size-cap split
    (#1489), so they must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._daemon_try_launch")


def _orchestration_mode(config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, has_ultramerge: bool) -> str | None:
    # Fetch the PR title for the recursion guard. ``snapshot`` doesn't
    # carry title (PRSnapshot omitted it), so we read it via gh -C with
    # the cwd=repo_root form (NOT --repo-root, which isn't a real gh
    # flag).
    #
    # Title-probe failure mode: a transient ``gh pr view`` failure
    # (rate-limit / auth / network) used to leave ``snapshot_title=""``
    # while still letting dispatch proceed on the head_ref-only guard.
    # That works for the canonical ``<agent>/findings-followup-from-N``
    # branch shape, but a Follow-up PR with a CANONICAL title and a
    # noncanonical head_ref (e.g. someone manually opened the follow-up
    # off a branch named ``fix-stuff``) would slip past the head_ref
    # half and route through to defer on its own findings.
    # Fail-closed when title-probe raises: skip orchestration entirely
    # so the LLM session handles it (where it can read the title via
    # its own retry policy). Hstack #780 round-3 MEDIUM.
    snapshot_title = _probe_pr_title(config, pr_number)
    if snapshot_title is None:
        # Fail-closed: don't try to dispatch with a half-empty
        # recursion guard. Fall through to the LLM session below.
        return None
    return _seam().detect_orchestration_mode(
        snapshot_comments=snapshot.comments,
        snapshot_title=snapshot_title,
        snapshot_head_ref=snapshot.head_ref,
        current_head=snapshot.head_oid,
        has_ultramerge_label=has_ultramerge,
    )


def _probe_pr_title(config: DaemonConfig, pr_number: int) -> str | None:
    try:
        title_proc = subprocess.run(
            [gh_executable(), "pr", "view", str(pr_number),
             "--json", "title", "--jq", ".title"],
            capture_output=True, text=True, check=False, cwd=config.repo_root,
            timeout=10.0,
        )
        if title_proc.returncode == 0:
            return title_proc.stdout.strip()
        logger.info(
            "PR #%d: title-probe gh exit %d; skipping orchestration "
            "and letting the LLM session handle classification",
            pr_number, title_proc.returncode,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.info(
            "PR #%d: title-probe failed (%s); skipping orchestration "
            "and letting the LLM session handle classification",
            pr_number, type(exc).__name__,
        )
    return None


def _recover_existing_defer(config: DaemonConfig, pr_number: int) -> bool:
    logger.info(
        "PR #%d: dispatch returned None but a current-SHA defer "
        "comment matching the current verdict is present — running "
        "pr-finish-deferred-merge.sh directly to complete the merge "
        "(no LLM session needed).",
        pr_number,
    )
    if _seam()._run_finish_deferred_merge(
        pr_number=pr_number, repo_root=config.repo_root,
    ):
        return True  # parent merged; no LLM launch
    # Recovery refused (preflight failure, head advanced, etc.).
    # Even then, DO NOT fall through to a parent LLM session:
    # the current-SHA defer comment is already the durable signal
    # that the parent has been deferred, so spawning on top of it
    # recreates the very ``LLM-iterates-on-parent`` bug this guard
    # exists to prevent. Leave the PR for the next poll cycle,
    # which will retry the recovery script once preflight clears.
    logger.info(
        "PR #%d: pr-finish-deferred-merge.sh did not complete the merge; "
        "refusing parent LLM launch because the current-SHA defer "
        "comment is already present (next poll will retry recovery).",
        pr_number,
    )
    return True


def _dispatch_orchestrated_defer(
    config: DaemonConfig, pr_number: int, snapshot: PRSnapshot, mode: str, has_ultramerge: bool,
    fetch_snapshot: Callable[[int], PRSnapshot],
) -> bool:
    agent_slug = resolve_daemon_agent(config.repo_root, default="codex")
    logger.info("PR #%d: dispatching daemon-orchestrated defer mode=%s (no LLM session on parent)", pr_number, mode)
    if _seam().orchestrate_defer(
        pr_number=pr_number, mode=mode, repo_root=config.repo_root, agent_slug=agent_slug,
            # Pass the head SHA dispatch classified against so the
            # orchestrator can refuse if the live head has advanced
            # (hstack #780 round-2 HIGH).
        dispatch_head_sha=snapshot.head_oid,
    ):
        return True  # parent merged via orchestrator; no LLM launch
    # orchestrate_defer returned False — check whether it
    # already produced a current-SHA defer comment on its way
    # to that False (e.g. follow-up + comment were created but
    # ``pr-finish-deferred-merge.sh`` returned no-action /
    # preflight refused). When a defer comment is present, the
    # LLM session MUST NOT be spawned on the parent: starting
    # parent-LLM iteration on top of a posted defer comment
    # recreates the very ``LLM-iterates-on-parent`` failure mode
    # this PR was built to eliminate. The recovery script will
    # finish the merge on the next poll cycle once preflight
    # clears. (Hstack #780 round-3 HIGH.)
    #
    # Round-6 HIGH (#790): orchestrate_defer posts the defer
    # comment BEFORE returning False on the preflight-refused
    # path, so the pre-dispatch ``snapshot.comments`` is stale —
    # the comment we want to detect cannot be in it yet. Re-fetch
    # the snapshot here so
    # ``_recovery_defer_comment_matches_current_verdict`` sees the
    # freshly posted comment. Round-5 MEDIUM (#790)
    # warned the round-4 live re-probe could fail closed on
    # rate-limit/auth/network and let the LLM launch through;
    # the post-refresh exception handler treats any fetch failure
    # as "defer may be posted" (refuse launch). Round-7 HIGH
    # (#790): ``fetch_snapshot`` routes through ``gh-cached`` when
    # the proxy is on PATH and the ``pr view`` cache TTL is 60s,
    # so a re-fetch within the cache window would replay the same
    # pre-dispatch snapshot and miss the just-posted defer
    # comment. Force a one-shot cache bypass via
    # ``HSTACK_GH_CACHE_BYPASS=1`` so the gh-cached daemon
    # forwards this specific call directly to ``gh``. The env
    # mutation is scoped to this try-block via finally so other
    # daemon polls still benefit from the cache.
    if _defer_comment_possibly_posted(pr_number, snapshot, has_ultramerge, fetch_snapshot):
        logger.info("PR #%d: orchestrate_defer returned False but a current-SHA defer comment matching the current "
                    "verdict is present — refusing to spawn parent LLM session (recovery script will complete "
                    "the merge on the next poll cycle).", pr_number)
        return True
    # hstack#1134: a pure MEDIUM-only verdict (HIGH=0, MEDIUM/LOW≥1,
    # DESIGN_CONFLICT=0) is NEVER an operator decision:
    # Agent PR Review Rule 2/3 mandate the auto-defer path. If medium-only
    # orchestration could not complete THIS cycle (transient gh
    # failure, preflight not yet green, head re-probe race) and it
    # posted no defer comment, do NOT spawn a parent LLM session:
    # the child could (wrongly) surface the MEDIUM-only verdict to
    # the operator as a "how do you want this merged?" decision —
    # the exact regression #1134 was filed for (QTP #2877). Leave
    # the PR for the next poll, which retries orchestration once the
    # transient condition clears. Ultramerge modes keep the existing
    # fall-through (they already involve an operator override and may
    # legitimately need the LLM to author a HIGH fix).
    if mode == "medium-only":
        logger.warning(
            "PR #%d: medium-only orchestration did not complete this "
            "cycle and posted no defer comment; refusing parent LLM "
            "launch and retrying orchestration on the next poll cycle. "
            "A MEDIUM-only verdict must never be escalated to the "
            "operator (hstack#1134).",
            pr_number,
        )
        return True
    # Non-medium-only modes with no defer comment fall through to the
    # normal LLM-driven path. The orchestrate function logged the cause.

    return False


def _defer_comment_possibly_posted(
    pr_number: int, snapshot: PRSnapshot, has_ultramerge: bool, fetch_snapshot: Callable[[int], PRSnapshot]
) -> bool:
    """Re-fetch (cache bypassed) and look for the matching defer comment; a failed fetch counts as present."""
    prior_bypass = os.environ.get("HSTACK_GH_CACHE_BYPASS")
    os.environ["HSTACK_GH_CACHE_BYPASS"] = "1"
    try:
        try:
            post_defer_comments = fetch_snapshot(pr_number).comments
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "PR #%d: post-orchestrate-defer snapshot re-fetch "
                "failed (%s: %s) — treating as 'defer comment may "
                "be present' (fail-safe) and refusing parent LLM "
                "launch to avoid spawning on top of a freshly "
                "posted defer comment. The recovery script will "
                "retry the merge on the next poll cycle.",
                pr_number, type(exc).__name__, exc,
            )
            return True
    finally:
        if prior_bypass is None:
            os.environ.pop("HSTACK_GH_CACHE_BYPASS", None)
        else:
            os.environ["HSTACK_GH_CACHE_BYPASS"] = prior_bypass
    return _seam()._recovery_defer_comment_matches_current_verdict(
        snapshot_comments=post_defer_comments,
        head_oid=snapshot.head_oid,
        has_ultramerge_label=has_ultramerge,
    )


def _launch_or_record_failure(
    pr_number: int, snapshot: PRSnapshot, latest_escalation_comment: Callable[[PRSnapshot], tuple[str, str] | None],
    compute_fingerprint: Callable[[PRSnapshot], str], launch_for_pr: Callable[[int, str, str, str], None],
    record_launch_failure: Callable[[int, str, str, str], None],
) -> None:
    pre_run_escalation = latest_escalation_comment(snapshot)
    launch_fingerprint = compute_fingerprint(snapshot)
    launch_escalation_comment = (
        pre_run_escalation[0] if pre_run_escalation is not None else ""
    )
    try:
        launch_for_pr(
            pr_number,
            launch_fingerprint,
            snapshot.head_oid,
            launch_escalation_comment,
        )
    except Exception as exc:
        logger.warning("Failed to launch child for PR #%d: %s", pr_number, exc)
        record_launch_failure(
            pr_number,
            launch_fingerprint,
            snapshot.head_oid,
            launch_escalation_comment,
        )
