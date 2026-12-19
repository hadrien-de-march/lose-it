"""``PRDaemon`` methods split out of ``daemon`` to keep both under the size cap (#1489).

Each function here is bound back into ``PRDaemon`` by name, so it runs as the same method.
"""

from __future__ import annotations

import importlib
import subprocess  # noqa: F401  # exposed as ``daemon_module.subprocess`` for test monkeypatches
from types import ModuleType
from typing import TYPE_CHECKING

from codex_own_pr.state import (
    delete_pr_state,
    remove_watch_refs,
)

if TYPE_CHECKING:
    from codex_own_pr.daemon import PRDaemon


def _seam() -> ModuleType:
    """``codex_own_pr.daemon``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.daemon")


def _check_exit_conditions(self: PRDaemon, watch_set: list[int]) -> bool:
    """Return True if daemon should exit (empty non-all-open set, or all terminal)."""
    if self._children:
        return False
    if not watch_set and not self.config.all_open:
        return True
    if not watch_set and self.config.all_open:
        return False

    # Check if all PRs in watch set are terminal
    terminal_refs: list[tuple[int, str]] = []
    for pr_number in watch_set:
        try:
            snapshot = _seam().fetch_snapshot(pr_number)
            if snapshot.is_terminal:
                terminal_refs.append((pr_number, snapshot.state))
                continue
            return False
        except Exception as exc:
            _seam().logger.warning(
                "PR #%d terminal-state check in %s failed (%s: %s); treating it as open, daemon keeps running",
                pr_number, self.config.repo_root, type(exc).__name__, exc,
            )
            return False

    for pr_number, state in terminal_refs:
        self._retire_terminal_pr(pr_number, state)

    return True


def _retire_terminal_pr(self: PRDaemon, pr_number: int, state: str) -> None:
    """Remove terminal PRs from persisted watch/state files."""
    _seam().logger.info("PR #%d is terminal (%s), retiring persisted watch/state", pr_number, state)
    remove_watch_refs(self.config.state_dir, [pr_number])
    delete_pr_state(self.config.state_dir, pr_number)
