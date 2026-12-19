"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import importlib
import os
import re
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

from codex_own_pr._st_config import (
    _degraded_followup_lookup,
    _followup_parent_head_ref,
    _normalize_agent_slug,
    followup_parent_pr_number_from_head_ref,
)
from codex_own_pr._st_env import (
    repo_env_prefix,
)


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def resolve_head_ref_owner_identity(
    head_ref: str,
    *,
    repo_root: str | None = None,
    _depth: int = 0,
    _max_depth: int = 3,
) -> str | None:
    """Resolve the owning agent identity for a PR head branch.

    Normal branches derive ownership from the prefix before the first slash.
    Deferred-MEDIUM follow-up branches (``medium-followup-from-<N>`` and the
    legacy ``<N>-medium-followup`` form) inherit ownership from the parent PR's
    head branch so the same daemon that owned the parent keeps owning the
    follow-up.

    ``worktree-home/*`` is a local worktree-slot namespace, not a PR
    ownership policy. The resolver intentionally treats it like any
    other branch prefix unless the operator explicitly maps
    ``worktree-home`` in ``repo.domain_prefixes``.

    When ``repo_root`` is provided, the prefix is canonicalized via
    ``canonical_agent_slug`` so a documented codename prefix
    (e.g. ``imu-nerona/...`` from AGENTS.md) resolves to the canonical
    role slug (e.g. ``morpheus``) instead of the raw codename — otherwise
    the cross-agent guard would skip the branch as foreign even though
    AGENTS.md documents it as the same agent (#422 review MEDIUM).
    Without ``repo_root`` the legacy ``normalize_agent_identity``
    fallback is used.

    Returns ``None`` when the follow-up-parent lookup cannot be resolved
    safely; callers should degrade open instead of treating the follow-up
    prefix as a foreign agent.
    """
    trimmed = (head_ref or "").strip()
    if not trimmed:
        return None

    parent_pr = followup_parent_pr_number_from_head_ref(trimmed)
    if parent_pr is not None:
        if _depth >= _max_depth:
            _degraded_followup_lookup(
                trimmed, parent_pr, "max recursion depth reached depth=%d max_depth=%d", _depth, _max_depth
            )
            return None
        parent_head_ref = _followup_parent_head_ref(trimmed, parent_pr)
        if parent_head_ref is None:
            return None
        return resolve_head_ref_owner_identity(
            parent_head_ref,
            repo_root=repo_root,
            _depth=_depth + 1,
            _max_depth=_max_depth,
        )
    return _owner_from_branch_prefix(trimmed, repo_root)


def _owner_from_branch_prefix(trimmed: str, repo_root: str | None) -> str | None:
    owner_slug = trimmed.split("/", 1)[0]
    if repo_root is not None:
        canonical = _seam().canonical_agent_slug(repo_root, owner_slug)
        # canonical_agent_slug returns the input-slugified form even
        # when the slug is not in the agent roster. Only return early
        # when the canonicalized value is in the registered agent set
        # — otherwise let the domain-prefix map (and the legacy
        # fallback) have a turn. Without this gate, an unmapped non-
        # agent prefix like ``cutover`` would short-circuit here and
        # never reach the domain-prefix map (#462 blocker 3).
        if canonical and _is_registered_agent(repo_root, canonical):
            return _seam().normalize_agent_identity(canonical)
    # hstack#462 blocker 3 — domain-prefix → identity allowlist.
    # Operators can declare in ``.hstack.yaml: repo.domain_prefixes``
    # that a non-agent prefix (e.g. ``cutover``, ``migration``) is
    # owned by a specific canonical agent. The map widens the trust
    # boundary ONLY for prefixes the operator explicitly blesses;
    # unmapped prefixes still fall through to the legacy
    # ``normalize_agent_identity`` path (which treats them as
    # foreign for the cross-agent guard). The map is stored in
    # version control so PR authors cannot widen the boundary by
    # editing per-PR fragments — every entry is auditable in git.
    if repo_root is not None:
        mapped = _repo_domain_prefix_owner(repo_root, owner_slug)
        if mapped:
            return _seam().normalize_agent_identity(mapped)
    owner = _seam().normalize_agent_identity(owner_slug)
    return owner or None


