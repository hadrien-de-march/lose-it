"""Worktree-claim agent resolution and shared-repo-root probing.

Extracted from ``child.py`` as part of the bulk-shorten sweep. The behavior
is byte-identical to the prior in-line implementation; only the file
location changed. Public re-exports live on ``codex_own_pr.child``.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from codex_own_pr._child_runtime import ChildRuntimeIntegrityError
from codex_own_pr.state import (
    repo_env_var_name,
    repo_env_var_value,
)


def _normalize_agent_slug(raw: str) -> str:
    """Normalize a worktree agent slug to the shell-script format."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", raw.strip().lower())).strip("-")


def _configured_agents_for_repo(repo_root: str) -> list[str]:
    """Return configured worktree agents from env or ``.hstack.yaml``."""
    raw_agents = os.environ.get("HSTACK_WORKTREE_AGENTS", "")
    if raw_agents.strip():
        agents = [
            _normalize_agent_slug(token)
            for token in raw_agents.split(",")
            if _normalize_agent_slug(token)
        ]
        return agents

    config_path = Path(repo_root) / ".hstack.yaml"
    if not config_path.is_file():
        return []
    return _agents_from_config(config_path)


def _agents_from_config(config_path: Path) -> list[str]:
    """Parse the ``agents:`` mapping values out of ``.hstack.yaml``."""
    agents: list[str] = []
    in_agents = False
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        if not in_agents:
            if raw_line.strip() == "agents:":
                in_agents = True
            continue

        if raw_line and not raw_line.startswith((" ", "\t")):
            break

        match = re.match(r"^\s{2}[A-Za-z0-9_-]+:\s*(.+?)\s*$", raw_line)
        if match is None:
            continue
        value = match.group(1).strip().strip("'\"")
        if value == "{}":
            continue
        normalized = _normalize_agent_slug(value)
        if normalized:
            agents.append(normalized)
    return agents


def _claim_agent(repo_root: str) -> str:
    """Resolve the worktree-claim agent without baking in repo-specific names."""
    env_agent = _normalize_agent_slug(os.environ.get("OWN_PR_DAEMON_AGENT", ""))
    if env_agent:
        return env_agent

    inferred_agent = _normalize_agent_slug(
        re.sub(r"-\d+$", "", os.path.basename(os.path.realpath(repo_root)))
    )
    configured_agents = _configured_agents_for_repo(repo_root)

    if inferred_agent and inferred_agent in configured_agents:
        return inferred_agent
    if configured_agents:
        return configured_agents[0]
    if inferred_agent:
        return inferred_agent
    return "codex"


def _claim_agent_for_pr(pr_number: int, repo_root: str) -> str:
    """Return a PR-scoped claim agent for own-PR child worktrees.

    The configured role agent (for example ``imu-nerona``) may also be a
    long-lived Claude/Codex home worktree. If an own-PR child claims that
    same agent directly, ``worktree-claim.sh`` resets
    ``worktree-home/<agent>`` and can collide with the existing linked
    worktree branch. Namespace own-PR children by PR number so their
    worktree-home branches and paths are distinct from shared role slots.
    """
    base_agent = _claim_agent(repo_root)
    return _normalize_agent_slug(f"own-pr-{base_agent}-pr-{pr_number}")


def _shared_repo_root(repo_root: str) -> str:
    """Resolve the canonical shared checkout root for the current worktree."""
    configured_root = repo_env_var_value(repo_root, "REPO")
    if configured_root:
        return configured_root
    return _shared_root_from_git_dir(repo_root, _git_common_dir(repo_root))


def _git_common_dir(repo_root: str) -> str:
    """``git rev-parse --git-common-dir`` for ``repo_root``; raise when unresolvable."""
    try:
        result = subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        raise ChildRuntimeIntegrityError(
            "Unable to resolve the shared repository root for the own-pr child: "
            f"set {repo_env_var_name(repo_root, 'REPO')} or run from a linked worktree."
        ) from exc

    git_common_dir = result.stdout.strip()
    if not git_common_dir:
        raise ChildRuntimeIntegrityError(
            "Unable to resolve the shared repository root for the own-pr child: "
            f"'git rev-parse --git-common-dir' returned an empty path for {repo_root}."
        )
    return git_common_dir


def _shared_root_from_git_dir(repo_root: str, git_common_dir: str) -> str:
    """The shared checkout owning ``git_common_dir``; refuse the worktree itself."""
    shared_git_dir = os.path.realpath(os.path.join(repo_root, git_common_dir))
    if os.path.basename(shared_git_dir) != ".git":
        raise ChildRuntimeIntegrityError(
            "Unable to resolve the shared repository root for the own-pr child: "
            f"git common dir {shared_git_dir} does not point at a shared checkout .git directory."
        )

    shared_repo_root = os.path.dirname(shared_git_dir)
    if os.path.realpath(shared_repo_root) == os.path.realpath(repo_root):
        raise ChildRuntimeIntegrityError(
            "Refusing to launch an own-pr child from the current worktree as if it were the shared "
            "checkout. Export the repo-scoped REPO env var or start from a linked worktree."
        )
    return shared_repo_root
