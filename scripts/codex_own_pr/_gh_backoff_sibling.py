"""``gh_backoff`` for the codex_own_pr package, loaded from the synced sibling beside the package.

The package runs off a bare PYTHONPATH in consumers (``scripts/codex_own_pr`` only), so a top-level
``import gh_backoff`` fails there and took the whole package down with it (#6676 merged it into ``_pwl_run``;
``test_the_package_imports_its_sibling_grammar_without_templates_scripts_on_the_path`` caught it on main).
``hstack sync`` lays ``scripts/gh_backoff.py`` beside this package, and that file is the one this package is
versioned with. It is loaded on FIRST USE, so importing the package never needs it, and under a PRIVATE module
name, so an unrelated top-level ``gh_backoff`` in the consuming repository is never picked up (the same rule as
``_daemon_defer_signoff._import_operator_signoff``).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

MODULE_NAME = "codex_own_pr._gh_backoff_sibling_module"
SIBLING = Path(__file__).resolve().parent.parent / "gh_backoff.py"


def gh_backoff() -> ModuleType:
    """The synced ``scripts/gh_backoff.py``; a missing or unloadable sibling raises naming the path and the fix."""
    loaded = sys.modules.get(MODULE_NAME)
    if loaded is not None:
        return loaded
    spec = importlib.util.spec_from_file_location(MODULE_NAME, SIBLING)
    if not SIBLING.is_file() or spec is None or spec.loader is None:
        raise ImportError(
            f"codex_own_pr needs the synced sibling {SIBLING} (hstack `scripts` template group); "
            "run `hstack sync` to restore it"
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except BaseException as exc:
        sys.modules.pop(MODULE_NAME, None)
        if not isinstance(exc, Exception):
            raise  # an interrupt or an exit is not a broken sibling
        raise ImportError(
            f"codex_own_pr cannot load the synced sibling {SIBLING}: {type(exc).__name__}: {exc}; "
            "run `hstack sync` to restore it"
        ) from exc
    return module


def run_gh(
    command: Sequence[str], *, timeout: float | None, cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """``gh_backoff.run_gh``: one ``gh`` call, read again while GitHub throttles it or its transport fails (TLS
    handshake timeout, connection reset or refused, EOF, HTTP 502/503/504; hstack#6720); a GraphQL error or a 4xx
    returns at once, a whole-call timeout propagates as :class:`subprocess.TimeoutExpired` (hstack#6659)."""
    done: subprocess.CompletedProcess[str] = gh_backoff().run_gh(command, timeout=timeout, cwd=cwd)
    return done


def failure_text(done: subprocess.CompletedProcess[str]) -> str:
    """``gh_backoff.failure_text``: the refused answer's stderr, led by the retry verdict naming the attempts."""
    text: str = gh_backoff().failure_text(done)
    return text
