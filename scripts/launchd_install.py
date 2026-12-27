"""Install, check, print or remove one scheduled job of ``launchd_jobs.JOBS``.

    python3 scripts/launchd_install.py --list          the jobs, and the command that installs each
    python3 scripts/launchd_install.py <job>           write the plist and load the job
    python3 scripts/launchd_install.py <job> --check   exit 1 unless the plist is current and launchd has the job
    python3 scripts/launchd_install.py <job> --print   print the plist, change nothing
    python3 scripts/launchd_install.py <job> --uninstall  unload the job, delete its plist

A person runs it, from the long-lived checkout the job then runs from; a linked worktree is refused. The plist holds no
credential. Installing again is safe: a current plist whose job is loaded is left alone, and a plist it replaces is
kept beside the new one as ``<plist>.bak-<time>``. A replacement that was written but not loaded leaves
``<plist>.pending-reload``: the next install loads it, whatever older job is still loaded, and ``--check`` exits 1
until then.
"""

from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

import launchd_jobs
from launchd_jobs import SYSTEM_PATH, JobError, LaunchdJob

COMMAND_TIMEOUT_SECONDS = 60
#: `launchctl print` exit status for a service that is not loaded; any other failure is a real error.
LAUNCHCTL_NO_SUCH_SERVICE = 113
#: `launchctl bootstrap` exit status ("5: Input/output error") while launchd still removes the service of that name.
LAUNCHCTL_BUSY = 5
BOOTSTRAP_TRIES, BOOTSTRAP_RETRY_SECONDS = 5, 2.0

Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class LaunchdError(RuntimeError):
    """A command could not complete; the message names it and what it answered."""


