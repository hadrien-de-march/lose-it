"""Cross-agent PR boundary check for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
``PRDaemon._check_cross_agent_pr_boundary`` is a thin wrapper over
``check_cross_agent_pr_boundary`` here.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable

from codex_own_pr._attribution import attribute_comment
from codex_own_pr._gh_cli import gh_executable
from codex_own_pr.state import (
    _configured_agents_for_repo,
    _is_registered_agent,
    _repo_domain_prefix_owner,
    canonical_agent_slug,
    followup_parent_pr_number_from_head_ref,
    normalize_agent_identity,
)

logger = logging.getLogger("codex_own_pr.daemon")


def _cross_agent_handoff_comment_enabled() -> bool:
    """Whether to post an ``AGENT HANDOFF`` comment when refusing a foreign PR.

    Default OFF (operator directive 2026-07-19): the comment posted on every
    cross-agent skip spammed PR threads and read as noise. The cross-agent
    boundary itself — refuse the PR, exclude it from future cycles, return
    False — is unaffected; only the visible comment is gated. Export
    ``CODEX_OWN_PR_CROSS_AGENT_HANDOFF=1`` (or ``true``/``yes``/``on``) to
    re-enable the comment.
    """
    return os.environ.get(
        "CODEX_OWN_PR_CROSS_AGENT_HANDOFF", ""
    ).strip().lower() in {"1", "true", "yes", "on"}


def _daemon_agent_identity_is_explicit(repo_root: str, normalized_agent: str) -> bool:
    """Return True when ``normalized_agent`` came from env or repo config.

    Routes the env override through ``canonical_agent_slug`` so a
    documented codename (e.g. ``OWN_PR_DAEMON_AGENT=imu-nerona`` mapped
    to ``morpheus`` in AGENTS.md) matches the canonical role slug that
    ``resolve_daemon_agent`` would produce. Without this canonicalization,
    ``the deferral flow`` resolves ``morpheus`` and creates
    ``morpheus/...`` while this guard still treats ``imu-nerona`` as
    the env identity and refuses to own the resulting PR (#423 review
    MEDIUM).
    """
    env_raw = os.environ.get("OWN_PR_DAEMON_AGENT", "")
    env_agent = normalize_agent_identity(canonical_agent_slug(repo_root, env_raw))
    if env_agent == normalized_agent:
        return True
    _agents, roster = _configured_agents_for_repo(repo_root)
    return normalized_agent in {
        normalize_agent_identity(agent)
        for agent in roster
    }


def _resolve_head_ref_owner_identity_for_boundary(
    head_ref: str,
    *,
    repo_root: str,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
    _depth: int = 0,
    _max_depth: int = 3,
) -> tuple[str | None, str]:
    """Resolve branch ownership and return a status-safe failure reason."""
    trimmed = (head_ref or "").strip()
    if not trimmed:
        return None, "gh pr view returned an empty headRefName"

    parent_pr = followup_parent_pr_number_from_head_ref(trimmed)
    if parent_pr is None:
        return _owner_from_prefix(trimmed, repo_root)

    if _depth >= _max_depth:
        return None, _max_depth_failure(trimmed, parent_pr, _depth, _max_depth)

    parent_head_ref, failure = _parent_head_ref(trimmed, parent_pr, run_subprocess)
    if parent_head_ref is None:
        return None, failure
    return _resolve_head_ref_owner_identity_for_boundary(
        parent_head_ref,
        repo_root=repo_root,
        run_subprocess=run_subprocess,
        _depth=_depth + 1,
        _max_depth=_max_depth,
    )


def _max_depth_failure(trimmed: str, parent_pr: int, depth: int, max_depth: int) -> str:
    prefix = f"follow-up owner lookup failed for headRefName {trimmed!r} parent PR #{parent_pr}"
    return f"{prefix}: max recursion depth reached depth={depth} max_depth={max_depth}"


def _parent_head_ref(
    trimmed: str,
    parent_pr: int,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str | None, str]:
    """The parent PR's headRefName, or ``(None, reason)`` when the lookup failed."""
    prefix = f"follow-up owner lookup failed for headRefName {trimmed!r} parent PR #{parent_pr}"
    try:
        result = run_subprocess(
            [gh_executable(), "pr", "view", str(parent_pr), "--json", "headRefName", "--jq", ".headRefName"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return None, f"{prefix} ({type(exc).__name__}: {exc})"
    if result.returncode != 0:
        return None, f"{prefix} (rc={result.returncode}: {result.stderr.strip()[:200] or 'no stderr'})"
    parent_head_ref = result.stdout.strip()
    if not parent_head_ref:
        return None, f"{prefix}: gh pr view returned an empty headRefName"
    return parent_head_ref, ""


def _owner_from_prefix(trimmed: str, repo_root: str) -> tuple[str | None, str]:
    """Owner of a non-follow-up branch, from its first path segment."""
    owner_slug = trimmed.split("/", 1)[0]
    # ``worktree-home/<slot>`` is a local worktree namespace, not an
    # embedded PR-owner signal. Keep it on the normal prefix path so only
    # explicit ``repo.domain_prefixes`` policy can widen this boundary.
    # Agent-prefix-priority rule: when the prefix is a registered
    # agent, it wins over any domain_prefixes entry — so an
    # operator cannot accidentally redirect a registered agent's
    # own PRs by listing that agent in domain_prefixes (mirrors
    # the gate in ``resolve_head_ref_owner_identity``; #462
    # blocker 3 follow-up).
    canonical = canonical_agent_slug(repo_root, owner_slug)
    if canonical and _is_registered_agent(repo_root, canonical):
        owner = normalize_agent_identity(canonical)
        if owner:
            return owner, ""
    # Domain-prefix map: a non-agent prefix (``cutover``, etc.)
    # blessed by the operator in ``.hstack.yaml: repo.domain_prefixes``
    # resolves to the canonical agent. Without consulting the map
    # here, the launch-time boundary still rejected mapped prefixes
    # as foreign even though ``resolve_head_ref_owner_identity``
    # accepts them — re-introducing the very gap #462 blocker 3
    # was meant to close (PR #469 round-1 review HIGH).
    mapped = _repo_domain_prefix_owner(repo_root, owner_slug)
    if mapped:
        owner = normalize_agent_identity(mapped)
        if owner:
            return owner, ""
    # Fall back to the legacy normalize path so non-agent, non-
    # mapped prefixes still surface as their literal slug — the
    # caller treats anything that isn't this daemon's identity
    # as foreign and refuses the launch.
    owner = normalize_agent_identity(canonical_agent_slug(repo_root, owner_slug))
    if owner:
        return owner, ""
    return None, f"headRefName {trimmed!r} did not contain a resolvable owner identity"


def check_cross_agent_pr_boundary(
    pr_number: int,
    repo_root: str,
    state_dir: str,
    resolve_daemon_agent: Callable[[str], str],
    add_excluded_watch_refs: Callable[[str, list[int]], None],
    read_watch_override_refs: Callable[[str], list[int]],
    record_probe_failure: Callable[[int, str], None],
    *,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> bool:
    """Refuse to operate on PRs authored by a different agent identity.

    Returns True if the PR is owned by THIS daemon's agent.
    Returns False if the PR was authored by a different agent OR if
    the cross-agent probe failed (gh missing, timeout, non-zero exit,
    empty headRefName); callers MUST skip the launch in that case.

    POLICY REVERSAL (hstack#372 / QTP#1738): canonical previously
    fail-OPEN'd on probe failure (returned ``True``), so a transient
    ``gh`` error or a missing daemon identity let the launch proceed
    blind. That leaked foreign-PR work to the wrong agent in
    production. The new fail-CLOSED contract refuses the launch and
    invokes ``record_probe_failure`` with a descriptive reason; the
    caller persists ``daemon_block_reason`` plus a retry backoff so
    subsequent polls short-circuit until the backoff elapses.

    Implements hstack#320 with the fail-closed correction from hstack#353: in QTP a daemon for agent X
    force-pushed agent Y's PR to address a finding and silently dropped Y's commits (worst case PR #1680
    went to additions=0/deletions=0 and GitHub auto-closed it as empty).

    Boundary policy is fail-closed: only PRs whose branch owner
    prefix exactly matches this daemon's normalized identity pass
    through. Branches with non-agent prefixes (``fix/...``,
    ``feature/...``, an external contributor's naming scheme) and
    branches whose prefix matches another agent are both refused
    with an ``AGENT HANDOFF: ...`` comment, and the PR is added to
    excluded watch refs so we don't re-comment every loop.

    Identity matching: ``normalize_agent_identity`` strips the
    trailing ``-N`` so ``morpheus-1`` and ``morpheus-2`` count as
    the same identity. The PR-side ownership signal comes from the
    HEAD branch prefix (resolved via
    ``resolve_head_ref_owner_identity`` so deferred-MEDIUM follow-up
    branches like ``medium-followup-from-399-v2`` chain through to
    the parent's owner instead of the literal head-ref prefix),
    because the GitHub PR author is routinely the user's shared
    login rather than the owning agent identity.
    """
    my_agent = _explicit_daemon_agent(pr_number, repo_root, resolve_daemon_agent, record_probe_failure)
    if my_agent is None:
        return False
    head_ref, branch_owner = _head_ref_and_owner(pr_number, repo_root, run_subprocess, record_probe_failure)
    if head_ref is None or branch_owner is None:
        return False

    if branch_owner == my_agent:
        return True
    if _has_watch_override(pr_number, state_dir, read_watch_override_refs):
        logger.info("cross_agent_pr_override pr=%d branch_owner=%s daemon_agent=%s head_ref=%s",
                    pr_number, branch_owner, my_agent, head_ref)
        return True
    _refuse_foreign_pr(
        pr_number, state_dir, head_ref, branch_owner, my_agent,
        add_excluded_watch_refs=add_excluded_watch_refs, run_subprocess=run_subprocess,
    )
    return False


def _explicit_daemon_agent(
    pr_number: int,
    repo_root: str,
    resolve_daemon_agent: Callable[[str], str],
    record_probe_failure: Callable[[int, str], None],
) -> str | None:
    """This daemon's normalized identity, or ``None`` (failure recorded) when only the implicit fallback resolves."""
    my_agent = normalize_agent_identity(
        resolve_daemon_agent(repo_root) or "",
    )
    if not my_agent or not _daemon_agent_identity_is_explicit(repo_root, my_agent):
        # Cannot resolve daemon's own identity beyond the implicit
        # ``codex`` fallback — fail-closed (hstack#372 POLICY
        # REVERSAL). An explicitly configured ``codex`` identity is
        # still valid; only the indistinguishable fallback is treated
        # as unresolved. Persisting the reason via
        # ``record_probe_failure`` lets the caller back off + surface
        # the block in cli status without re-probing every poll.
        record_probe_failure(
            pr_number,
            "cross_agent_probe_failed: daemon agent identity could not be resolved",
        )
        return None
    return my_agent


def _head_ref_and_owner(
    pr_number: int,
    repo_root: str,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
    record_probe_failure: Callable[[int, str], None],
) -> tuple[str | None, str | None]:
    """The PR's head ref and its owner identity; ``None`` where a probe failed (failure recorded)."""
    head_ref = _fetch_head_ref(pr_number, run_subprocess, record_probe_failure)
    if head_ref is None:
        return None, None
    branch_owner, owner_failure_reason = _resolve_head_ref_owner_identity_for_boundary(
        head_ref,
        repo_root=repo_root,
        run_subprocess=run_subprocess,
    )
    if not branch_owner:
        record_probe_failure(
            pr_number,
            f"cross_agent_probe_failed: {owner_failure_reason} for PR #{pr_number}",
        )
        return head_ref, None
    return head_ref, branch_owner


def _refuse_foreign_pr(
    pr_number: int,
    state_dir: str,
    head_ref: str,
    branch_owner: str,
    my_agent: str,
    *,
    add_excluded_watch_refs: Callable[[str, list[int]], None],
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    # Fail-closed: any branch_owner that is not exactly this
    # daemon's normalized identity is foreign work — including
    # non-agent prefixes like ``fix/...``, ``feature/...``, or a
    # human contributor's naming scheme. The previous heuristic
    # (only reject when ``branch_owner`` was in the configured
    # agent roster, pass-through otherwise) let any non-roster
    # prefix bypass the boundary, which is exactly the
    # cross-owner stomp the check is meant to prevent
    # (hstack#353; surfaced on QTP#1719 round-3 review HIGH).
    # Refuse the foreign PR. Posting the ``AGENT HANDOFF`` comment is gated
    # (default OFF, operator directive 2026-07-19) — see
    # ``_cross_agent_handoff_comment_enabled``; the boundary itself always
    # holds (we still skip + exclude, and the caller returns False).
    logger.warning(
        "cross_agent_pr_skip pr=%d branch_owner=%s daemon_agent=%s head_ref=%s",
        pr_number, branch_owner, my_agent, head_ref,
    )
    if _cross_agent_handoff_comment_enabled():
        _post_handoff_comment(pr_number, head_ref, branch_owner, my_agent, run_subprocess)
    else:
        logger.info(
            "cross_agent_handoff_comment_suppressed pr=%d branch_owner=%s "
            "daemon_agent=%s (default off; export "
            "CODEX_OWN_PR_CROSS_AGENT_HANDOFF=1 to re-enable)",
            pr_number, branch_owner, my_agent,
        )
    # Exclude from future cycles so we don't re-comment every loop.
    try:
        add_excluded_watch_refs(state_dir, [pr_number])
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to add PR #%d to excluded watch refs: %s", pr_number, exc)


def _fetch_head_ref(
    pr_number: int,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
    record_probe_failure: Callable[[int, str], None],
) -> str | None:
    """The PR's headRefName; None (failure recorded) when ``gh`` could not say."""
    prefix = f"cross_agent_probe_failed: gh pr view headRefName lookup failed for PR #{pr_number}"
    try:
        result = run_subprocess(
            [gh_executable(), "pr", "view", str(pr_number), "--json", "headRefName", "--jq", ".headRefName"],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning(
            "Cross-agent boundary check skipped for PR #%d: gh pr view failed (%s); failing closed", pr_number, exc
        )
        record_probe_failure(pr_number, f"{prefix} ({type(exc).__name__}: {exc})")
        return None
    if result.returncode != 0:
        stderr = result.stderr.strip()[:200]
        logger.warning(
            "Cross-agent boundary check skipped for PR #%d: gh pr view exited rc=%d (%s); failing closed",
            pr_number, result.returncode, stderr,
        )
        record_probe_failure(pr_number, f"{prefix} (rc={result.returncode}: {stderr or 'no stderr'})")
        return None
    return result.stdout.strip()


def _has_watch_override(
    pr_number: int, state_dir: str, read_watch_override_refs: Callable[[str], list[int]]
) -> bool:
    """Whether the operator's durable override authorizes this PR."""
    try:
        override_refs = set(read_watch_override_refs(state_dir))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to read watch override refs for PR #%d: %s",
            pr_number,
            exc,
        )
        override_refs = set()
    return pr_number in override_refs


def _post_handoff_comment(
    pr_number: int,
    head_ref: str,
    branch_owner: str,
    my_agent: str,
    run_subprocess: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Post the ``AGENT HANDOFF`` comment; a gh failure is logged, never raised."""
    handoff_body = attribute_comment(
        f"AGENT HANDOFF: PR #{pr_number} head branch `{head_ref}` belongs to `{branch_owner}`; this "
        f"daemon is configured for `{my_agent}`. Skipping. hstack#320 cross-agent boundary.",
        agent=my_agent,
        extra=f"event=cross-agent-handoff branch_owner={branch_owner}",
    )
    try:
        comment_result = run_subprocess(
            [gh_executable(), "pr", "comment", str(pr_number), "--body", handoff_body],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if comment_result.returncode != 0:
            logger.warning(
                "Failed to post cross-agent handoff comment on PR #%d: gh pr comment exited rc=%d (%s)",
                pr_number, comment_result.returncode, comment_result.stderr.strip()[:200],
            )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        logger.warning("Failed to post cross-agent handoff comment on PR #%d: %s", pr_number, exc)
