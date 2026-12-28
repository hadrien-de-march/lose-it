"""``scripts/check-platform --archive-tick``: the scheduled archived reading that ``--kpi`` answers from.

Ported from a consumer's reference implementation (the reference-port programme, row a30b). A tick runs the full
board WITHOUT ``--live`` (no production read; where ``live_from`` is set, the first tick of the day from then on reads
live: ``live_reading.py``) and archives it, under guards of its own; every deferral exits :data:`EXIT_DEFERRED` (75)
naming its reason on stderr, so the scheduler simply tries again at the next tick:

* **single instance**: a kernel lock (``kpi-archive.lock`` in the archive directory), taken without waiting;
* **quiet windows**: no tick starts inside a declared ``check_platform.kpi.quiet_windows`` window (none by default);
* **account**: the board's own GitHub account pin must resolve, or no read runs at all;
* **quota floor**: each of the token's REST (``core``) and GraphQL quotas must keep at least
  ``quota_floor_percent`` of its hourly limit, so an hourly schedule never drains a token other sessions share;
* **measured spend**: the quota is read again after the run and the difference is logged with the board's own
  counted calls (an upper bound: other clients of the same token spend inside the same window).

A tick that ran must add EXACTLY one completed, full, online archive; anything else is a named failure (exit 2).
``--print-schedule`` prints the launchd agent that runs a tick every ``interval_minutes``; its label is
``schedule_label``, by default ``<env-var prefix, lowercased>.check-platform-kpi``. Its ``PATH`` starts with the
directory of the interpreter that printed it, which must be Python 3.11 or newer, then the directory of
``gh`` (refused when ``gh`` is not on PATH); its ``GH_CONFIG_DIR`` is
the repository's isolated daemon config from ``scripts/setup-daemon-gh-config.sh`` (hstack#870).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import plistlib
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path

from check_platform import MIN_PYTHON, archive
from check_platform.config import Consumer
from check_platform.consumers import CHECKOUT_VARIABLE
from check_platform.kpi_config import KpiSettings
from check_platform.quiet_windows import quiet_window
from check_platform.rows import MeasureError

EXIT_DEFERRED = 75
LOCK_NAME = "kpi-archive.lock"
LOG_NAME = "kpi-archive.log"
TICK_FLAG = "--archive-tick"
Quota = dict[str, object]
QUOTA_RESOURCES = ("core", "graphql")


def schedule_label(settings: KpiSettings, state_dir_env: str) -> str:
    """The configured label, else the repository's env-var prefix (``DEMO_CHECK_PLATFORM_DIR`` -> ``demo``)."""
    prefix = state_dir_env.removesuffix("_CHECK_PLATFORM_DIR").lower().replace("_", "-")
    return settings.schedule_label or f"{prefix}.check-platform-kpi"


def _entry(quota: Quota, resource: str) -> tuple[object, object, object]:
    resources = quota.get("resources")
    entry = resources.get(resource) if isinstance(resources, dict) else None
    if not isinstance(entry, dict):
        return None, None, None
    return entry.get("remaining"), entry.get("limit"), entry.get("reset")


def floor_admission(quota: Quota, percent: int) -> str | None:
    """The refusal when a resource keeps under ``percent`` of its hourly limit, or cannot prove it does."""
    for resource in QUOTA_RESOURCES:
        remaining, limit, _ = _entry(quota, resource)
        if type(remaining) is not int or type(limit) is not int or limit <= 0:
            return f"unprovable {resource} remaining/limit ({remaining!r}/{limit!r})"
        floor = math.ceil(percent * limit / 100)
        if remaining < floor:
            return (f"{resource} remaining {remaining} < floor {floor} ({percent}% of the {limit}/h limit other "
                    "sessions share)")
    return None


def spend(before: Quota, after: Quota) -> str:
    """Quota used between two readings; a reset crossed inside the run makes that resource unmeasured, never 0."""
    parts = []
    for resource in QUOTA_RESOURCES:
        (old, _, old_reset), (new, _, new_reset) = _entry(before, resource), _entry(after, resource)
        if old_reset != new_reset or type(old) is not int or type(new) is not int:
            parts.append(f"{resource} unmeasured (the hourly reset fell inside the run)")
        else:
            parts.append(f"{resource} {old - new}")
    return ", ".join(parts)


def _admission(now: datetime, settings: KpiSettings, timezone: str, refusal: str,
               read_quota: Callable[[], Quota]) -> tuple[str | None, Quota]:
    window = quiet_window(now, settings.quiet_windows, timezone)
    if window:
        return f"inside the {window}", {}
    if refusal:
        return f"the GitHub account cannot be pinned: {refusal}", {}
    try:
        quota = read_quota()
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"the fresh quota is unprovable: {exc}", {}
    return floor_admission(quota, settings.quota_floor_percent), quota


