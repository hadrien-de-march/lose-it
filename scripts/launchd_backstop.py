#!/usr/bin/env python3
"""Shared launchd plumbing for the CI-host backstops that fill gaps GitHub leaves in its schedules.

Two backstops use it: ``freshness_watchdog_backstop.py`` (hstack#3915: dispatches the freshness watchdog when GitHub
drops its cron) and ``schedule_catchup_backstop.py`` (runs one ``schedule_catchup.py`` pass when no GitHub event
triggers the catch-up workflow). Each owns WHAT it does on a tick; this module owns HOW it runs: the pinned ``gh``
account, the values its entry of ``launchd_jobs.py`` leaves open, and the install that (re)loads it.

The plist carries the interpreter, the script, ``HOME`` and ``PATH`` only. A token is resolved at run time and held
in the tick's own process environment, so it never reaches the plist, argv or the log.
"""

from __future__ import annotations

import os
import plistlib
import sys
from pathlib import Path

import launchd_jobs
from launchd_install import LAUNCHCTL_NO_SUCH_SERVICE, Runner, installed_state, load_agent
from launchd_install import LaunchdError as BackstopError
from launchd_install import run_command as run_gh
from launchd_jobs import SYSTEM_PATH

__all__ = ["LAUNCHCTL_NO_SUCH_SERVICE", "SYSTEM_PATH", "BackstopError", "Runner", "gh", "install", "load_agent",
           "log_path", "pin_account", "plist_bytes", "run_gh"]


def gh(runner: Runner, argv: list[str]) -> str:
    result = runner(["gh", *argv])
    if result.returncode != 0:
        answer = (result.stderr or result.stdout).strip() or "no output"
        raise BackstopError(f"`gh {' '.join(argv)}` exited {result.returncode}: {answer}")
    return result.stdout


def pin_account(repo: str, github_login: str, action: str, runner: Runner) -> None:
    """Freeze ``GH_TOKEN`` in this process: ``~/.config/gh/hosts.yml`` is shared, so the ambient account may be a
    peer's. A preset ``GH_TOKEN`` wins; else the configured login's token; else the org's account through
    ``codex_own_pr._gh_account.pin_gh_token`` (docs/agent-rules/per-daemon-gh-config.md)."""
    if os.environ.get("GH_TOKEN", "").strip():
        return
    if github_login:
        token = gh(runner, ["auth", "token", "--user", github_login]).strip()
        if not token:
            raise BackstopError(f"`gh auth token --user {github_login}` answered no token; cannot {action}")
        os.environ["GH_TOKEN"] = token
        return
    from codex_own_pr._gh_account import GhAccountPinError, pin_gh_token  # scripts group

    try:
        pin_gh_token(action, owner=repo.split("/", 1)[0])
    except GhAccountPinError as exc:
        raise BackstopError(str(exc)) from exc


def log_path(home: Path, label: str) -> Path:
    return home / "Library" / "Logs" / "hstack" / f"{label}.log"


def plist_bytes(job: str, script: str, home: Path, python: str, gh_path: str | None, *tools: str | None,
                **values: object) -> bytes:
    """The agent ``job`` of ``launchd_jobs.py`` running ``script`` (``<checkout>/scripts/<name>``): that checkout's
    recording gh (hstack#6506) first on its PATH, then the folders of ``gh_path`` and of the other ``tools`` it runs;
    ``values`` are the ones that job alone leaves open. The checkout is read from ``script``, because this module may
    lie behind a link into another folder."""
    shim = Path(script).parents[1] / launchd_jobs.QUOTA_SHIM
    found = [os.path.dirname(tool) for tool in (gh_path, *tools) if tool]
    path = dict.fromkeys([str(shim), *found, *SYSTEM_PATH])
    return launchd_jobs.render(launchd_jobs.find(job), python=python, script=script, home=home, path=":".join(path),
                               **values)


def install(label: str, expected: bytes, home: Path, runner: Runner, *, check: bool) -> int:
    """Write ``expected`` as the agent's plist and load it; with ``check``, exit 1 unless it is already current and
    loaded."""
    plist = home / "Library" / "LaunchAgents" / f"{label}.plist"
    service = f"gui/{os.getuid()}/{label}"
    if check:
        state = installed_state(plist, expected, service, runner)
        print(f"{plist}: {state}", file=sys.stdout if state == "current" else sys.stderr)
        return 0 if state == "current" else 1
    if not (plist.is_file() and plist.read_bytes() == expected):
        plist.parent.mkdir(parents=True, exist_ok=True)
        log_path(home, label).parent.mkdir(parents=True, exist_ok=True)
        plist.write_bytes(expected)
    load_agent(plist, service, runner)
    interval = plistlib.loads(expected)["StartInterval"]
    print(f"{plist}: installed and loaded, one tick every {interval} s")
    return 0
