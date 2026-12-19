"""Auto-claim worktree-slot helpers for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
The daemon ``run_loop`` calls these helpers via the re-exports on
``codex_own_pr.daemon``; tests reach in directly via
``daemon_module._heartbeat_startup_claim`` / ``_release_startup_claim``
/ ``_resolve_claim_script_for_release`` / ``_AUTOCLAIM_ENV``.
"""

from __future__ import annotations

import os
import subprocess

from codex_own_pr.state import repo_env_prefix_for_repo, repo_env_var_name

_AUTOCLAIM_ENV = "OWN_PR_DAEMON_AUTOCLAIMED"
# Mirror the env-var names from ``_cli_worktree``; kept here to avoid
# a cross-module import cycle. The CLI auto-claim path sets these at
# claim time so any release/heartbeat invocation can target the EXACT
# helper + pool the claim ran against, even when the daemon's current
# env has drifted (operator changed $<PREFIX>_WORKTREE_ROOT mid-run,
# re-exec landed in a worktree whose ``scripts/worktree-claim.sh``
# resolves a different env-prefix / repo_slug default, …). Without
# this, release scans the wrong pool → "No matching slot found".
# hstack#912.
_AUTOCLAIM_SCRIPT_ENV = "OWN_PR_DAEMON_AUTOCLAIM_SCRIPT"
_AUTOCLAIM_REPO_ENV = "OWN_PR_DAEMON_AUTOCLAIM_REPO"
_AUTOCLAIM_WORKTREE_ROOT_ENV = "OWN_PR_DAEMON_AUTOCLAIM_WORKTREE_ROOT"


def _resolve_claim_script_for_release(repo_root: str) -> str:
    """Return the best available ``worktree-claim.sh`` path.

    hstack#912: prefer the EXACT claim_script path persisted at
    auto-claim time over any re-derivation.

    Fallback chain (legacy compat for callers that never saw auto-
    claim's persistence): ``<repo_root>/scripts/worktree-claim.sh``,
    then ``<<PREFIX>_REPO>/scripts/worktree-claim.sh`` (same shape as
    hstack#82 / #85 / #98). Returns empty string when none exist so
    callers can early-return without raising.
    """
    persisted = os.environ.get(_AUTOCLAIM_SCRIPT_ENV, "")
    if persisted:
        if os.path.isfile(persisted):
            return persisted
        # hstack#912 (review MEDIUM): ``OWN_PR_DAEMON_AUTOCLAIM_SCRIPT``
        # being set means this EXACT helper existed at claim time and
        # the slot lives in whatever pool that helper resolves to.
        # Silently falling back to an env-derived helper would risk
        # releasing through a different one and scanning the wrong
        # pool. Fail loud naming the missing path so the operator can
        # recover the leaked slot manually.
        raise RuntimeError(
            f"Persisted auto-claim helper at {persisted!r} "
            f"(via ${_AUTOCLAIM_SCRIPT_ENV}) is missing. The slot the "
            "daemon's startup claim wrote against THIS helper may be "
            "leaked — restore the file or run "
            f"'bash <orig_claim_script> release <slot> --force' from "
            "the original shared checkout."
        )
    primary = os.path.join(repo_root, "scripts", "worktree-claim.sh")
    if os.path.isfile(primary):
        return primary
    shared_repo = os.environ.get(repo_env_var_name(repo_root, "REPO"), "")
    if shared_repo:
        fallback = os.path.join(shared_repo, "scripts", "worktree-claim.sh")
        if os.path.isfile(fallback):
            return fallback
    return ""


def _release_subprocess_env(repo_root: str) -> dict[str, str]:
    """Build the env for an auto-claim release/heartbeat subprocess.

    Override ``HSTACK_REPO`` / ``<PREFIX>_REPO`` and ``HSTACK_WORKTREE_ROOT``
    / ``<PREFIX>_WORKTREE_ROOT`` with the values captured at auto-claim
    time so the script resolves the SAME pool the claim wrote into.
    hstack#912.
    """
    env = dict(os.environ)
    persisted_repo = os.environ.get(_AUTOCLAIM_REPO_ENV, "")
    persisted_root = os.environ.get(_AUTOCLAIM_WORKTREE_ROOT_ENV, "")
    if persisted_repo:
        env["HSTACK_REPO"] = persisted_repo
        env_var_prefix = repo_env_prefix_for_repo(persisted_repo)
        if env_var_prefix:
            env[f"{env_var_prefix}_REPO"] = persisted_repo
    if persisted_root:
        env["HSTACK_WORKTREE_ROOT"] = persisted_root
        prefix_source = persisted_repo or repo_root
        env_var_prefix = repo_env_prefix_for_repo(prefix_source)
        if env_var_prefix:
            env[f"{env_var_prefix}_WORKTREE_ROOT"] = persisted_root
    return env


