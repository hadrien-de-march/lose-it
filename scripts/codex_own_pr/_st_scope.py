"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import shlex
import tempfile
import time
from types import ModuleType
from typing import Any

from codex_own_pr._st_config import (
    _normalize_agent_slug,
    _repo_identity,
)
from codex_own_pr._st_identity import (
    _configured_agents_for_repo,
)


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def resolve_coordinator_agent(repo_root: str, *, default: str = "coordinator") -> str:
    """Resolve the supervisor/coordinator identity for status and logs.

    The universal supervisor is a coordinator concept, not a hardcoded
    agent name. Prefer an explicitly configured coordinator-style role,
    fall back to the repo's CTO, then to the legacy daemon role. Repos
    without a configured roster still get a neutral label so status
    output can describe the supervisor without inventing a branch owner.
    """
    env_agent = _seam().canonical_agent_slug(
        repo_root, os.environ.get("OWN_PR_COORDINATOR_AGENT", "")
    )
    if env_agent:
        return env_agent

    agents, _roster = _configured_agents_for_repo(repo_root)
    for role in ("coordinator", "cto", "daemon"):
        if agents.get(role):
            return agents[role]
    return default


_AGENT_SCOPE_ENV_VAR = "OWN_PR_DAEMON_AGENT_SCOPED"


STATE_DIR_OVERRIDE_ENV_VAR = "OWN_PR_DAEMON_STATE_DIR_OVERRIDE"


def _agent_scope_identity() -> str:
    """Return the agent-scope identity (slug + optional instance), or ''.

    Single source of truth for the per-agent discriminator used by BOTH
    the state-dir/lock-path suffix (``_agent_scope_suffix``) and the
    registry ``(executor, repo_prefix, instance)`` triple
    (``DaemonConfig.agent``, populated at ``cmd_daemon_start``). Deriving
    both from one helper guarantees the registry instance is 1:1 with the
    on-disk ``state_dir`` so Phase 2c peer-enforcement never yields a
    distinct supervised child to a foreign slot (hstack#634 defect 2).

    Returns '' when ``OWN_PR_DAEMON_AGENT_SCOPED`` is unset or the agent
    slug is empty — the legacy single-daemon shape.
    """
    if os.environ.get(_AGENT_SCOPE_ENV_VAR) != "1":
        return ""
    agent = _normalize_agent_slug(os.environ.get("OWN_PR_DAEMON_AGENT", ""))
    if not agent:
        return ""
    instance = _normalize_agent_slug(
        os.environ.get("OWN_PR_DAEMON_AGENT_INSTANCE", "")
    )
    if instance:
        return f"{agent}-instance-{instance}"
    return agent


def _agent_scope_suffix() -> str:
    """Return the per-agent state-dir/lock-path suffix when scoping is active.

    Multi-agent supervisor mode (hstack#421) spawns one CHILD daemon
    per branch-owner agent identity. To preserve the repo-wide
    singleton lock invariant on a per-agent basis (without breaking
    the existing single-agent code path), the supervisor exports
    ``OWN_PR_DAEMON_AGENT_SCOPED=1`` plus ``OWN_PR_DAEMON_AGENT=<slug>``
    when forking a child. When ``OWN_PR_DAEMON_AGENT_SCOPED`` is set
    AND ``OWN_PR_DAEMON_AGENT`` resolves to a non-empty slug, the
    state-dir/lock-path digests are suffixed with the slug so two
    children (e.g. ``aelita`` + ``morpheus``) get DIFFERENT lock
    paths and DIFFERENT state dirs in the same repo.

    When the env var is unset (every legacy single-agent invocation),
    returns the empty string and the digest stays bit-for-bit
    identical to the pre-supervisor layout. That preserves running
    daemons across the rollout.

    The discriminator (agent slug + optional ``OWN_PR_DAEMON_AGENT_INSTANCE``)
    is computed by ``_agent_scope_identity`` so the state-dir suffix and the
    registry instance stay bit-for-bit aligned (hstack#634 defect 2).
    """
    identity = _agent_scope_identity()
    return f"-{identity}" if identity else ""