def run_command(argv: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=COMMAND_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LaunchdError(f"`{' '.join(argv)}` could not run: {exc}") from exc


def is_loaded(service: str, runner: Runner) -> bool:
    """Whether launchd has the service; a permission or domain error is raised, never read as absence."""
    probe = runner(["launchctl", "print", service])
    if probe.returncode not in (0, LAUNCHCTL_NO_SUCH_SERVICE):
        detail = (probe.stderr or probe.stdout).strip() or "no output"
        raise LaunchdError(f"`launchctl print {service}` exited {probe.returncode}: {detail}")
    return probe.returncode == 0


def _bootout(service: str, runner: Runner) -> None:
    out = runner(["launchctl", "bootout", service])
    if out.returncode != 0:
        raise LaunchdError(f"`launchctl bootout {service}` exited {out.returncode}: {out.stderr.strip()}")


def load_agent(plist: Path, service: str, runner: Runner) -> None:
    """(Re)load the agent so launchd reads the new plist; a failed step raises naming it (tracker #6750).

    ``bootout`` returns before launchd has removed the old service, and a ``bootstrap`` in that window fails and leaves
    nothing loaded: that one answer is tried again."""
    if is_loaded(service, runner):
        _bootout(service, runner)
    domain = service.rsplit("/", 1)[0]
    for attempt in range(1, BOOTSTRAP_TRIES + 1):
        out = runner(["launchctl", "bootstrap", domain, str(plist)])
        if out.returncode != LAUNCHCTL_BUSY or attempt == BOOTSTRAP_TRIES:
            break
        print(f"launchd_install: {service}: load attempt {attempt} of {BOOTSTRAP_TRIES} exited {out.returncode}: "
              f"{out.stderr.strip() or 'no diagnostic'}; launchd may still be ending the old service, next attempt in "
              f"{BOOTSTRAP_RETRY_SECONDS:g} s", file=sys.stderr)
        time.sleep(BOOTSTRAP_RETRY_SECONDS)
    if out.returncode != 0:
        raise LaunchdError(f"`launchctl bootstrap {domain} {plist}` exited {out.returncode}: {out.stderr.strip()}")


def installed_state(plist: Path, expected: bytes, service: str, runner: Runner) -> str:
    """``current`` when the plist holds ``expected`` and launchd has the service, else what is missing: a load that
    failed leaves a current plist behind."""
    if not (plist.is_file() and plist.read_bytes() == expected):
        return "absent or stale"
    return "current" if is_loaded(service, runner) else "written, but launchd has not loaded it: install again"


def install_command(job: LaunchdJob, repo: Path) -> str:
    """The command that installs ``job`` from ``repo``, or what ``repo`` lacks for it: not every project holds every
    job's script."""
    own = job in launchd_jobs.OTHER_JOBS
    command = job.installer if own else f"scripts/launchd_install.py {job.name}"
    if not command.startswith("scripts/"):
        return command
    needed = command.split()[0] if own else job.script
    if (repo / needed).is_file() or (repo / needed / "__main__.py").is_file():
        return f"python3 {command}"
    return f"not from this checkout, it has no {needed}"


def checkout_problem(job: LaunchdJob, repo: Path) -> str | None:
    """Why the job cannot run from ``repo``, None when it can."""
    if job.script and not (repo / job.script).is_file():
        return f"{repo} has no {job.script}: pass --repo <the long-lived hstack checkout>"
    if not (repo / ".git").is_dir():
        return f"{repo} is not a main checkout (a worktree is deleted under the job): pass --repo <it>"
    return None


def _publish(plist: Path, expected: bytes) -> None:
    """Replace the plist by a rename, keeping a copy of the one it replaces."""
    plist.parent.mkdir(parents=True, exist_ok=True)
    if plist.exists():
        backup = plist.with_name(f"{plist.name}.bak-{datetime.now().astimezone():%Y%m%d-%H%M%S}")
        shutil.copy2(plist, backup)
        print(f"kept the replaced plist as {backup}")
    staged = plist.with_name(f".{plist.name}.new-{os.getpid()}")
    try:
        staged.write_bytes(expected)
        staged.replace(plist)
    finally:
        staged.unlink(missing_ok=True)


def _paths(label: str, home: Path) -> tuple[Path, Path, str]:
    """``(plist, its pending-reload marker, launchd service)``. The marker is written before the plist and removed
    once launchd took it: a loaded service may still be the replaced job."""
    plist = home / "Library" / "LaunchAgents" / f"{label}.plist"
    return plist, plist.with_name(f"{plist.name}.pending-reload"), f"gui/{os.getuid()}/{label}"


def check(label: str, expected: bytes, home: Path, runner: Runner) -> int:
    """0 when the plist is current and launchd took it, else 1."""
    plist, pending, service = _paths(label, home)
    state = installed_state(plist, expected, service, runner)
    if state == "current" and pending.exists():  # the loaded service may still be the replaced job
        state = "written, not loaded yet"
    print(f"{plist}: {state}", file=sys.stdout if state == "current" else sys.stderr)
    return 0 if state == "current" else 1


def install(label: str, expected: bytes, home: Path, runner: Runner, *, loaded: str = "installed and loaded") -> int:
    """Write and load the job. A current, loaded job is kept; ``loaded`` is what the last line says of a new one."""
    plist, pending, service = _paths(label, home)
    current = plist.is_file() and plist.read_bytes() == expected
    if current and not pending.exists() and is_loaded(service, runner):
        print(f"{plist}: already current and loaded, nothing changed")
        return 0
    if not current:
        Path(str(plistlib.loads(expected)["StandardOutPath"])).parent.mkdir(parents=True, exist_ok=True)
        plist.parent.mkdir(parents=True, exist_ok=True)
        pending.touch()
        _publish(plist, expected)
    load_agent(plist, service, runner)
    pending.unlink(missing_ok=True)
    print(f"{plist}: {loaded}")
    return 0


def uninstall(label: str, home: Path, runner: Runner) -> int:
    """Unload the job, then delete its plist: a job that stays loaded keeps the file that can unload it."""
    plist, pending, service = _paths(label, home)
    if is_loaded(service, runner):
        _bootout(service, runner)
    for path in (plist, pending):
        path.unlink(missing_ok=True)
    print(f"{plist}: unloaded and removed")
    return 0


def options(description: str, repo: Path) -> argparse.ArgumentParser:
    """The options every job's install takes; ``repo`` is the checkout of the command the person ran."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--repo", type=Path, default=repo, help="the long-lived hstack checkout")
    parser.add_argument("--python", default=None, help="the interpreter (default: python3 on the job's PATH)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="exit 1 unless current and loaded; change nothing")
    mode.add_argument("--print", action="store_true", dest="show", help="print the plist; change nothing")
    mode.add_argument("--uninstall", action="store_true", help="unload the job and delete its plist")
    return parser


def run(job: LaunchdJob, args: argparse.Namespace, said: str, runner: Runner, *,
        loaded: str = "installed and loaded") -> int:
    """What the options ask of ``job``; 2 when it cannot run from the checkout. ``said`` starts each error line."""
    repo, home = args.repo.absolute(), Path.home()
    lacks = "; ".join(launchd_jobs.problems(job))
    problem = f"launchd job {job.name}: {lacks}" if lacks else checkout_problem(job, repo)
    python = args.python or shutil.which("python3", path=":".join(SYSTEM_PATH))
    if problem is None and python is None:
        problem = f"no python3 on the job's PATH ({':'.join(SYSTEM_PATH)}): pass --python <path>"
    if problem is not None:
        print(f"{said}: {problem}", file=sys.stderr)
        return 2
    try:
        values = {"python": python, "repo": repo, "home": home}
        label, expected = launchd_jobs.label(job, **values), launchd_jobs.render(job, **values)
        if args.show:
            sys.stdout.write(expected.decode("utf-8"))
            return 0
        if args.check:
            return check(label, expected, home, runner)
        if args.uninstall:
            return uninstall(label, home, runner)
        return install(label, expected, home, runner, loaded=loaded)
    except (LaunchdError, JobError) as exc:
        print(f"{said}: {exc}", file=sys.stderr)
        return 1


def main(argv: Sequence[str] | None = None, *, runner: Runner = run_command) -> int:
    # Never resolved: in hstack this file is a link into templates/, whose parent is no checkout.
    parser = options("Install one scheduled job of launchd_jobs.py.", Path(__file__).absolute().parents[1])
    parser.add_argument("job", nargs="?", help="the job's name")
    parser.add_argument("--list", action="store_true", help="print every job and the command that installs it")
    args = parser.parse_args(argv)
    if args.list:
        for job in launchd_jobs.JOBS:
            print(f"{job.name}: {job.about} Install: {install_command(job, args.repo)}")
        return 0
    try:
        job = launchd_jobs.find(args.job or "")
    except JobError as exc:
        print(f"launchd_install: {exc}", file=sys.stderr)
        return 2
    if job in launchd_jobs.OTHER_JOBS:
        print(f"launchd_install: {job.name} has its own installer: {install_command(job, args.repo)}",
              file=sys.stderr)
        return 2
    return run(job, args, "launchd_install", runner)


if __name__ == "__main__":
    raise SystemExit(main())