def _heartbeat_startup_claim(repo_root: str) -> None:
    """Refresh the auto-claimed startup worktree slot, if this daemon owns one.

    A failed heartbeat means the worktree-claim helper rejected the
    refresh: stale lock metadata, slot reassignment, filesystem error,
    or a broken claim script. Per CLAUDE.md fail-loud rule, raise
    ``RuntimeError`` with the full subprocess context — the daemon
    cannot continue claiming PRs against a slot it no longer owns
    without the operator noticing the divergence. KLLM consumer-patch
    backport.
    """
    slot = _owned_startup_slot(repo_root)
    if slot is None:
        return
    claim_script = _require_claim_script(repo_root, slot)
    result = subprocess.run(
        ["bash", claim_script, "touch-heartbeat", slot],
        capture_output=True,
        text=True,
        check=False,
        env=_release_subprocess_env(repo_root),
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to refresh own-pr daemon startup worktree claim: "
            f"command='bash {claim_script} touch-heartbeat {slot}' "
            f"exit_code={result.returncode} stdout={result.stdout!r} "
            f"stderr={result.stderr!r}"
        )


def _release_startup_claim(repo_root: str) -> None:
    """Release the auto-claimed startup worktree slot on daemon shutdown.

    A failed release leaks the claimed slot (same root cause as
    hstack#98 for the child path). Raise ``RuntimeError`` with the
    full subprocess context so the operator sees the leaked slot
    immediately instead of discovering it via pool-exhaustion
    cascades on the next daemon launch. KLLM consumer-patch backport.
    """
    slot = _owned_startup_slot(repo_root)
    if slot is None:
        return
    claim_script = _require_claim_script(repo_root, slot)
    result = subprocess.run(
        ["bash", claim_script, "release", slot],
        capture_output=True,
        text=True,
        check=False,
        env=_release_subprocess_env(repo_root),
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"Failed to release own-pr daemon startup worktree claim: "
            f"command='bash {claim_script} release {slot}' "
            f"exit_code={result.returncode} stdout={result.stdout!r} "
            f"stderr={result.stderr!r}"
        )


def _owned_startup_slot(repo_root: str) -> str | None:
    """The startup worktree slot this daemon auto-claimed, or None when it claimed none."""
    if os.environ.get(_AUTOCLAIM_ENV) != "1":
        return None
    slot = os.environ.get(repo_env_var_name(repo_root, "WORKTREE_SLOT"), "")
    if not slot:
        return None
    return slot


def _require_claim_script(repo_root: str, slot: str) -> str:
    """The worktree-claim.sh that can release/heartbeat ``slot``; raises naming both tried paths."""
    claim_script = _resolve_claim_script_for_release(repo_root)
    if not claim_script:
        # The daemon DID auto-claim (``_AUTOCLAIM_ENV == "1"`` and a
        # slot env var is present), so a worktree-claim.sh existed at
        # claim time. Its absence at release/heartbeat time is a real
        # filesystem anomaly — fail loud with the slot name and both
        # attempted paths so the operator can recover the leaked slot
        # manually instead of chasing pool-exhaustion cascades on the
        # next daemon launch. hstack#111b.
        primary = os.path.join(repo_root, "scripts", "worktree-claim.sh")
        shared_repo = os.environ.get(repo_env_var_name(repo_root, "REPO"), "")
        fallback = (
            os.path.join(shared_repo, "scripts", "worktree-claim.sh")
            if shared_repo else "<no <PREFIX>_REPO env set>"
        )
        raise RuntimeError(
            "Cannot resolve worktree-claim.sh for daemon startup-claim "
            f"release/heartbeat on slot {slot!r}: tried primary "
            f"{primary!r} and shared-checkout fallback {fallback!r}. "
            "Slot may be leaked — manually run 'bash <claim_script> "
            f"release {slot}' from a checkout that has the script."
        )
    return claim_script