def _state_digest(repo_root: str) -> str:
    """Compute the per-worktree digest for daemon state."""
    real_root = os.path.realpath(repo_root)
    return hashlib.sha1(real_root.encode()).hexdigest()[:12] + _agent_scope_suffix()


def _repo_identity_digest(repo_root: str) -> str:
    """Compute the UNSCOPED per-repository identity digest.

    Derived from the repo's ``origin`` URL + git-common-dir (falling back
    to the realpath when neither resolves) so every checkout of the same
    repository — shared Dropbox checkout, claimed worktree, consumer sync
    target — maps to one stable digest. The per-agent scope suffix
    (``_agent_scope_suffix``) is appended SEPARATELY by the callers that
    need per-agent isolation; this base digest is what
    ``repo_lock_sibling_glob`` matches against to discover every
    agent-scoped sibling lock regardless of the caller's env (hstack#1049).

    Single source of truth for the identity digest, previously inlined in
    both ``_repo_lock_digest`` and ``compute_supervisor_state_path``.
    """
    real_root, origin_url, git_common_dir = _repo_identity(repo_root)
    identity_parts = [part for part in (origin_url, git_common_dir) if part]
    if not identity_parts:
        identity_parts.append(real_root)
    identity = "\n".join(identity_parts)
    return hashlib.sha1(identity.encode()).hexdigest()[:12]


def _repo_lock_digest(repo_root: str) -> str:
    """Compute the shared per-repository digest for the singleton lock."""
    return _repo_identity_digest(repo_root) + _agent_scope_suffix()


def compute_state_dir(repo_root: str) -> str:
    """Return the daemon state directory path for a given repo root.

    Per-agent scoping (hstack#421): when ``OWN_PR_DAEMON_AGENT_SCOPED=1``
    is exported AND ``OWN_PR_DAEMON_AGENT`` resolves to a non-empty slug,
    the digest carries an ``-<agent>`` suffix so multi-agent supervisor
    children can run side-by-side in the same repo without colliding on
    state-dir or repo-lock paths. The default unscoped behaviour is
    bit-for-bit identical to the pre-supervisor layout.

    ``STATE_DIR_OVERRIDE_ENV_VAR`` lets the multi-agent supervisor pin a
    child daemon to a deterministic agent-scoped state dir even if the child
    re-execs into a claimed worktree whose filesystem path differs from the
    supervisor checkout.
    """
    override = os.environ.get(STATE_DIR_OVERRIDE_ENV_VAR, "").strip()
    if override:
        return override
    digest = _state_digest(repo_root)
    segment = _seam().state_dir_segment(_seam().repo_env_prefix_for_repo(repo_root))
    return os.path.join(
        os.path.expanduser("~"), ".codex", segment, digest
    )


def compute_repo_lock_path(repo_root: str) -> str:
    """Return the repo lock file path for a given repo root.

    See ``compute_state_dir`` for the per-agent scoping contract.
    """
    digest = _repo_lock_digest(repo_root)
    segment = _seam().state_dir_segment(_seam().repo_env_prefix_for_repo(repo_root))
    return os.path.join(
        os.path.expanduser("~"),
        ".codex",
        segment,
        "repo-locks",
        f"{digest}.lock",
    )


def repo_lock_sibling_glob(repo_root: str) -> str:
    """Return a glob matching the repo lock AND its agent-scoped siblings.

    The repo-lock digest is suffixed with ``-<agent>`` when a daemon runs
    agent-scoped (``OWN_PR_DAEMON_AGENT_SCOPED=1``, hstack#421). An operator
    ``status``/``stop`` shell does NOT carry that env, so the env-derived
    ``compute_repo_lock_path`` resolves ONLY the unscoped lock and never sees
    a live agent-scoped daemon's lock — reporting it as ``daemon_pid: none``
    (hstack#1049). This pattern matches the unscoped lock (``<digest>.lock``)
    and every ``-<agent>``-suffixed sibling (``<digest>-<agent>.lock``) so the
    resolver can discover scoped daemons it did not launch. The full 12-hex
    base digest is fixed, so the trailing ``*`` only ever expands to the
    (possibly empty) agent-scope suffix — never to a different repository.
    """
    base_digest = _repo_identity_digest(repo_root)
    segment = _seam().state_dir_segment(_seam().repo_env_prefix_for_repo(repo_root))
    locks_dir = os.path.join(
        os.path.expanduser("~"), ".codex", segment, "repo-locks"
    )
    return os.path.join(locks_dir, f"{base_digest}*.lock")


