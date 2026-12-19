"""Split out of child to keep both under the size cap (#1489); child re-exports these names."""

from __future__ import annotations

import os

from codex_own_pr import _child_runtime as _runtime_module  # noqa: F401
from codex_own_pr import _child_salvage as _salvage_module  # noqa: F401
from codex_own_pr import _child_timeouts as _timeouts_module  # noqa: F401
from codex_own_pr._child_claim import (
    _claim_agent,  # noqa: F401 - preserved monkeypatch seam
    _configured_agents_for_repo,  # noqa: F401 - preserved monkeypatch seam
    _normalize_agent_slug,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr._child_runtime import (
    _parse_runtime_pid_tokens,  # noqa: F401 - preserved monkeypatch seam
    _release_claimed_worktree,  # noqa: F401 - preserved monkeypatch seam
    _runtime_exit_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_pid_path,  # noqa: F401 - preserved monkeypatch seam
    _runtime_state_path,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr._child_stop import (
    _first_existing_file,
)
from codex_own_pr._child_timeouts import (
    _extract_exit_code,  # noqa: F401 - preserved monkeypatch seam
    _make_outcome,  # noqa: F401 - preserved monkeypatch seam
    _wait_exit_code,  # noqa: F401 - preserved monkeypatch seam
    )
from codex_own_pr.state import (
    repo_env_var_value,
)


def _resolve_executing_runner_path(worktree_root: str) -> str | None:
    """Walk the runner-resolution chain that ``_child_salvage`` builds
    and return the bash file that will actually execute the per-PR
    ownership logic — i.e. the file that needs to read
    ``OWN_PR_DAEMON_ENGINE`` for the engine flag to take effect.

    Resolution order matches ``_child_salvage._build_shell_command``:

    1. Pick the wrapper script ``scripts/codex-own-pr.sh`` from the
       worktree first, the prefix-scoped ``<PREFIX>_REPO`` shared
       checkout second (per #82 fallback).
    2. If the wrapper is the thin Python shim
       (``exec python3 -m codex_own_pr run``), the actual exec happens
       through ``_compat_script_path`` which prefers the worktree's
       ``scripts/legacy/codex-own-pr.sh.bak``, then the shared
       checkout's copy — return whichever exists.
    3. If the wrapper is the OLD pre-split combined runner (no Python
       shim, no ``.bak``), the wrapper IS the executing bash — return
       it directly.

    Returns ``None`` when no runner is found anywhere; the caller's
    spawn path will surface a different error in that case.
    """
    # Honor the per-repo ``<PREFIX>_REPO`` env var declared in the
    # consuming repo's ``.hstack.yaml`` (e.g. ``LOSEIT_REPO``,
    # ``LOSEIT_REPO``) instead of hard-coding ``HSTACK_REPO``. The
    # downstream consumers each carry their own shared-checkout env
    # var; hard-coding ``HSTACK_REPO`` made this probe refuse
    # ``--engine claude`` on non-hstack repos with a thin worktree
    # wrapper and only the shared ``.bak``, even when the shared
    # runner DOES support the env var. (#451 round-4 review MEDIUM.)
    shared_root = repo_env_var_value(worktree_root, "REPO") or ""
    candidates = [os.path.join(worktree_root, "scripts", "codex-own-pr.sh")]
    if shared_root:
        candidates.append(os.path.join(shared_root, "scripts", "codex-own-pr.sh"))
    wrapper = _first_existing_file(candidates)
    if wrapper is None:
        return None
    try:
        with open(wrapper, encoding="utf-8") as f:
            wrapper_content = f.read()
    except OSError:
        return None
    is_python_wrapper = (
        "codex_own_pr run" in wrapper_content
        or "python3 -m codex_own_pr" in wrapper_content
    )
    if not is_python_wrapper:
        return wrapper
    # Probe both the installed layout (``scripts/legacy/*.bak``) and the
    # source-checkout layout (``templates/scripts/legacy/*.bak``). A
    # fresh ``~/ClaudeWorktrees/HStack`` worktree only carries the
    # ``templates/`` copy until the consumer renders the scripts —
    # without the templates fallback the daemon child cycles into a
    # missing preserved-runner error (hstack#913).
    legacy_candidates = [
        os.path.join(root, *layout, "legacy", "codex-own-pr.sh.bak")
        for root in ([worktree_root, shared_root] if shared_root else [worktree_root])
        for layout in (("scripts",), ("templates", "scripts"))
    ]
    return _first_existing_file(legacy_candidates) or wrapper


_ENGINE_DISPATCH_MARKER = "# hstack-engine-dispatch-marker:v1"


def _runner_supports_engine_env(worktree_root: str) -> bool:
    """Return True iff the bash file that will actually execute
    carries the explicit canonical-author marker
    ``# hstack-engine-dispatch-marker:v1`` declaring engine-flag
    support. The marker is a unique magic string that the canonical
    ``.bak`` author writes ONCE next to the engine ``case`` block;
    stale pre-#450 ``.bak`` files do not carry it.

    Why a literal-marker check, not semantic inference: every prior
    matcher (substring, then regex) had a false-pass shape — comments
    and log strings can mimic any text-based dispatch signal we tried
    to grep for (#451 review rounds 5–6 mapped two such shapes). The
    only reliable signal is an EXPLICIT GROUND-TRUTH CLAIM by the
    canonical-bash author: a unique marker that operators do not
    accidentally type, that the probe greps for as a literal, and
    that we version (``:v1``, ``:v2``, …) in lock-step with the
    engine-dispatch contract if it ever changes shape. This redesign
    came out of the round-6 USER DECISION REQUIRED escalation,
    option A. Single deterministic check via
    ``_resolve_executing_runner_path``."""
    runner_path = _resolve_executing_runner_path(worktree_root)
    if runner_path is None:
        return False
    try:
        with open(runner_path, encoding="utf-8") as f:
            content = f.read()
    except OSError:
        return False
    return _ENGINE_DISPATCH_MARKER in content
