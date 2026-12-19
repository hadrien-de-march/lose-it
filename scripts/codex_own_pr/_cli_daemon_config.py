"""Extracted config helpers for daemon lifecycle orchestration.

``cmd_daemon_start`` and ``cmd_daemon_stop`` are looked up through the
``cli`` module namespace for test patches (``monkeypatch.setattr(
cli_module, "_detect_repo_root", …)`` and similar) — keep the
indirection so existing test fixtures keep working unchanged.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

from codex_own_pr._daemon_watchset import OWNER_SCOPED_ALL_OPEN_ENV_VAR
from codex_own_pr.state import (
    _AGENT_SCOPE_ENV_VAR,
    STATE_DIR_OVERRIDE_ENV_VAR,
    is_expected_missing_hstack,
    note_optional_hstack_unavailable,
)


def _env_int(name: str, default: int) -> int:
    """Read ``name`` from the env as an int, falling back to ``default``.

    Malformed values fall back to the default with a stderr warning rather
    than crashing the daemon start — these knobs are best-effort tuning
    and a typo in the operator's shell should not prevent supervision.
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        print(
            f"warning: {name}={raw!r} is not an int; using default {default}",
            file=sys.stderr,
        )
        return default


def _env_float(name: str, default: float) -> float:
    """Float counterpart to ``_env_int`` for size-cap knobs."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        print(
            f"warning: {name}={raw!r} is not a number; using default {default}",
            file=sys.stderr,
        )
        return default


def _env_bool(name: str, default: bool) -> bool:
    """Bool counterpart to ``_env_int`` for on/off feature gates.

    Accepts ``1/true/yes/on`` (enable) and ``0/false/no/off`` (disable),
    case-insensitively. A malformed value falls back to ``default`` with
    a stderr warning rather than crashing the daemon start — same
    best-effort contract as ``_env_int``.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    print(
        f"warning: {name}={raw!r} is not a boolean; using default {default}",
        file=sys.stderr,
    )
    return default


def _env_list(name: str) -> list[str]:
    """Read ``name`` as a comma- or whitespace-separated list of strings.

    Empty/unset yields ``[]``. Used for operator-supplied opt-in lists such as
    the docker-GC ``--allow-prefix`` extensions (hstack#1121).
    """
    raw = os.environ.get(name, "").strip()
    if not raw:
        return []
    return [item for item in re.split(r"[,\s]+", raw) if item]


