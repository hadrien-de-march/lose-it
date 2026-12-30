"""The reads of a finished run's result wait for GitHub's call limit instead of losing the run (hstack#8248).

By then the tests have ended: refused for the limit, the request would say "no result", and the same tests would run
again. Ported from the reference consumer's ``pytest_offload_fetch.py``. Only a refusal for the limit waits; every other
failure is answered at once. The caller has given its slot back before, so no other run waits for this one, and a push
never waits. What the reads return is proven against the recorder's seal as before (``agent_pytest_github.collect``).

Guard tests: tests/test_agent_pytest_result_wait.py
"""

from __future__ import annotations

import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

from agent_pytest_github import RemoteRefusal, Runner, say
from agent_pytest_url import scrubbed

#: The longest one result waits, over all its reads: no pause is started that would end here or later, and no read
#: follows a pause from which a loaded machine woke here or later. GitHub's window is one hour, so a reset is at most
#: 60 min away.
RESULT_WAIT_SECONDS = 65 * 60
#: Past the reset the refusal named, so that the read lands in the new window.
RESET_MARGIN_SECONDS = 5
#: The pause when the refusal names no reset (GitHub's own never does): at most 12 of them end before the bound.
UNNAMED_RESET_PAUSE_SECONDS = 300
#: The ``gh`` wrapper's own refusal, sent nowhere: its quota floor (hstack#3982).
QUOTA_FLOOR_EXIT = 75
LIMIT_TEXT = re.compile(r"rate limit|HTTP 429", re.IGNORECASE)
#: The floor's words (``safety-hooks/bin/gh_quota_argv.py``): "The bucket resets at 19:06:29 CET (in 455 s)."
NAMED_RESET = re.compile(r"resets at [^(]*\(in (\d+) s\)")


def call_limited(answer: subprocess.CompletedProcess[str]) -> bool:
    return answer.returncode == QUOTA_FLOOR_EXIT or (
        answer.returncode != 0 and LIMIT_TEXT.search(answer.stderr) is not None)


@dataclass(frozen=True)
class Wait:
    sleep: Callable[[float], None]
    monotonic: Callable[[], float]
    wall: Callable[[], float]
    #: False for a push: it refuses at once, as it did before.
    allowed: bool


@dataclass
class PatientRunner:
    """A ``Runner`` for the reads of run ``run_id``'s result: it asks again once the call limit has reset, for
    RESULT_WAIT_SECONDS from the first refusal, then raises RemoteRefusal."""

    run: Runner
    run_id: int
    wait: Wait
    deadline: float | None = None  # on ``wait.monotonic``, from the first refusal

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        while call_limited(answer := self.run(argv, cwd)):
            self.pause(answer.stderr)
        return answer

    def pause(self, refusal: str) -> None:
        named = NAMED_RESET.search(refusal)
        seconds = int(named[1]) + RESET_MARGIN_SECONDS if named else UNNAMED_RESET_PAUSE_SECONDS
        if not self.wait.allowed:
            self.give_up("a push does not wait for it", refusal)
        now = self.wait.monotonic()
        self.deadline = now + RESULT_WAIT_SECONDS if self.deadline is None else self.deadline
        if now + seconds >= self.deadline:
            self.give_up(f"a result waits at most {RESULT_WAIT_SECONDS} s for it", refusal)
        say(f"the tests of run {self.run_id} FINISHED; GitHub's call limit refused the read of their result: reading "
            f"it again at {self.at(seconds)}, no slot is held meanwhile")
        self.wait.sleep(seconds)
        if self.wait.monotonic() >= self.deadline:
            self.give_up(f"the pause ended past the {RESULT_WAIT_SECONDS} s a result waits at most", refusal)

    def at(self, seconds: float) -> str:
        return time.strftime("%H:%M:%S %Z", time.localtime(self.wait.wall() + seconds))

    def give_up(self, why: str, refusal: str) -> NoReturn:
        last = (scrubbed(refusal).strip().splitlines() or ["(no message)"])[-1][:300]
        raise RemoteRefusal(f"the tests of run {self.run_id} FINISHED, but until {self.at(0)} GitHub's call limit "
                            f"refused the read of their result ({why}; it said: {last})")
