"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import importlib
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

logger = logging.getLogger("codex_own_pr.daemon")


# hstack#1050: the optional ``hstack.*`` integrations (cross-daemon registry,
# gh-config isolation wrapper, fleet step) are NOT importable when
# ``codex_own_pr`` is sync-vendored into a consumer repo without the ``hstack``
# package on ``sys.path`` (e.g. QTP). A missing ``hstack`` there is an EXPECTED
# vendored-mode condition, not a per-cycle error: the daemon must degrade
# gracefully AND quietly while the deterministic fallback (bash gh-config
# helper / no registry row) still runs. ``fleet`` already models this
# (log-once + long backoff, hstack#909); this guard gives the registry and
# gh-config import sites the same once-per-process voice so repeated
# ``PRDaemon`` constructions (``daemon status`` loops, dashboard collectors,
# the daemon's own dual gh-config setup) don't re-spam the log. Genuine
# runtime failures (OSError / sqlite3.Error / …) are NOT routed here — callers
# keep logging those loudly on every occurrence.
_OPTIONAL_HSTACK_NOTICE_EMITTED: set[str] = set()


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def note_optional_hstack_unavailable(subsystem: str, exc: BaseException) -> bool:
    """Record + (once per ``subsystem`` per process) log an optional import miss.

    Returns ``True`` the first time a given ``subsystem`` is reported, ``False``
    afterwards, so a caller can emit a one-time follow-up detail without
    re-checking the set. The message names the subsystem, the underlying import
    error, and notes the deterministic vendored-mode fallback is in effect.
    hstack#1050.
    """
    first_for_subsystem = subsystem not in _OPTIONAL_HSTACK_NOTICE_EMITTED
    _OPTIONAL_HSTACK_NOTICE_EMITTED.add(subsystem)
    if first_for_subsystem:
        # WARNING-once, mirroring the fleet self-fix sidecar (hstack#909):
        # the optional-import sites fire DURING PRDaemon construction, before
        # ``setup_logging`` wires the daemon's file/stderr handlers, so an INFO
        # record would fall below logging's last-resort threshold and vanish
        # entirely. WARNING keeps a single diagnosable line (in
        # ``daemon_stderr.log`` / on a ``status`` shell's stderr) without the
        # per-cycle / per-construction spam the issue flagged.
        logger.warning(
            "%s: optional 'hstack' integration unavailable (%s); using the "
            "deterministic vendored-mode fallback. Expected when codex_own_pr "
            "is sync-vendored without the hstack package on sys.path — logged "
            "once per process. hstack#1050.",
            subsystem,
            exc,
        )
    return first_for_subsystem


def is_expected_missing_hstack(exc: ImportError) -> bool:
    """True when an optional ``hstack.*`` import miss is the EXPECTED
    vendored-mode condition: the ``hstack`` package tree simply is not on
    ``sys.path``.

    Distinguishes the failure shapes that ``except ImportError`` lumps
    together (hstack#1050 review MEDIUM, PR #1055):

    * ``ModuleNotFoundError(name='hstack')`` → the ROOT package is absent →
      EXPECTED vendored mode → degrade quietly via
      :func:`note_optional_hstack_unavailable`.
    * Anything else is a GENUINE breakage that must stay LOUD:
      - ``ModuleNotFoundError(name='hstack.registry')`` etc. — an
        installed-but-version-skewed ``hstack`` whose submodule was removed
        (#1053 review MEDIUM round 2). Python names the DEEPEST module it
        failed to resolve, so a missing submodule (root present) reports the
        submodule name, NOT ``hstack``.
      - ``ModuleNotFoundError`` for a missing transitive dependency
        (``name`` outside the ``hstack`` tree).
      - A plain ``ImportError`` like ``cannot import name 'Registry'``.
    """
    if not isinstance(exc, ModuleNotFoundError):
        return False
    # Match ONLY the ROOT package being absent — never an ``hstack.*``
    # submodule miss, which signals a broken/version-skewed install.
    return getattr(exc, "name", "") == "hstack"


def _normalize_env_prefix(raw: str) -> str:
    """Normalize a repo env-var prefix."""
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9]+", "_", raw.strip())).strip("_").upper()


def repo_env_prefix_for_repo(repo_root: str) -> str:
    """Return the repo env-var prefix declared in ``.hstack.yaml``, if any.

    Resolution order — each step independent, first non-empty wins:

      1. ``<repo_root>/.hstack.yaml`` (the passed path).
      2. ``<shared_checkout>/.hstack.yaml`` where ``<shared_checkout>``
         is resolved via ``git rev-parse --git-common-dir`` and
         taking its parent directory. This covers the linked-worktree
         case where the caller passes the worktree path (which lacks
         its own ``.hstack.yaml``) but the shared checkout holds the
         canonical config. Unlike scanning every ``*_REPO`` env var,
         this uses git's own authoritative answer for "which shared
         checkout does this worktree belong to" and never picks up a
         stray env var from a different repo in the parent shell.

    Step 2 prevents the daemon's lock-path / state-dir segment from
    collapsing to the generic ``own-pr-daemon`` shape when invoked
    from a fresh linked worktree that has no ``.hstack.yaml`` of its
    own, which would collide with the shared-repo lock segment and
    break the pool invariant. hstack#133.
    """
    config_path = Path(repo_root) / ".hstack.yaml"
    primary = _read_env_var_prefix_from_yaml(config_path)
    if primary:
        return primary

    shared_config = _shared_checkout_config_for(repo_root)
    if shared_config is not None:
        fallback = _read_env_var_prefix_from_yaml(shared_config)
        if fallback:
            return fallback

    return ""


