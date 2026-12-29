"""The scheduled launchd jobs of hstack that Python code installs, declared once.

One entry of :data:`PLAIN_JOBS` is all the declaration a new job needs: its label, program, schedule, priority,
environment and logs. ``python3 scripts/launchd_install.py <name>`` then prints, installs, checks or removes it. The
platform board reads it without being told: it finds each scheduled job of a checkout from the installed plists
(``scripts/check_platform/scheduled_jobs.py``).

An entry's ``plist`` is the job's property list, in the order its keys are written. ``{name}`` in a string stands for a
value only the install knows. A string that is one placeholder and nothing else takes the value itself, so it may be a
number, and a ``None`` leaves its key out. The shared installer gives ``{python}``, ``{repo}`` and
``{home}``; a job with an installer of its own (``installer``) may use others, which that installer gives. ``{label}``
is always the entry's own label.

:data:`ELSEWHERE` names the launchd jobs that are not here: services launchd keeps alive, and jobs whose installer must
work as one file, is tested as one, or computes most of the plist.

Guard tests: tests/test_launchd_jobs.py
"""

from __future__ import annotations

import plistlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath

SYSTEM_PATH = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin")
#: The folder, in a checkout, of the ``gh`` that records each call in the call ledger: first on the PATH of a job that
#: calls GitHub (hstack#6506).
QUOTA_SHIM = ".safety-hooks/gh-only"
#: One log for what the job prints and for its errors.
_LOGS = dict.fromkeys(("StandardOutPath", "StandardErrorPath"), "{home}/Library/Logs/hstack/{label}.log")
_STARTS = ("StartInterval", "StartCalendarInterval")
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


class JobError(ValueError):
    """An entry of the table, or the values given for it, cannot make a job; the message names the job."""


@dataclass(frozen=True)
class LaunchdJob:
    """One scheduled job of the Mac."""

    name: str
    #: One line for ``launchd_install.py --list``.
    about: str
    plist: Mapping[str, object]
    #: Its own command, the only one for a job of :data:`OTHER_JOBS`; a plain job may have one beside the shared one.
    installer: str = ""
    #: Why the job has no ``ProcessType``. Without one launchd runs a job below the user's own work, and on a loaded
    #: Mac it then hardly ends (hstack#4206).
    no_process_type: str = ""
    #: What the job does, where it never calls GitHub: any other one starts on the ``gh`` of :data:`QUOTA_SHIM`.
    no_github: str = ""

    @property
    def script(self) -> str:
        """The first file of the checkout the program names, relative to it; empty for a ``-m`` program."""
        words = self.plist["ProgramArguments"]
        found = [str(word) for word in words if str(word).startswith("{repo}/")] if isinstance(words, list) else []
        return found[0][len("{repo}/"):] if found else ""

    @property
    def interval(self) -> int:
        """Seconds between two runs, 0 for a job that starts by the calendar or whose installer sets the interval."""
        seconds = self.plist.get("StartInterval")
        return seconds if isinstance(seconds, int) else 0


