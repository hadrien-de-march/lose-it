"""Pool-exhaustion comment rendering and failure diagnostics."""

from __future__ import annotations

import logging
import subprocess

from codex_own_pr.state import PRState

logger = logging.getLogger("codex_own_pr.daemon")


def claim_exhaustion_body(streak: int, cap: float, sigil: str) -> str:
    body = (
        "⚠️ **own-pr daemon: worktree pool exhausted** — daemon "
        "cannot claim a dedicated worktree to push fixes.\n\n"
        f"This PR has hit {streak} consecutive "
        "`worktree-claim.sh claim` failures post auto-safe "
        "cleanup; every slot is held by live work.\n\n"
        "**Manual unblock:**\n"
        "- List current claims: `bash scripts/worktree-claim.sh list <agent>`\n"
        "- Release a known-idle slot: `bash scripts/worktree-claim.sh release <slot> --force`\n"
        "- Or bump the pool: `export <PREFIX>_WORKTREE_POOL_SIZE=<N>` and restart the daemon.\n\n"
        f"The daemon keeps retrying with a {int(cap)}s-capped "
        "backoff. One-shot alert — sigil: "
        f"`{sigil}`. hstack#156."
    )
    return body


def log_missing_gh(pr_number: int, streak: int) -> None:
    logger.error(
        "⚠️⚠️ PR #%d: own-pr daemon cannot claim a worktree "
        "(pool exhausted × %d); `gh` CLI not on PATH — cannot "
        "post escalation comment. MANUAL INTERVENTION REQUIRED: "
        "free a slot via "
        "'bash scripts/worktree-claim.sh list/release <agent>' "
        "or bump the pool size env var.",
        pr_number, streak,
    )


def log_failed_gh(pr_number: int, streak: int, exc: subprocess.CalledProcessError) -> None:
    logger.error(
        "⚠️⚠️ PR #%d: own-pr daemon cannot claim a worktree "
        "(pool exhausted × %d); attempted to post escalation "
        "comment but `gh pr comment` failed: exit=%d "
        "stdout=%r stderr=%r. MANUAL INTERVENTION REQUIRED.",
        pr_number, streak, exc.returncode, exc.stdout, exc.stderr,
    )


def clear_claim_exhaustion_streak(state: PRState, pr_number: int, exit_code: int, claim_exit: int) -> None:
    if exit_code != claim_exit and (
        state.claim_exhaustion_count or state.claim_exhaustion_comment_posted
    ):
        logger.info(
            "PR #%d: clearing claim-exhaustion streak (was %d) — "
            "child exited %d (not pool-exhaustion)",
            pr_number, state.claim_exhaustion_count, exit_code,
        )
        state.claim_exhaustion_count = 0
        state.claim_exhaustion_comment_posted = False