def archive_once(archive_dir: Path, run_board: Callable[[], int], sections: list[str], *,
                 live: bool = False) -> dict[str, object]:
    """One full board, ``live`` or not, archived; the one new completed snapshot, or a named :class:`ValueError`."""
    known = {row["archive"] for row in archive.read_history(archive_dir)}
    # The board's own table is the archive's content; printing it every tick would only grow the log.
    with open(os.devnull, "w", encoding="utf-8") as sink, contextlib.redirect_stdout(sink):
        code = run_board()
    added = [row for row in archive.read_history(archive_dir) if row["archive"] not in known]
    if code not in (0, 1, 2) or len(added) != 1:
        raise ValueError(f"the board (exit {code}) added {len(added)} completed archives, not exactly one; "
                         "read the error above")
    payload = archive.read_snapshot(archive_dir, added[0])
    if payload["live"] is not live or payload["offline"] is not False or payload["sections"] != sections:
        raise ValueError(f"archive {added[0]['archive']} is not a full online {'live' if live else 'non-live'} board")
    return payload


def locked_tick(archive_dir: Path, now: datetime, settings: KpiSettings, timezone: str, refusal: str,
                read_quota: Callable[[], Quota], run_board: Callable[[], int], sections: list[str], *,
                live_run: Callable[[], Callable[[], int] | None] = lambda: None,
                then: Callable[[], int] = lambda: 0) -> int:
    """The tick under its kernel lock: 75 when deferred, the answer of ``then`` (0 without one) when exactly one reading
    was archived. ``live_run`` is asked under the lock, so of two ticks only one runs the day's live board: it returns
    that run when it is due. ``then`` runs last, still under the lock."""
    archive_dir.mkdir(parents=True, exist_ok=True)
    with (archive_dir / LOCK_NAME).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("kpi archive deferred: another tick holds the kernel lock", file=sys.stderr)
            return EXIT_DEFERRED
        reason, before = _admission(now, settings, timezone, refusal, read_quota)
        if reason:
            print(f"kpi archive deferred: {reason}", file=sys.stderr)
            return EXIT_DEFERRED
        live = live_run()
        payload = archive_once(archive_dir, live or run_board, sections, live=live is not None)
        calls = payload.get("github_calls")
        counted = calls.get("counted", "?") if isinstance(calls, dict) else "?"
        published = f"kpi archive {payload['archive_name']}: {counted} counted GitHub calls"
        try:
            after = read_quota()
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{published}; the reading IS published, but the quota it spent is unmeasured: "
                             f"{exc}") from exc
        print(f"{published}; quota spent {spend(before, after)}", file=sys.stderr)
        return then()


def read_quota(runner: Callable[[list[str]], object]) -> Quota:
    """``gh api rate_limit`` (free of quota) through the board's pinned runner, whose unusable login (a
    :class:`MeasureError`) is a :class:`ValueError` here like every other unreadable quota."""
    try:
        result = runner(["api", "rate_limit"])
    except MeasureError as exc:
        raise ValueError(f"the pinned GitHub account cannot read its quota: {exc}") from exc
    if getattr(result, "returncode", 1) != 0:
        raise ValueError(f"`gh api rate_limit` failed: {getattr(result, 'stderr', '')!s}".strip())
    quota = json.loads(str(getattr(result, "stdout", "")))
    if not isinstance(quota, dict):
        raise ValueError("`gh api rate_limit` did not answer an object")
    return quota


#: launchd's own default PATH, kept after the interpreter's directory so the board's other tools still resolve.
SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
#: The canonical per-daemon gh config helper (hstack#870), relative to the repository root.
GH_CONFIG_HELPER = "scripts/setup-daemon-gh-config.sh"
GH_CONFIG_TIMEOUT_SECONDS = 60


class ScheduleError(ValueError):
    """The interpreter printing the schedule could not run its ticks."""


def native_gh(name: str = "gh") -> str | None:
    """The first ``gh`` on PATH that is a program, not a script wrapper. The quota shim runs only such a one, so an
    agent whose PATH holds wrapper folders alone defers every tick (TravelVibeManager, 2026-12-23)."""
    for directory in os.get_exec_path():
        found = shutil.which(name, path=directory or os.curdir)
        if found is None:
            continue
        with open(found, "rb") as handle:
            if not handle.read(2).startswith(b"#!"):
                return found
    return None