#: Jobs ``launchd_install.py`` installs whole: a new job goes here.
PLAIN_JOBS = (
    LaunchdJob("actor-budgets-storage", "Records the storage targets' readings the platform board grades.", {
        "EnvironmentVariables": {"HSTACK_REPO": "{repo}", "PATH": ":".join(SYSTEM_PATH)},
        "Label": "com.hstack.actor-budgets-storage",
        "Nice": 10,
        # Background never finishes on a loaded host: 60 s and 120 s timeouts for hours, under 5 s here (2026-12-23).
        "ProcessType": "Interactive",
        "ProgramArguments": ["{python}", "{repo}/scripts/actor_budgets_storage.py", "record"],
        "RunAtLoad": True,
        "StandardErrorPath": "{home}/Library/Logs/hstack-actor-budgets-storage.log",
        "StandardOutPath": "{home}/Library/Logs/hstack-actor-budgets-storage.log",
        "StartInterval": 3600,
        "WorkingDirectory": "{repo}",
    }, installer="scripts/install_actor_budgets_storage_launchd.py", no_github="reads this host's own state"),
)
#: Jobs whose own command gives values to the plist and installs it.
OTHER_JOBS = (
    LaunchdJob("freshness-watchdog-backstop", "Dispatches the freshness watchdog when GitHub drops its cron.", {
        "Label": "com.hstack.freshness-watchdog-backstop.{repo_name}",
        "ProgramArguments": ["{python}", "{script}", "run"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}"},
        "StartInterval": 900,
        "RunAtLoad": True,
        # launchd's default class runs a job below user work; on a loaded host its gh calls then stall (hstack#3789).
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/freshness_watchdog_backstop.py install"),
    LaunchdJob("schedule-catchup-backstop", "Runs one schedule catch-up pass when no GitHub event starts it.", {
        "Label": "com.hstack.schedule-catchup-backstop.{owner_and_repo}",
        "ProgramArguments": ["{python}", "{script}", "run"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}"},
        "StartInterval": "{tick_seconds}",  # a third of the smallest max_age_hours of schedule_catchup.json
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/schedule_catchup_backstop.py install"),
    LaunchdJob("session-review-audit", "Compares each session review with the reviewer's own log on this Mac.", {
        "Label": "com.hstack.session-review-audit.{owner_and_repo}",
        "ProgramArguments": ["{python}", "{script}", "run"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}"},
        "StartInterval": 900,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/session_review_audit.py install"),
    LaunchdJob("issue-flow", "Runs the issue flow once an hour.", {
        "Label": "com.hstack.issue-flow.{repo_name}",
        "ProgramArguments": ["{python}", "{repo}/scripts/issue_flow", "--config", "{config}", "hourly"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}", "GH_CONFIG_DIR": "{gh_config_dir}"},
        "WorkingDirectory": "{repo}",
        "StartCalendarInterval": {"Minute": "{minute}"},
        "RunAtLoad": False,
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/issue_flow job install"),
    LaunchdJob("followup-tick", "Fills the queue of follow-up prompts, at no AI cost.", {
        "Label": "com.hstack.followup-tick.{repo_name}",
        "ProgramArguments": ["{python}", "{repo}/scripts/followup_drain", "--config", "{config}", "tick"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}", "GH_CONFIG_DIR": "{gh_config_dir}"},
        "WorkingDirectory": "{repo}",
        "StartInterval": 900,
        "RunAtLoad": False,
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/followup_drain job install"),
    LaunchdJob("followup-dispatch", "Launches one headless follow-up builder, within its cap.", {
        "Label": "com.hstack.followup-dispatch.{repo_name}",
        "ProgramArguments": ["{python}", "{repo}/scripts/followup_drain", "--config", "{config}", "dispatch"],
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}", "GH_CONFIG_DIR": "{gh_config_dir}"},
        "WorkingDirectory": "{repo}",
        "StartInterval": 600,
        "RunAtLoad": False,
        "ProcessType": "Interactive",
        **_LOGS,
    }, installer="scripts/followup_drain job install --which dispatch"),
    LaunchdJob("fleet-status", "Reads the compute pool's fleet status, for the board's unused boxes.", {
        "Label": "com.hstack.fleet-status",
        "ProgramArguments": ["{python}", "-m", "hstack", "compute-pool", "fleet", "status"],
        "WorkingDirectory": "{repo}",
        "EnvironmentVariables": {"HOME": "{home}", "PATH": "{path}", "PYTHONPATH": "{repo}/src"},
        "StartInterval": 12 * 3600,
        "RunAtLoad": True,
        "StandardOutPath": "{home}/Library/Logs/hstack/{label}.out",
        "StandardErrorPath": "{home}/Library/Logs/hstack/{label}.err",
    }, installer="hstack compute-pool fleet install-schedule", no_process_type="it was installed without one"),
)

JOBS = (*PLAIN_JOBS, *OTHER_JOBS)

#: The launchd jobs declared by their own installer: the end of the label (``*``: one per repository, room or engine)
#: and the file of the hstack repository that writes it.
ELSEWHERE = {
    # Scheduled, each installed by a shell script that must work without another file beside it.
    "ci-heartbeat": "templates/scripts/install-ci-heartbeat.sh",
    "ci-janitor-fallback": "templates/scripts/install-host-janitor.sh",
    "ci-ramdisk": "templates/scripts/install-ci-ramdisk.sh",
    "deploy-prepare": "templates/deploy/scripts/install-deploy-prepare-launchd.sh.j2",
    "fseventsd-watchdog": "templates/scripts/mac-fseventsd-watchdog.sh",
    "hcloud-ci-scaler-launchd": "templates/linux-runners/scripts/install-hcloud-ci-scaler-launchd.sh.j2",
    "host-disk-reclaim": "templates/scripts/install-host-disk-reclaim-launchd.sh",
    "host-disk-fast-fall": "templates/scripts/install-host-disk-reclaim-launchd.sh",
    "linux-ci-janitor-sync": "templates/linux-runners/scripts/install-linux-ci-janitor-sync.sh.j2",
    "mac-disk-guard": "scripts/mac-disk-guard-launchagent.sh",
    "merge-janitor": "templates/scripts/install-merge-janitor.sh.j2",
    "net-tuning": "templates/scripts/install-net-tuning-launchd.sh",
    "pr*-daemon": "templates/scripts/install-pr-daemon-launchd.sh",
    "review-pool-failover": "templates/linux-runners/scripts/lib/review-pool-failover.plist.template",
    "runner-self-heal": "templates/scripts/install-runner-self-heal-launchd.sh",
    "tailnet-route-watch": "templates/scripts/install-tailnet-route-watch-launchd.sh",
    # Scheduled, by an ``hstack`` command that computes most of the plist from the repository's configuration.
    "push-spool.*": "templates/scripts/push_spool/launchd_job.py",
    "platform-cost-weekly.*": "src/hstack/platform_cost_weekly/units.py",
    "review-grant-relay.*": "src/hstack/review_grant/service.py",
    # Scheduled, printed or filled by hand; its label is chosen then.
    "actor-budgets-rebase": "scripts/launchd/actor-budgets-rebase.plist.template",
    "check-platform-kpi": "templates/deploy-evidence/scripts/check_platform/kpi_schedule.py",
    "retrospective-weekly": "templates/retro/scripts/launchd/retrospective-weekly.plist.template",
    # Kept alive by launchd.
    "ao.*": "templates/scripts/install-ao-launchd.sh",
    "agent-room*": "src/hstack/agent_room/serve.py",
    "*-daemon.*": "src/hstack/commands/daemon_plist.py",
    "dashboard": "src/hstack/commands/dashboard_service.py",
    "hstackbroker": "src/hstack/secret_broker/broker_install.py",
    "hcloud-ci-review-loop-launchd": "templates/linux-runners/scripts/install-hcloud-ci-scaler-launchd.sh.j2",
    "voice-call": "src/hstack/voice_call/service.py",
    # The host guards, declared in src/hstack/host_guards/.
    "host-guard": "src/hstack/host_guards/launchd.py",
}


def find(name: str) -> LaunchdJob:
    """The entry called ``name``."""
    for job in JOBS:
        if job.name == name:
            return job
    raise JobError(f"no launchd job is called {name!r}; the jobs are {', '.join(job.name for job in JOBS)}")


def _unrecorded(job: LaunchdJob, path: object) -> str:
    """What is wrong with the PATH of a job that calls GitHub; empty when nothing is."""
    if job.no_github or str(path).partition(":")[0].endswith(f"/{QUOTA_SHIM}"):
        return ""
    return f"needs <checkout>/{QUOTA_SHIM} first on its PATH, not {path}, or no_github with what it does"


def problems(job: LaunchdJob) -> list[str]:
    """What the entry lacks; empty for a complete one."""
    keys = job.plist
    wanted = ("Label", "ProgramArguments", "RunAtLoad", "StandardOutPath", "StandardErrorPath")
    found = [f"has no {key}" for key in wanted if key not in keys]
    if sum(key in keys for key in _STARTS) != 1:
        found.append(f"needs exactly one of {' and '.join(_STARTS)}")
    if ("ProcessType" in keys) == bool(job.no_process_type):
        found.append("needs a ProcessType, or no_process_type with the reason, and never both")
    environment = keys.get("EnvironmentVariables")
    path = environment.get("PATH") if isinstance(environment, Mapping) else None
    # ``render`` judges the PATH an installer gives, once it is known.
    if path != "{path}" and _unrecorded(job, path):
        found.append(_unrecorded(job, path))
    if not job.about:
        found.append("has no about line")
    return found


def _filled_dict(raw: Mapping[str, object], values: Mapping[str, object]) -> dict[str, object]:
    filled = {key: _filled(value, values) for key, value in raw.items()}
    return {key: value for key, value in filled.items() if value is not None}


def _filled(raw: object, values: Mapping[str, object]) -> object:
    """``raw`` with its placeholders replaced, in one pass: a value that holds braces is never read again."""
    if isinstance(raw, str):
        whole = _PLACEHOLDER.fullmatch(raw)
        if whole and not isinstance(values[whole[1]], PurePath):
            return values[whole[1]]
        return _PLACEHOLDER.sub(lambda found: str(values[found[1]]), raw)
    if isinstance(raw, Mapping):
        return _filled_dict(raw, values)
    return [_filled(value, values) for value in raw] if isinstance(raw, list) else raw


def label(job: LaunchdJob, **values: object) -> str:
    """The job's launchd label."""
    try:
        return str(_filled(job.plist["Label"], values))
    except KeyError as exc:
        raise JobError(f"launchd job {job.name}: its label needs a value for {exc}") from exc


def render(job: LaunchdJob, **values: object) -> bytes:
    """The job's property list, its keys in the order of the entry."""
    if found := problems(job):
        raise JobError(f"launchd job {job.name}: {'; '.join(found)}")
    try:
        filled = _filled_dict(job.plist, {**values, "label": label(job, **values)})
    except KeyError as exc:
        raise JobError(f"launchd job {job.name}: no value for {exc}") from exc
    environment = filled.get("EnvironmentVariables")
    path = environment.get("PATH") if isinstance(environment, Mapping) else None
    if lacks := _unrecorded(job, path):
        raise JobError(f"launchd job {job.name}: {lacks}")
    return plistlib.dumps(filled, sort_keys=False)