def _env_worktree_gc_mode(name: str) -> str:
    """Read the Phase 3e worktree size-cap mode (off/dryrun/enforce).

    Empty/unset or an unrecognised value falls back to ``"off"`` (the safe
    no-op) with a stderr warning — same best-effort contract as ``_env_int``.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return "off"
    if raw in ("off", "dryrun", "enforce"):
        return raw
    print(
        f"warning: {name}={raw!r} is not one of off/dryrun/enforce; "
        "using default 'off'",
        file=sys.stderr,
    )
    return "off"


def _setup_gh_config_dir_before_first_gh(repo_root: str) -> None:
    """Install per-daemon gh config before any startup gh invocation."""
    helper = Path(repo_root) / "scripts" / "setup-daemon-gh-config.sh"
    if not helper.is_file():
        print(
            "gh-config isolation skipped: helper not found at "
            f"{helper} (downgraded — fix the sync)",
            file=sys.stderr,
        )
        return
    try:
        from hstack.daemon_gh_config import (
            GHConfigDirError,
            setup_gh_config_dir,
        )
    except ImportError as exc:
        # The bash helper below is the SAME canonical implementation, so the
        # fallback is complete either way. Only the EXPECTED vendored-mode miss
        # (``hstack`` tree absent) logs quietly once-per-process — sharing the
        # "gh-config isolation" key with daemon.py so the two passes log once
        # total (hstack#1050). A present-but-broken ``hstack.daemon_gh_config``
        # stays loud (hstack#1055 — #1053 review MEDIUM).
        _report_gh_config_import_failure(exc)
        _run_gh_config_helper(helper, repo_root)
        return
    try:
        gh_config_dir = setup_gh_config_dir(repo_root=Path(repo_root))
    except GHConfigDirError as exc:
        print(
            "daemon refusing to start: gh-config isolation failed "
            f"(rc={exc.exit_code}): {exc}",
            file=sys.stderr,
        )
        raise SystemExit(exc.exit_code) from exc
    os.environ["GH_CONFIG_DIR"] = str(gh_config_dir)
    os.environ["HSTACK_GH_CACHE_DISABLE"] = "1"


def _report_gh_config_import_failure(exc: ImportError) -> None:
    if is_expected_missing_hstack(exc):
        note_optional_hstack_unavailable("gh-config isolation", exc)
    else:
        print(
            "gh-config isolation wrapper import failed unexpectedly "
            f"({type(exc).__name__}: {exc}); falling back to the bash helper",
            file=sys.stderr,
        )


def _run_gh_config_helper(helper: Path, repo_root: str) -> Path:
    """Run the canonical bash gh-config helper directly; refuse the start (SystemExit) on any failure."""
    try:
        proc = subprocess.run(
            ["bash", str(helper), repo_root],
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(
            "daemon refusing to start: gh-config isolation helper failed "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        raise SystemExit(8) from exc
    return _apply_gh_config_helper_result(proc)


def _apply_gh_config_helper_result(proc: subprocess.CompletedProcess[str]) -> Path:
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "(no diagnostic)"
        print(
            "daemon refusing to start: gh-config isolation helper failed "
            f"(rc={proc.returncode}): {detail}",
            file=sys.stderr,
        )
        raise SystemExit(proc.returncode)
    gh_config_dir = proc.stdout.strip()
    if not gh_config_dir:
        print(
            "daemon refusing to start: gh-config isolation helper printed "
            "no GH_CONFIG_DIR path",
            file=sys.stderr,
        )
        raise SystemExit(8)
    os.environ["GH_CONFIG_DIR"] = gh_config_dir
    os.environ["HSTACK_GH_CACHE_DISABLE"] = "1"
    return Path(gh_config_dir)


def _scope_start_environment(args: argparse.Namespace) -> bool:
    """Enter owner-scoped mode, or strip the inherited supervised-child env cluster; whether owner-scoped."""
    # hstack#1051 + #1056 review (PR #1057): owner-scoping AND the
    # supervised-child STATE-DIR scoping are EXPLICIT modes that MUST NOT be
    # silently inherited from a polluted shell. The reported repro's shell had
    # sourced a supervised agent slot's env, carrying the whole cluster
    # (OWN_PR_DAEMON_OWNER_SCOPED_ALL_OPEN=1 + OWN_PR_DAEMON_SUPERVISED=1 +
    # OWN_PR_DAEMON_AGENT_SCOPED=1 + OWN_PR_DAEMON_AGENT + often
    # OWN_PR_DAEMON_STATE_DIR_OVERRIDE). Stripping only the owner-scope flag
    # left the daemon still agent-scoped, so `compute_state_dir` /
    # `compute_repo_lock_path` landed on an inherited `-<agent>` /
    # STATE_DIR_OVERRIDE path that COLLIDES with a live supervisor child and
    # hides the daemon from clean `status`/`stop` (#1056 review MEDIUM).
    #
    # A manual `daemon start` (no --owner-scoped) is therefore a CLEAN,
    # repo-wide daemon: strip the ENTIRE supervised-child env cluster so it
    # owns EVERY open PR, writes to the canonical UNSCOPED state dir/lock, and
    # `_refuse_if_supervisor_is_running` (below) correctly treats it as a
    # non-child. The multi-agent supervisor opts its children back in
    # EXPLICITLY with `--owner-scoped` (argv, not inherited env), so the strip
    # never touches a genuine child; single-PR scoping re-derives identity from
    # the PR afterwards (`_maybe_scope_daemon_agent_to_single_pr`). MUST run
    # before `_refuse_if_supervisor_is_running`.
    owner_scoped = bool(
        getattr(args, "owner_scoped", False)
        or getattr(args, "strict_agent_prefix", False)
    )
    if owner_scoped:
        os.environ[OWNER_SCOPED_ALL_OPEN_ENV_VAR] = "1"
        return True
    for _supervised_child_var in (
        OWNER_SCOPED_ALL_OPEN_ENV_VAR,
        "OWN_PR_DAEMON_SUPERVISED",
        _AGENT_SCOPE_ENV_VAR,
        "OWN_PR_DAEMON_AGENT",
        # The overflow-child instance discriminator: ``_agent_scope_identity``
        # folds it into the state-dir/lock suffix as ``<agent>-instance-N``,
        # so a stale inherited value would re-scope even a single-PR start
        # that derives a fresh OWN_PR_DAEMON_AGENT afterwards (#1057 review
        # MEDIUM).
        "OWN_PR_DAEMON_AGENT_INSTANCE",
        STATE_DIR_OVERRIDE_ENV_VAR,
    ):
        os.environ.pop(_supervised_child_var, None)
    return False

