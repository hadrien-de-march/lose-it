"""The macOS LaunchAgent that runs ``issue_flow hourly``: its plist, its install and its state.

``install`` is a person's command; no agent and no sync loads it. The plist carries the interpreter, this checkout, a
PATH and one log file: no token, no login, and no name that is not read from the repository's own config. The label
holds the repository's name, so two repositories on one host never share a job.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from .steps import Shell, StepError

DEFAULT_MINUTE: Final = 23
SYSTEM_PATH: Final = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
#: The folder of the ``gh`` that records each call in the call ledger, first on the job's PATH (hstack#6506).
QUOTA_SHIM: Final = ".safety-hooks/gh-only"
#: ``launchctl print``'s exit code for a service that is not loaded; any other failure is a real one.
NOT_LOADED: Final = 113


@dataclass(frozen=True)
class Agent:
    repo: str
    config: Path
    home: Path
    shell: Shell
    minute: int = DEFAULT_MINUTE

    @property
    def label(self) -> str:
        return f"com.hstack.issue-flow.{self.repo.rpartition('/')[2]}"

    @property
    def plist(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def log(self) -> Path:
        return self.home / "Library" / "Logs" / "hstack" / f"{self.label}.log"

    @property
    def service(self) -> str:
        return f"gui/{os.getuid()}/{self.label}"

    def ctl(self, *args: str) -> str:
        return self.shell.ok("launchctl", ["launchctl", *args], self.home)

    def loaded(self) -> bool:
        done = self.shell.run(["launchctl", "print", self.service], self.home, self.shell.env)
        if done.returncode not in (0, NOT_LOADED):
            raise StepError(f"`launchctl print {self.service}` exited {done.returncode}: {done.stderr.strip()[-300:]}")
        return done.returncode == 0


def _tool_folders() -> list[str]:
    """Where ``gh`` and ``git`` are when no system folder holds them; a wrapper that shadows a system one is left out."""
    system = os.pathsep.join(SYSTEM_PATH)
    found = [shutil.which(name) for name in ("gh", "git") if shutil.which(name, path=system) is None]
    return list(dict.fromkeys(str(Path(tool).parent) for tool in found if tool))


def plist_bytes(agent: Agent) -> bytes:
    """The whole job: once an hour at ``minute``, never at load."""
    root = agent.config.parent
    folders = [str(root / QUOTA_SHIM), *_tool_folders(), *SYSTEM_PATH]
    environment = {"HOME": str(agent.home), "PATH": ":".join(folders)}
    if agent.shell.env.get("GH_CONFIG_DIR"):
        environment["GH_CONFIG_DIR"] = agent.shell.env["GH_CONFIG_DIR"]
    job = {
        "Label": agent.label,
        "ProgramArguments": [sys.executable, str(root / "scripts" / "issue_flow"), "--config", str(agent.config),
                             "hourly"],
        "EnvironmentVariables": environment,
        "WorkingDirectory": str(root),
        "StartCalendarInterval": {"Minute": agent.minute},
        "RunAtLoad": False,
        # launchd's default class runs a job below the user's own work, and on a loaded host its calls then stall.
        "ProcessType": "Interactive",
        "StandardOutPath": str(agent.log),
        "StandardErrorPath": str(agent.log),
    }
    return plistlib.dumps(job, sort_keys=False)


def install(agent: Agent) -> None:
    """Write the plist (a different one is kept beside it as a backup) and load it."""
    if not (agent.config.parent / ".git").is_dir():
        raise StepError(f"install: {agent.config.parent} is not a main checkout; a job started from a worktree breaks "
                        "when the worktree is released")
    fresh, plist, loaded = plist_bytes(agent), agent.plist, agent.loaded()
    agent.log.parent.mkdir(parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    if plist.is_file() and plist.read_bytes() != fresh:
        backup = plist.with_name(f"{plist.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(plist, backup)
        print(f"kept the replaced plist as {backup}")
    plist.write_bytes(fresh)
    if loaded:
        agent.ctl("bootout", agent.service)
    agent.ctl("bootstrap", agent.service.rsplit("/", 1)[0], str(plist))
    print(f"installed and loaded {agent.label}: every hour at minute {agent.minute}; log {agent.log}")


def uninstall(agent: Agent) -> None:
    if agent.loaded():
        agent.ctl("bootout", agent.service)
    agent.plist.unlink(missing_ok=True)
    print(f"unloaded {agent.label} and removed {agent.plist}")


def status(agent: Agent) -> bool:
    """Whether the job is loaded from the plist this checkout would write."""
    current = agent.plist.is_file() and agent.plist.read_bytes() == plist_bytes(agent)
    loaded = agent.loaded()
    print(f"{agent.label}: {'loaded' if loaded else 'not loaded'}; {agent.plist} is "
          f"{'current' if current else 'absent or different'}")
    return current and loaded
