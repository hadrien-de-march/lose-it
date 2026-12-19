"""Resolve the ``gh`` executable to use for subprocess invocations.

When the local gh-cache proxy daemon is running, ``gh-cached`` (a
bash wrapper) routes read-only calls through the cache and forwards
mutations directly. A process with an isolated ``GH_CONFIG_DIR`` must
use direct ``gh`` because the already-running cache proxy cannot inherit
that per-daemon environment. When the wrapper is NOT installed on PATH,
callers fall back to plain ``gh`` so this module never breaks an
environment that hasn't synced the cache scripts yet.

Usage:
    from codex_own_pr._gh_cli import gh_executable
    cmd = [gh_executable(), "pr", "view", "1"]

The lookup is cached for the process lifetime; tests that need to
test both paths reset ``_RESOLVED`` directly.
"""

from __future__ import annotations

import os
import shutil

# Cache the resolved name so repeated subprocess calls don't pay the
# PATH-search cost. ``None`` means "not yet resolved"; once set, stable
# for the process. Tests that flip between ``gh`` and ``gh-cached``
# (FakeRunner-style scenarios) reset to None.
_RESOLVED: str | None = None


def gh_executable() -> str:
    """Return ``"gh-cached"`` when present on PATH, else ``"gh"``.

    A ``HSTACK_GH_CACHE_DISABLE=1`` env var forces ``"gh"`` so callers
    can opt out per-process (read-after-write consistency). Any
    ``GH_CONFIG_DIR`` also forces ``"gh"``: cache proxy subprocesses keep
    the proxy daemon's environment, not the caller's isolated config.
    """
    global _RESOLVED
    if os.environ.get("HSTACK_GH_CACHE_DISABLE") == "1" or os.environ.get(
        "GH_CONFIG_DIR"
    ):
        return "gh"
    if _RESOLVED is not None:
        return _RESOLVED
    candidate = shutil.which("gh-cached")
    _RESOLVED = "gh-cached" if candidate else "gh"
    return _RESOLVED


def reset_cache_for_tests() -> None:
    """Test-only: clear the resolved cache so a re-probe happens."""
    global _RESOLVED
    _RESOLVED = None
