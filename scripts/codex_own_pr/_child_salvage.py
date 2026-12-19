"""Shell-script generator for the own-pr child process — including the
salvage-push trap and its sole-merge-parent / sidecar checks.

Extracted from ``child.py`` as part of the bulk-shorten sweep. The shell
script body is byte-identical to the prior in-line implementation; the
salvage trap's multi-round review history (hstack#297, hstack#337,
QTP #1602/#1693) explicitly forbids any regression so the structure is
preserved verbatim.

The script text itself lives in the ``_child_script_<n>`` modules as ordered
part functions (split only to meet the size caps, #1489); this module resolves
the interpolated values once (:class:`ScriptVars`) and joins the parts.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable

from codex_own_pr import _child_script_1, _child_script_2, _child_script_3
from codex_own_pr._child_claim import _claim_agent_for_pr, _shared_repo_root
from codex_own_pr._child_script_vars import ScriptVars
from codex_own_pr.state import (
    daemon_env_namespace,
    repo_env_prefix_for_repo,
    repo_env_var_value,
    state_dir_segment,
)

# The child shell script, in order; see the ``_child_script_<n>`` modules.
_SCRIPT_PARTS = (
    *_child_script_1.PARTS,
    *_child_script_2.PARTS,
    *_child_script_3.PARTS,
)


def _build_shell_command(
    pr_number: int,
    repo_root: str,
    extra_instructions: str = "",
    *,
    claim_agent_for_pr: Callable[[int, str], str] | None = None,
    shared_repo_root_resolver: Callable[[str], str] | None = None,
) -> str:
    """Build the shell script to run inside the child process."""
    claim_agent_resolver = claim_agent_for_pr or _claim_agent_for_pr
    shared_repo_root_fn = shared_repo_root_resolver or _shared_repo_root
    claim_agent = claim_agent_resolver(pr_number, repo_root)
    script_vars = _script_vars(pr_number, repo_root, claim_agent, shared_repo_root_fn)
    child_command = "".join(part(script_vars) for part in _SCRIPT_PARTS)
    if extra_instructions:
        child_command += " " + shlex.quote(extra_instructions)
    child_command += (
        " &\n"
        "runner_pid=$!\n"
        'printf "%s\\n" "$runner_pid" > "$runner_pid_file"\n'
        'wait "$runner_pid"\n'
    )
    return child_command


def _worktree_root(repo_root: str, repo_worktree_root_var: str) -> str:
    return (
        os.environ.get(repo_worktree_root_var)
        or repo_env_var_value(repo_root, "WORKTREE_ROOT")
        or os.path.dirname(repo_root)
    )


def _script_vars(
    pr_number: int, repo_root: str, claim_agent: str, shared_repo_root_fn: Callable[[str], str]
) -> ScriptVars:
    """Resolve every value the script parts interpolate, each shell-quoted where it lands in a command."""
    env_var_prefix = repo_env_prefix_for_repo(repo_root)
    namespace = daemon_env_namespace(env_var_prefix)
    repo_worktree_root_var = f"{namespace}_WORKTREE_ROOT"
    repo_root_var = f"{env_var_prefix}_REPO" if env_var_prefix else ""
    repo_claim_token_var = f"{namespace}_CLAIM_TOKEN"
    claim_token_segment = state_dir_segment(env_var_prefix)
    shared_repo_root = shared_repo_root_fn(repo_root)
    escaped_shared_repo_root = shlex.quote(shared_repo_root)
    # The shared-checkout fallback for the child runner shell wrapper mirrors the
    # fallback cli.py already performs for the ``codex_own_pr`` Python package when
    # the claimed worktree's base (typically ``origin/main``) predates the own-pr
    # adoption. Without it the child crashes with ``No such file or directory`` on
    # ``$WORKTREE_PATH/scripts/codex-own-pr.sh`` even though the invoking shared
    # checkout carries the script. See hstack#82.
    return ScriptVars(
        pr_number=pr_number,
        claim_agent=claim_agent,
        claim_token_segment=claim_token_segment,
        escaped_claim_script=shlex.quote(os.path.join(shared_repo_root, "scripts", "worktree-claim.sh")),
        escaped_lease_script=shlex.quote(os.path.join(shared_repo_root, "scripts", "pr-writer-lease.py")),
        escaped_pr_number=shlex.quote(str(pr_number)),
        escaped_shared_repo_root=escaped_shared_repo_root,
        escaped_shared_runner_script=shlex.quote(os.path.join(shared_repo_root, "scripts", "codex-own-pr.sh")),
        escaped_worktree_root=shlex.quote(_worktree_root(repo_root, repo_worktree_root_var)),
        repo_claim_token_var=repo_claim_token_var,
        repo_runtime_state_var=f"{namespace}_RUNTIME_STATE_PATH",
        repo_worktree_root_var=repo_worktree_root_var,
        shared_repo_export=f"export {repo_root_var}={escaped_shared_repo_root}\n" if repo_root_var else "",
    )