def compute_supervisor_state_path(repo_root: str) -> str:
    """Return the supervisor-mode state file path for ``repo_root``.

    The supervisor file tracks the set of CHILD daemons spawned for a
    multi-agent ``--all-open --multi-agent`` start. It lives ALONGSIDE
    (not inside) any per-agent state-dir so ``daemon stop`` and
    ``daemon status`` can locate the supervisor independently of which
    child happens to be running. The path is derived from the
    UNSCOPED repo digest so the supervisor location is stable
    regardless of whether ``OWN_PR_DAEMON_AGENT_SCOPED`` happens to
    be set in the calling shell. hstack#421.
    """
    digest = _repo_identity_digest(repo_root)
    segment = _seam().state_dir_segment(_seam().repo_env_prefix_for_repo(repo_root))
    return os.path.join(
        os.path.expanduser("~"),
        ".codex",
        segment,
        "supervisors",
        f"{digest}.json",
    )


def read_supervisor_state(supervisor_path: str) -> dict[str, Any] | None:
    """Read the supervisor state JSON, if present."""
    result = _read_json(supervisor_path)
    if isinstance(result, dict):
        return result
    return None


def write_supervisor_state(
    supervisor_path: str, data: dict[str, Any]
) -> None:
    """Persist supervisor state atomically."""
    _atomic_write_json(supervisor_path, data)


def delete_supervisor_state(supervisor_path: str) -> None:
    """Delete the supervisor state file, if present."""
    try:
        os.remove(supervisor_path)
    except FileNotFoundError:
        pass


def acquire_repo_lock(
    lock_path: str, pid: int, state_dir: str, repo_root: str
) -> bool:
    """Acquire an exclusive repo lock using atomic mkdir.

    Returns True if the lock was acquired, False if already held.
    """
    try:
        os.makedirs(lock_path, exist_ok=False)
    except FileExistsError:
        return False

    write_repo_lock_metadata(lock_path, pid, state_dir, repo_root)
    return True


def write_repo_lock_metadata(
    lock_path: str, pid: int, state_dir: str, repo_root: str
) -> None:
    """Persist repo lock metadata for the owning daemon."""
    lock_data: dict[str, Any] = {
        "pid": pid,
        "state_dir": state_dir,
        "repo_root": repo_root,
        "acquired_at": time.time(),
    }
    lock_file = os.path.join(lock_path, "lock.json")
    _atomic_write_json(lock_file, lock_data)
    _write_legacy_env_file(
        os.path.join(lock_path, "lock.env"),
        {
            "repo_daemon_pid": str(pid),
            "repo_state_dir": state_dir,
            "repo_root": repo_root,
        },
    )


def _atomic_write_json(path: str, data: Any) -> None:
    """Write JSON data atomically via tempfile + os.rename."""
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.rename(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass
        raise


def _read_json(path: str) -> Any:
    """Read and parse a JSON file. Returns None if missing."""
    try:
        with open(path) as f:
            result: Any = json.load(f)
            return result
    except FileNotFoundError:
        return None


def _read_legacy_env_file(path: str) -> dict[str, str]:
    """Read a legacy shell ``key=value`` state file into a dict."""
    try:
        with open(path) as f:
            lines = f.readlines()
    except FileNotFoundError:
        return {}

    values: dict[str, str] = {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        raw_value = raw_value.strip()
        if raw_value == "":
            values[key] = ""
            continue
        try:
            parsed = shlex.split(raw_value)
        except ValueError:
            parsed = [raw_value]
        values[key] = parsed[0] if parsed else ""
    return values


def _write_legacy_env_file(path: str, values: dict[str, str]) -> None:
    """Write a legacy shell ``key=value`` file atomically."""
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)

    fd, tmp_path = tempfile.mkstemp(dir=parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            for key, value in values.items():
                f.write(f"{key}={shlex.quote(value)}\n")
        os.rename(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except FileNotFoundError:
            pass
        raise