def _is_registered_agent(repo_root: str, candidate: str) -> bool:
    """Return True iff ``candidate`` (already canonicalized) appears
    in the consumer's agent roster — either as a value in the
    ``agents:`` map of ``.hstack.yaml`` or as a documented codename
    in ``AGENTS.md``. The check is what gates the early-return in
    ``resolve_head_ref_owner_identity``: the domain-prefix map only
    gets a turn when the prefix is NOT a registered agent."""
    if not candidate:
        return False
    canon = _normalize_agent_slug(candidate)
    if not canon:
        return False
    agents, roster = _configured_agents_for_repo(repo_root)
    roster_set = {*agents.values(), *roster}
    if canon in roster_set:
        return True
    aliases = _documented_agent_aliases(repo_root, set(roster_set))
    return canon in aliases or canon in aliases.values()


def _repo_domain_prefix_owner(repo_root: str, prefix: str) -> str:
    """Return the canonical agent that owns ``prefix`` per the
    ``repo.domain_prefixes`` map in ``.hstack.yaml``, or empty string
    when the prefix is not declared. The map shape is::

        repo:
          domain_prefixes:
            cutover: morpheus
            migration: morpheus
            feat: aelita

    Each value is run through ``canonical_agent_slug`` so a
    documented codename (``cutover: imu-nerona``) is canonicalized
    to its role slug (``morpheus``) before the cross-agent guard
    sees it. Without that canonicalization, an operator who
    declared the codename would surprise the cross-agent boundary
    on every cycle.
    """
    config_path = Path(repo_root) / ".hstack.yaml"
    if not config_path.is_file():
        return ""
    target_normalized = (prefix or "").strip().lower()
    if not target_normalized:
        return ""
    for key, value in _domain_prefix_entries(config_path.read_text(encoding="utf-8")):
        if key != target_normalized:
            continue
        canonical = _seam().canonical_agent_slug(repo_root, value)
        if canonical:
            return canonical
        return _normalize_agent_slug(value)
    return ""


def _domain_prefix_entries(text: str) -> Iterator[tuple[str, str]]:
    """``(lower-cased key, unquoted value)`` for each line of ``repo.domain_prefixes``, in file order.

    Stops at the first line that leaves the ``repo:`` block or dedents out of the map.
    """
    in_repo = False
    in_domain_prefixes = False
    expected_prefix_indent: int | None = None
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        leading = len(raw_line) - len(raw_line.lstrip(" \t"))
        if not in_repo:
            in_repo = stripped == "repo:"
            continue
        if leading == 0:
            return
        if not in_domain_prefixes:
            if stripped == "domain_prefixes:":
                in_domain_prefixes = True
                expected_prefix_indent = None
            continue
        if expected_prefix_indent is None:
            expected_prefix_indent = leading
        elif leading < expected_prefix_indent:
            return
        match = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.+?)\s*$", raw_line)
        if match is not None:
            yield match.group(1).strip().lower(), match.group(2).strip().strip("'\"")


def _configured_agents_for_repo(repo_root: str) -> tuple[dict[str, str], list[str]]:
    """Return configured agent role mappings plus roster order from ``.hstack.yaml``."""
    config_path = Path(repo_root) / ".hstack.yaml"
    if not config_path.is_file():
        return {}, []

    agents: dict[str, str] = {}
    roster: list[str] = []
    in_agents = False
    for raw_line in config_path.read_text(encoding="utf-8").splitlines():
        if not in_agents:
            if raw_line.strip() == "agents:":
                in_agents = True
            continue
        if raw_line and not raw_line.startswith((" ", "\t")):
            break
        match = re.match(r"^\s+([A-Za-z0-9_-]+):\s*(.+?)\s*$", raw_line)
        if match is None:
            continue
        key = match.group(1)
        value = _normalize_agent_slug(match.group(2).strip().strip("'\""))
        if not value or value == "{}":
            continue
        agents[key] = value
        roster.append(value)
    return agents, roster


