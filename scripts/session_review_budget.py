"""Whether a session review may start now: Claude's week, the disk, and whether a review machine is free.

A reason not to start always means the same thing: push, and the server reviews as it does today. A meter that gives no
reading is a warning, not a reason: a session may review its own pull request without a limit, so only one under the
floor of the week left stops it. The share of the week that reviews used is a warning on the board.
"""

from __future__ import annotations

import fcntl
import json
import shutil
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path

from session_review_merge import write_whole
from session_review_policy import Settings
from session_review_quick import say
from session_review_records import Api, ApiError
from session_review_run import root

MIN_FREE_GIB = 20
#: The job a push waits for, in the workflow runs of a repository.
REVIEW_JOB = "Agent PR Review"
#: More runs than this at work means the machines are busy, without asking for the jobs of each one.
RUNS_READ = 12


#: How long a counted figure serves every session: a count reads the history of each one, 25 minutes on a busy machine.
KEEP_SECONDS = 3600
#: Beside the review records. The lock ends with the process that counts, also when that one is killed.
KEPT, COUNTING = "claude-week.json", "claude-week.lock"


@dataclass(frozen=True)
class Figure:
    """The percent of Claude's week that *account* had used at the time *at*."""

    used: float
    at: float
    account: str | None


class MeterError(RuntimeError):
    """Claude's weekly meter gave no usable reading; the message says why."""


def _from_server(now: float) -> float | None:
    """The percent the server itself gave, read as the budget gauge reads it: from the status line file, also with no
    variable set. None when there is none, it is not fresh, or it is another login's; the reason is said."""
    from claude_usage_burn_calib import load_readings
    from claude_usage_burn_direct import direct_reading
    from claude_usage_burn_model import DEFAULT_STATE_FILE

    end = datetime.fromtimestamp(now, timezone.utc)  # noqa: UP017 -- Python 3.9 and later
    direct, why = direct_reading(load_readings(Path(DEFAULT_STATE_FILE).expanduser()), end, 1.0)
    if why:
        say(f"the server's figure of Claude's week is not used: {why}")
    return direct.now.used if direct else None


def _from_calibration(now: float) -> float:
    """The percent used by the gauge: the last recorded reading plus what this machine burned since."""
    from claude_usage_burn_account import percent_used_now, usable_reading
    from claude_usage_burn_calib import compute_calibration, load_readings
    from claude_usage_burn_model import DEFAULT_ROOT, DEFAULT_STATE_FILE, FITTED_TOKENS_PER_PERCENT, Weights
    from claude_usage_burn_who import login_account

    end, weights = datetime.fromtimestamp(now, timezone.utc), Weights()  # noqa: UP017 -- Python 3.9 and later
    readings = load_readings(Path(DEFAULT_STATE_FILE).expanduser())
    reading, why = usable_reading(readings, weights, end)
    if reading is None:
        raise MeterError(why)
    rate = compute_calibration(readings, weights, end, login_account()).tokens_per_percent or FITTED_TOKENS_PER_PERCENT
    used, uncounted = percent_used_now(reading, Path(DEFAULT_ROOT).expanduser(), weights, end, rate)
    if uncounted:
        raise MeterError(f"{uncounted} records since the last reading could not be counted")
    return used


def _last_reading(now: float) -> Figure:
    """The last recorded reading: a floor, from one small file. What the machine burned since is not added."""
    from claude_usage_burn_account import usable_reading
    from claude_usage_burn_calib import load_readings
    from claude_usage_burn_model import DEFAULT_STATE_FILE, Weights

    end = datetime.fromtimestamp(now, timezone.utc)  # noqa: UP017 -- Python 3.9 and later
    reading, why = usable_reading(load_readings(Path(DEFAULT_STATE_FILE).expanduser()), Weights(), end)
    if reading is None:
        raise MeterError(why)
    return Figure(float(reading.weekly_percent), reading.at.timestamp(), reading.account)


def _newest(now: float) -> Figure:
    """The newest figure that costs nothing: the last reading, or what a session counted since on the same login."""
    last = _last_reading(now)
    try:
        kept = Figure(**json.loads((root() / KEPT).read_text(encoding="utf-8")))
        return kept if kept.account == last.account and last.at < kept.at <= now else last
    except FileNotFoundError:
        return last
    except (OSError, ValueError, TypeError) as error:
        say(f"the kept figure of Claude's week cannot be read ({error}); it is counted anew")
        return last


