"""The macOS LaunchAgent that runs ``push_spool tick`` every minute: its plist, its install and its state.

``install`` is a person's command; no agent and no sync loads it. The plist names the interpreter, this checkout, a
PATH and one log file, and holds no token. ``AbandonProcessGroup`` keeps the workers a tick started alive after the
tick exits: launchd would otherwise kill each push a second after it began.
"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from .config import Repo

TICK_SECONDS: Final = 60
SYSTEM_PATH: Final = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
#: The folder of the ``gh`` that records each call in the call ledger, first on the job's PATH.
QUOTA_SHIM: Final = ".safety-hooks/gh-only"
#: ``launchctl print``'s exit code for a service that is not loaded; any other failure is a real one.
NOT_LOADED: Final = 113
#: Settings of the installing shell the job must share: where the spool is and which ``gh`` login is pinned.
_KEPT_VARIABLES: Final = ("GH_CONFIG_DIR",)

Ctl = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class JobError(RuntimeError):
    """The job could not be installed, read or removed; the message names the command and its answer."""


def _launchctl(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)


@dataclass(frozen=True)
class Job:
    repo: Repo
    config: Path
    home: Path
    ctl: Ctl = _launchctl

    @property
    def label(self) -> str:
        return f"com.hstack.push-spool.{self.repo.slug}"

    @property
    def plist(self) -> Path:
        return self.home / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def log(self) -> Path:
        return self.home / "Library" / "Logs" / "hstack" / f"{self.label}.log"

    @property
    def service(self) -> str:
        return f"gui/{os.getuid()}/{self.label}"

    def run(self, *args: str) -> None:
        done = self.ctl(["launchctl", *args])
        if done.returncode:
            raise JobError(f"`launchctl {' '.join(args)}` exited {done.returncode}: "
                           f"{(done.stderr or done.stdout).strip()[-300:]}")

    def loaded(self) -> bool:
        done = self.ctl(["launchctl", "print", self.service])
        if done.returncode not in (0, NOT_LOADED):
            raise JobError(f"`launchctl print {self.service}` exited {done.returncode}: {done.stderr.strip()[-300:]}")
        return done.returncode == 0


def _path(root: Path) -> str:
    """The shim, the folders of the tools no system folder holds, then the system folders."""
    system = os.pathsep.join(SYSTEM_PATH)
    found = [shutil.which(name) for name in ("gh", "git", "hstack") if shutil.which(name, path=system) is None]
    tools = [str(Path(tool).parent) for tool in found if tool]
    return ":".join(dict.fromkeys([str(root / QUOTA_SHIM), *tools, *SYSTEM_PATH]))


def _command(job: Job) -> list[str]:
    """The tick, at the priority the host's services run at when `launchd_foreground.services` names the label."""
    from launchd_foreground import DEFAULT_SERVICES, declared_services, service_command  # noqa: PLC0415 - scripts/

    tick = [sys.executable, str(job.config.parent / "scripts" / "push_spool"), "--config", str(job.config), "tick"]
    return list(service_command(job.label, tick, (*DEFAULT_SERVICES, *declared_services(job.config))))


def plist_bytes(job: Job) -> bytes:
    environment = {"HOME": str(job.home), "PATH": _path(job.config.parent)}
    kept = (*_KEPT_VARIABLES, job.repo.folder_variable)
    environment.update({name: os.environ[name] for name in kept if os.environ.get(name)})
    return plistlib.dumps({
        "Label": job.label,
        "ProgramArguments": _command(job),
        "EnvironmentVariables": environment,
        "WorkingDirectory": str(job.config.parent),
        "StartInterval": TICK_SECONDS,
        "RunAtLoad": True,
        "AbandonProcessGroup": True,
        # launchd's default class runs a job below the user's own work, and on a loaded host its calls then stall.
        "ProcessType": "Interactive",
        "StandardOutPath": str(job.log),
        "StandardErrorPath": str(job.log),
    }, sort_keys=False)


def install(job: Job) -> None:
    """Write the plist (a different one is kept beside it) and load it."""
    if not (job.config.parent / ".git").is_dir():
        raise JobError(f"install: {job.config.parent} is not a main checkout; a job started from a worktree breaks "
                       "when the worktree is released")
    fresh, plist, loaded = plist_bytes(job), job.plist, job.loaded()
    job.log.parent.mkdir(parents=True, exist_ok=True)
    plist.parent.mkdir(parents=True, exist_ok=True)
    if plist.is_file() and plist.read_bytes() != fresh:
        backup = plist.with_name(f"{plist.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(plist, backup)
        print(f"kept the replaced plist as {backup}")
    plist.write_bytes(fresh)
    if loaded:
        job.run("bootout", job.service)
    job.run("bootstrap", job.service.rsplit("/", 1)[0], str(plist))
    print(f"installed and loaded {job.label}: a tick every {TICK_SECONDS} s; log {job.log}")


def uninstall(job: Job) -> None:
    if job.loaded():
        job.run("bootout", job.service)
    job.plist.unlink(missing_ok=True)
    print(f"unloaded {job.label} and removed {job.plist}")


def status(job: Job) -> bool:
    """Whether the job is loaded from the plist this checkout would write."""
    current, loaded = job.plist.is_file() and job.plist.read_bytes() == plist_bytes(job), job.loaded()
    print(f"{job.label}: {'loaded' if loaded else 'not loaded'}; {job.plist} is "
          f"{'current' if current else 'absent or different'}")
    return current and loaded
