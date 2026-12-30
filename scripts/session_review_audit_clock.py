"""GitHub's call limit and GitHub's time, read in one call before a pass judges anything.

Every rule of the audit compares a time of this machine's logs with a time of GitHub's records. The reset of the call
limit says nothing about the clock, because any time within the hour is a good one; the ``Date`` of the answer does.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping
from email.utils import parsedate_to_datetime

from session_review_github import API_TIMEOUT_SECONDS, Api, ApiError, answered

LIMIT_PATH = "rate_limit"
#: UNVALIDATED: judgements. ``CALLS_KEPT`` GitHub calls an hour are left to everything else on this login.
CALLS_KEPT, CLOCK_SECONDS = 500, 120.0
AHEAD = "seconds_ahead"
Ran = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


class CannotRun(RuntimeError):
    """This pass can prove nothing; the next one tries again."""


def run_gh(argv: list[str]) -> subprocess.CompletedProcess[str]:
    """One gh call with the environment's login."""
    try:
        return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", check=False,
                              timeout=API_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ApiError(f"{' '.join(argv)} did not run: {error}") from error


def with_clock(api: Api, run: Ran = run_gh, clock: Callable[[], float] = time.time) -> Api:
    """*api*, whose answer for the call limit also says how far GitHub's clock is ahead of this machine's."""
    def call(method: str, path: str, body: Mapping[str, object] | None) -> object:
        if path != LIMIT_PATH:
            return api(method, path, body)
        done = answered(lambda: run(["gh", "api", "--include", LIMIT_PATH]))
        head, _blank, text = done.stdout.replace("\r\n", "\n").partition("\n\n")
        date = re.search(r"^date:\s*(.+?)\s*$", head, re.IGNORECASE | re.MULTILINE)
        if done.returncode or date is None:
            raise ApiError(f"GET {LIMIT_PATH} exited {done.returncode} without a time: {done.stderr.strip()[:300]}")
        return {**json.loads(text), AHEAD: parsedate_to_datetime(date[1]).timestamp() - clock()}

    return call


def check_budget_and_clock(api: Api) -> None:
    """Refuse a pass that GitHub's limit cannot pay for, or whose clock is wrong."""
    answer = api("GET", LIMIT_PATH, None)
    resources = answer.get("resources") if isinstance(answer, Mapping) else None
    core = resources.get("core") if isinstance(resources, Mapping) else None
    ahead = answer.get(AHEAD) if isinstance(answer, Mapping) else None
    if not isinstance(core, Mapping) or not isinstance(ahead, (int, float)):
        raise CannotRun("GitHub answered no call limit or no time")
    if abs(ahead) > CLOCK_SECONDS:
        raise CannotRun(f"this machine's clock is wrong: GitHub's is {ahead:.0f} s ahead")
    left = int(str(core["remaining"]))
    if left < CALLS_KEPT:
        raise CannotRun(f"GitHub's call limit is nearly used: {left} left, {CALLS_KEPT} are kept free")
