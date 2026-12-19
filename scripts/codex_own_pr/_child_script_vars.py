"""The values interpolated into the own-pr child shell script (see ``_child_salvage``)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ScriptVars:
    """Every name the child shell script's parts interpolate, computed once by ``_build_shell_command``."""

    pr_number: int
    claim_agent: str
    claim_token_segment: str
    escaped_claim_script: str
    escaped_lease_script: str
    escaped_pr_number: str
    escaped_shared_repo_root: str
    escaped_shared_runner_script: str
    escaped_worktree_root: str
    repo_claim_token_var: str
    repo_runtime_state_var: str
    repo_worktree_root_var: str
    shared_repo_export: str