def _documented_agent_aliases(repo_root: str, roster: set[str]) -> dict[str, str]:
    """Map AGENTS.md display names and codenames to canonical branch-owner slugs.

    The fast-path branch-prefix scheme requires that the prefix in a branch
    name matches the daemon's canonical slug. AGENTS.md is the consumer-side
    source of truth that connects display names, codenames, and the
    slash-command slugs that the daemon's ``.hstack.yaml`` agents block uses.
    This helper reads the standard markdown table and returns
    ``{alias -> canonical_slug}`` so a raw identity from any of those columns
    can be resolved to the daemon's own slug. Used as the fast-path lookup
    before ``resolve_head_ref_owner_identity`` has to walk a parent PR via
    ``gh pr view`` (hstack#PR-D / QTP#1738).
    """
    agents_path = Path(repo_root) / "AGENTS.md"
    if not agents_path.is_file():
        return {}

    aliases: dict[str, str] = {}
    in_table = False
    for raw_line in agents_path.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not in_table:
            if stripped == "| Agent | Codename | Role | Slash Command |":
                in_table = True
            continue
        if not stripped:
            break
        if stripped.startswith("|-------"):
            continue
        if not stripped.startswith("|"):
            break
        cells = [cell.replace("`", "").replace("*", "").strip() for cell in stripped.strip("|").split("|")]
        if len(cells) < 4:
            continue
        slash_slug = _normalize_agent_slug(cells[3].lstrip("/"))
        if not slash_slug or (roster and slash_slug not in roster):
            continue
        for candidate in (cells[0], cells[1], cells[3], cells[3].lstrip("/")):
            alias = _normalize_agent_slug(candidate)
            if alias:
                aliases[alias] = slash_slug
    return aliases


def _canonical_agent_slug(repo_root: str, raw: str) -> str:
    """Resolve a raw agent identity to the repo's canonical branch-owner slug.

    Resolution order:
      1. Normalize the raw input to slug shape (lowercase, hyphenated).
      2. If it already matches a configured roster entry, return it as-is.
      3. Look it up in the AGENTS.md alias table (display name / codename /
         slash-command columns map to the canonical slash slug).
      4. Otherwise return the normalized input unchanged so callers can still
         see what was attempted.
    """
    slug = _normalize_agent_slug(raw)
    if not slug:
        return ""

    _, roster = _configured_agents_for_repo(repo_root)
    roster_set = set(roster)
    if slug in roster_set:
        return slug

    aliases = _documented_agent_aliases(repo_root, roster_set)
    return aliases.get(slug, slug)


def canonical_agent_slug(repo_root: str, raw: str) -> str:
    """Public wrapper for repo-aware agent canonicalization."""
    return _canonical_agent_slug(repo_root, raw)


def repo_env_var_name(repo_root: str, suffix: str) -> str:
    """Return ``<PREFIX>_<SUFFIX>`` for the repo."""
    return f"{repo_env_prefix(repo_root)}_{suffix}"


def repo_env_var_value(repo_root: str, suffix: str) -> str:
    """Return the repo-scoped env-var value for ``suffix``."""
    return os.environ.get(repo_env_var_name(repo_root, suffix), "")


def state_dir_segment(env_var_prefix: str) -> str:
    """Return the daemon state dir segment for the current repo prefix."""
    if env_var_prefix:
        return f"{env_var_prefix.lower()}-pr-daemon"
    return "own-pr-daemon"


def daemon_env_namespace(env_var_prefix: str) -> str:
    """Return the runtime env-var namespace for daemon-owned processes."""
    return env_var_prefix or "OWN_PR"


def runtime_token_prefix(env_var_prefix: str) -> str:
    """Return the per-child runtime token prefix."""
    if env_var_prefix:
        return f"{env_var_prefix.lower()}-own-pr-runtime"
    return "own-pr-runtime"


def resolve_daemon_agent(repo_root: str, *, default: str = "codex") -> str:
    """Resolve the worktree-claim agent from ``.hstack.yaml`` or env overrides.

    Pass ``default=""`` (or any other sentinel) to distinguish callers
    that need to fail-loud when no explicit identity is configured
    (#422 review MEDIUM). ``codex-fix-issue.sh`` refuses to open a
    branch under the implicit ``codex`` last-resort fallback because
    the cross-agent boundary then treats the same fallback as
    foreign and refuses to own the resulting PR. The historical
    default remains ``"codex"`` for the daemon's own worktree-claim
    path, which has always tolerated that fallback.
    """
    env_agent = _seam().canonical_agent_slug(repo_root, os.environ.get("OWN_PR_DAEMON_AGENT", ""))
    if env_agent:
        return env_agent

    agents, roster = _configured_agents_for_repo(repo_root)

    for role in ("daemon", "cto"):
        if agents.get(role):
            return agents[role]
    inferred_agent = _normalize_agent_slug(
        re.sub(r"-\d+$", "", os.path.basename(os.path.realpath(repo_root)))
    )
    if inferred_agent and inferred_agent in roster:
        return inferred_agent
    if roster:
        return roster[0]
    return default