def tick_path(executable: str, version: tuple[int, ...],
              which: Callable[[str], str | None] = native_gh) -> str:
    """The agent's PATH after the quota shim's folder, which ``--print-schedule`` puts first and which holds only
    ``gh``: the printing interpreter's directory, so the tick's bare ``python3`` is that one, then ``gh``'s
    directory (a virtualenv's python and Homebrew's gh live apart; hstack#6491).

    launchd starts an agent with PATH ``/usr/bin:/bin:/usr/sbin:/sbin``, where ``python3`` may be a system Python
    older than :data:`MIN_PYTHON`; the tick then dies on its first import. Refuses such an interpreter loudly."""
    if not executable:
        raise ScheduleError("sys.executable is empty: the interpreter running --print-schedule is unknown")
    if tuple(version[:2]) < MIN_PYTHON:
        found, need = ".".join(map(str, version[:3])), ".".join(map(str, MIN_PYTHON))
        raise ScheduleError(f"the interpreter {executable} is Python {found}; the tick needs Python {need} or "
                            "newer: rerun --print-schedule with a python3 >= that version first on PATH")
    gh = which("gh")
    if gh is None:
        raise ScheduleError("the gh CLI is not on PATH (script wrappers do not count): the tick's account pin runs a "
                            "bare `gh`, so the agent's PATH must hold the real gh's directory; install gh or put it "
                            "on PATH, then rerun --print-schedule")
    first, gh_dir = str(Path(executable).parent), str(Path(gh).absolute().parent)
    return ":".join(dict.fromkeys((first, gh_dir, *SYSTEM_PATH)))


def daemon_gh_config(repo_root: Path) -> str:
    """The repository's isolated gh config dir, from the canonical per-daemon helper (hstack#870), which seeds and
    pins it. Under launchd the default config's ``gh auth token`` waits on a keychain prompt, so every tick would
    defer; the agent uses the same isolated dir as the repository's daemon."""
    helper = repo_root / GH_CONFIG_HELPER
    try:
        done = subprocess.run(["bash", str(helper), str(repo_root)], capture_output=True, text=True,
                              timeout=GH_CONFIG_TIMEOUT_SECONDS, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ScheduleError(f"{helper} timed out after {exc.timeout:g} s; its stderr: "
                            f"{_text(exc.stderr) or 'nothing captured'}") from exc
    except OSError as exc:
        raise ScheduleError(f"{helper} could not run: {exc}") from exc
    found = done.stdout.strip()
    if done.returncode != 0 or not found:
        raise ScheduleError(f"{helper} exited {done.returncode} with no config dir: {done.stderr.strip()}")
    return found


def checkout_environment(consumers: Iterable[Consumer], environ: Mapping[str, str]) -> dict[str, str]:
    """Each adopted consumer's checkout variable (``check_platform.consumers[].checkout`` naming one, e.g.
    ``LOSEIT_REPO``) with the printing shell's value, for the agent's environment.

    launchd never sources the login shell, so without them every consumer row of an archived board read UNKNOWN
    ("$LOSEIT_REPO is not set", 22 rows of hstack's own board on 2026-12-15). A consumer listed ``adopted: false`` or
    with a path ``checkout`` needs none. An unset variable refuses loudly, naming it: an agent printed without it
    would archive the same UNKNOWN rows every hour."""
    found: dict[str, str] = {}
    for consumer in consumers:
        name = consumer.checkout
        if not consumer.adopted or not name or not CHECKOUT_VARIABLE.fullmatch(name):
            continue
        value = environ.get(name, "")
        if not value:
            raise ScheduleError(f"${name} is not set, so the agent could not find the {consumer.repo} checkout; "
                                f"export {name} as its path (the login shell sets it), then rerun --print-schedule")
        found[name] = value
    return found


def _text(captured: str | bytes | None) -> str:
    """A timeout's partial output as text: :class:`subprocess.TimeoutExpired` may carry bytes even under ``text``."""
    if isinstance(captured, bytes):
        return captured.decode(errors="replace").strip()
    return (captured or "").strip()


def schedule_plist(label: str, board_command: Path, archive_dir: Path, interval_minutes: int,
                   environment: dict[str, str]) -> bytes:
    """The launchd agent: one tick every ``interval_minutes``, nights included, its output in the archive's log,
    run under ``environment`` (``PATH`` from :func:`tick_path`, ``GH_CONFIG_DIR`` from :func:`daemon_gh_config`)."""
    log = str(archive_dir / LOG_NAME)
    return plistlib.dumps({
        "Label": label, "ProgramArguments": [str(board_command), TICK_FLAG],
        "EnvironmentVariables": dict(environment),
        "StartInterval": interval_minutes * 60, "RunAtLoad": False,
        "StandardOutPath": log, "StandardErrorPath": log, "ProcessType": "Interactive",
    })
