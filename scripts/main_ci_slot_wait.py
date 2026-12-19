#!/usr/bin/env python3
"""Wait for a dispatched Main CI full run to appear in the ONE slot.

After ``gh workflow run`` a dispatcher needs two answers, and neither is in the
dispatch's own output: WHICH run it made, and — while that run has no jobs —
whether it is queued behind a job-bearing run that is holding the slot. A
queued run with no jobs is only explicable while some other full run occupies
the slot, and that holder is exactly the run a count-bounded listing loses, so
the holder question is read through ``main_ci_slot.live_rows``.

The wait is bounded, and the bound is the DEADLINE: no sleep runs past it, no
probe starts after it, and every ``gh`` call a probe makes runs under the time
left (``main_ci_gh.time_budget``) — a stalled request is killed and the wait
raises ``ProbeError`` rather than outliving its deadline. That matters because
a wait with no deadline is a hang and a hang in a merge wrapper reads as a hung
merge. The poll interval must be positive, because a zero poll is a busy loop
against the GitHub API rate limit every other agent on the host shares.

Every ``main_ci_slot`` call goes through the module attribute, so a test that
replaces ``main_ci_slot.gh`` reaches these readings too.

Ported from the porting program's donor ``main_ci_slot.py`` by Prompt 13 of
``coordination/implementation_plans/2026-09-11_qtp-to-hstack-porting-mpp.md``.

Guard test: tests/test_main_ci_slot_wait.py
"""

from __future__ import annotations

import math
import sys
import time
from collections.abc import Callable
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_gh  # noqa: E402
import main_ci_slot  # noqa: E402
from main_ci_slot_run import Run  # noqa: E402


def slot_state(target: main_ci_slot.SlotTarget, since_id: int) -> tuple[Run | None, bool]:
    """``(newest dispatched run above the baseline, does any OTHER live run hold the slot)``."""
    latest = main_ci_slot.newest_above(target, since_id)
    if latest is not None and latest.executing:
        # Our own run has jobs, so the slot holder is ours; skipping the holder
        # question saves one listing per live status on every happy-path poll.
        return latest, True
    return latest, main_ci_slot.slot_held_by_other(target, latest.run_id if latest is not None else 0)


def wait_for_new_run(
    target: main_ci_slot.SlotTarget,
    since_id: int,
    timeout: float,
    poll: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[Run | None, bool]:
    """Poll for a dispatched run newer than ``since_id``; stop early once it has jobs.

    Returns the last reading AT the deadline: each sleep is capped at the time
    remaining, and a sleep that reaches the deadline returns rather than
    probing again. The caller reports a run that never started (or never
    appeared) from that reading. ``clock`` and ``sleep`` are injectable so the
    bound is testable without waiting.
    """
    if not math.isfinite(timeout) or timeout < 0:
        raise ValueError(f"wait_for_new_run: timeout must be a finite number of seconds >= 0; got {timeout!r}")
    if not math.isfinite(poll) or poll <= 0:
        raise ValueError(f"wait_for_new_run: poll must be a finite number of seconds > 0; got {poll!r}")
    deadline = clock() + timeout
    while True:
        with main_ci_gh.time_budget(deadline - clock()):
            latest, holder = slot_state(target, since_id)
        remaining = deadline - clock()
        if (latest is not None and latest.executing) or remaining <= 0:
            return latest, holder
        sleep(min(poll, remaining))
        if clock() >= deadline:
            return latest, holder