def _counted(now: float) -> Figure:
    """A figure under an hour old, counted here when there is none; while another session counts, the newest."""
    if now - (newest := _newest(now)).at < KEEP_SECONDS:
        return newest
    root().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root() / COUNTING).open("ab") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("another session counts Claude's week now: the last figure is used")
            return newest
        say("counting what Claude's week lost since the last reading: up to half an hour, once for every session")
        figure = Figure(_from_calibration(now), now, newest.account)
        write_whole(root() / KEPT, json.dumps(asdict(figure)))
    return figure


def week_left(now: float, figure: Callable[[float], Figure] = _counted) -> float:
    """The percent of Claude's week left on this machine's login; an unreadable meter raises ``MeterError``."""
    try:
        used = _from_server(now)
        if used is None:
            found = figure(now)
            used = found.used
            least = "at least " if now - found.at >= KEEP_SECONDS else ""
            say(f"Claude's week: {least}{used:.0f} % used, a figure {(now - found.at) / 60:.0f} minutes old")
        return 100.0 - used
    except MeterError:
        raise
    except Exception as error:  # noqa: BLE001 -- whatever stops the reading, the caller says why
        raise MeterError(f"{type(error).__name__}: {error}") from error


def week_left_at_most(now: float) -> float:
    """The same without counting: the server's fresh figure, else the newest one, from a reading at most 24 hours
    old (``usable_reading``). An old one is a lower bound: it can stop a week under the floor, it
    cannot show that a week is over it."""
    return week_left(now, _newest)


def free_gib(folder: Path) -> float:
    """The free space of the disk that holds *folder*."""
    while not folder.exists():
        folder = folder.parent
    return shutil.disk_usage(folder).free / 1024**3


def reason_to_wait(settings: Settings, folder: Path, anyway: bool = False, *,
                   left: Callable[[float], float] | None = None, free: Callable[[Path], float] = free_gib) -> str:
    """Why no review may start on this machine now, empty when one may. No reading of the week is said on stderr.
    *anyway* asks the quick meter only, which still stops a week read under the floor."""
    left = left or (week_left_at_most if anyway else week_left)
    room = free(folder)
    if room < MIN_FREE_GIB:
        return f"{room:.0f} GiB free on the disk, under {MIN_FREE_GIB}"
    try:
        week = left(time.time())
    except MeterError as error:
        print(f"session-review: WARNING Claude's weekly meter cannot be read, the review starts: {error}",
              file=sys.stderr)
        return ""
    if week < settings.min_claude_week_left_percent:
        return f"{week:.0f} % of Claude's week left, under {settings.min_claude_week_left_percent:g} %"
    return ""


def _items(answer: object, key: str, path: str) -> list[dict[str, object]]:
    items = answer.get(key) if isinstance(answer, dict) else None
    if not isinstance(items, list):
        raise ApiError(f"GET {path} answered no {key}")
    return [item for item in items if isinstance(item, dict)]


def server_is_free(api: Api, repo: str) -> bool:
    """Whether no review job waits for a machine, so that a push is reviewed at once. GitHub can list a run for minutes
    before it shows the run's jobs (404): then no machine is known to be free, and the review of the session starts."""
    active: list[dict[str, object]] = []
    for state in ("queued", "in_progress"):
        path = f"repos/{repo}/actions/runs?status={state}&event=pull_request&per_page={RUNS_READ + 1}"
        active += _items(api("GET", path, None), "workflow_runs", path)
    if len(active) > RUNS_READ:
        return False
    for run in active:
        path = f"repos/{repo}/actions/runs/{run.get('id')}/jobs?per_page=100"
        try:
            jobs = _items(api("GET", path, None), "jobs", path)
        except ApiError as error:
            if error.status != HTTPStatus.NOT_FOUND:
                raise
            print(f"session-review: WARNING GitHub lists run {run.get('id')} and does not show its jobs yet, so no "
                  f"server is known to be free and the review starts: {error}", file=sys.stderr)
            return False
        if any(job.get("name") == REVIEW_JOB and job.get("status") == "queued" for job in jobs):
            return False
    return True