def _read_env_var_prefix_from_yaml(config_path: Path) -> str:
    """Extract ``repo.env_var_prefix`` from a ``.hstack.yaml`` file.

    Returns empty string when:
     - the file doesn't exist (expected in the worktree-without-yaml
       case; no diagnostic needed).
     - the file exists but declares no ``repo.env_var_prefix``
       (legitimate — consumer explicitly chose to leave it blank).

    Fails loud (stderr warning) when:
     - the file exists but is unreadable (permission denied, OS
       error). Silently ignoring would let the lock-path segment
       collapse to the generic shape without a diagnostic trail.
    """
    if not config_path.is_file():
        return ""
    try:
        body = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        sys.stderr.write(
            f"codex_own_pr/state: could not read {config_path!s} while "
            f"resolving repo env_var_prefix: {exc}. Falling back to "
            "empty prefix, which will collapse the lock/state-dir "
            "segment to the generic shape — fix the file permissions "
            "or contents to preserve the repo-scoped segment.\n"
        )
        return ""
    in_repo = False
    for raw_line in body.splitlines():
        if not in_repo:
            if raw_line.strip() == "repo:":
                in_repo = True
            continue
        if raw_line and not raw_line.startswith((" ", "\t")):
            break
        match = re.match(r"^\s+env_var_prefix:\s*(.+?)\s*$", raw_line)
        if match is None:
            continue
        normalized = _normalize_env_prefix(match.group(1).strip().strip("'\""))
        if normalized:
            return normalized
    return ""


def _shared_checkout_config_for(repo_root: str) -> Path | None:
    """Return the ``.hstack.yaml`` path of the repo's shared checkout.

    Uses ``git rev-parse --git-common-dir`` to discover the shared
    ``.git`` directory; its parent is the shared checkout root. If
    ``repo_root`` is itself the shared checkout, the parent equals
    ``repo_root`` and we return that ``.hstack.yaml`` — which the
    caller has already tried, so ``_read_env_var_prefix_from_yaml``
    returns empty and the chain short-circuits cleanly.

    Returns None when:
     - ``repo_root`` has no ``.git`` entry (regular dir, not a
       checkout / linked worktree); the git subprocess would fail
       and we skip it for cheapness + to avoid polluting test
       subprocess-mocks that only expect release calls.
     - git itself errors out (``.git`` is broken, git missing).
    """
    if not os.path.exists(os.path.join(repo_root, ".git")):
        # Not a git checkout / linked worktree — no shared-checkout to
        # resolve, not an error. Silent skip is correct here.
        return None
    git_common_dir = _git_common_dir(repo_root)
    if git_common_dir is None:
        return None
    # ``--git-common-dir`` is relative to repo_root when possible.
    absolute = Path(git_common_dir)
    if not absolute.is_absolute():
        absolute = Path(repo_root) / absolute
    shared_checkout = absolute.resolve().parent
    return shared_checkout / ".hstack.yaml"


def _run_git_common_dir(repo_root: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", repo_root, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=False,
        )
    except (OSError, FileNotFoundError) as exc:
        sys.stderr.write(
            f"codex_own_pr/state: could not invoke git at {repo_root!s} while "
            f"resolving shared-checkout .hstack.yaml: {exc}. Falling back "
            "to empty prefix, which will collapse the lock/state-dir "
            "segment to the generic shape. Ensure git is on PATH and the "
            "repo_root is accessible.\n"
        )
        return None


def _git_common_dir(repo_root: str) -> str | None:
    """``git rev-parse --git-common-dir`` output; ``None`` after a named stderr warning when git fails."""
    result = _run_git_common_dir(repo_root)
    if result is None:
        return None
    if result.returncode != 0:
        sys.stderr.write(
            f"codex_own_pr/state: git rev-parse --git-common-dir failed "
            f"at {repo_root!s}: exit={result.returncode} stderr="
            f"{result.stderr.strip()!r}. Falling back to empty prefix; "
            "the shared-checkout .hstack.yaml cannot be resolved and the "
            "lock/state-dir segment will collapse to the generic shape. "
            "Fix the .git entry or run from a checkout with an intact "
            ".git link.\n"
        )
        return None
    git_common_dir = result.stdout.strip()
    if not git_common_dir:
        sys.stderr.write(
            f"codex_own_pr/state: git rev-parse --git-common-dir returned "
            f"empty output at {repo_root!s}; cannot resolve shared "
            "checkout. Falling back to empty prefix.\n"
        )
        return None
    return git_common_dir


def repo_env_prefix(repo_root: str) -> str:
    """Return the repo env-var prefix from override or ``.hstack.yaml``."""
    override = _normalize_env_prefix(os.environ.get("OWN_PR_REPO_ENV_PREFIX", ""))
    if override:
        return override
    return _seam().repo_env_prefix_for_repo(repo_root) or "HSTACK"
