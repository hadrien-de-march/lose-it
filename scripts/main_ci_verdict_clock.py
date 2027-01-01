"""The bound in TIME of the Main CI supersede decision: main gets a verdict within 45 minutes of asking for one.

``main_ci_verdict_starvation`` counts runs: five without a verdict can take hours. Two rules bound the time:

* KEEP: once a waiting line has asked for a verdict for ``overdue_sec``, its oldest BEGUN run is not cancelled.
* END: a run that was cancelled, but whose last job (``if: always()``) still waits for a machine, holds its line and
  can give no verdict. It is ended whatever the other bounds say, and it is never the one kept.

One clock per LINE: under ``main_ci.mode_select`` a push run ends green without running a test, so it answers nothing
for the dispatched and scheduled runs. The clock starts at the oldest run no verdict has answered, not at the last
verdict: a repository that merges twice a day has one of hours ago, and nothing waits there until the next merge.
"""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_dispatch_supersede import VERIFICATION_EVENTS
from main_ci_supersede_model import CancelAction, MainCiRun
from main_ci_verdict_starvation import VERDICT_CONCLUSIONS

#: How long a line may ask for a verdict before its oldest begun run is kept (``MAIN_CI_VERDICT_OVERDUE_MIN``).
DEFAULT_OVERDUE_MIN = 45
#: The statuses of a run that has its line: its jobs exist. ``pending`` has none, and GitHub may drop it.
BEGUN = frozenset({"queued", "in_progress"})
PUSH_LINE, VERIFICATION_LINE = "push", "verification"
#: The key of the clock in the run-list object ``main_ci_supersede_runs.sh`` prints.
PAYLOAD_KEY = "verdict_clock"


@dataclasses.dataclass(frozen=True)
class VerdictClock:
    """What ``main_ci_verdict_clock_read`` measured, and the bound."""

    waiting_since: Mapping[str, int]
    cancelled: frozenset[int]  # begun runs GitHub says were cancelled, with a job still waiting for a machine
    unread: Mapping[int, str]  # begun runs whose jobs could not be read, and why
    overdue_sec: int


def line_of(run: MainCiRun) -> str | None:
    """The waiting line of a run, or ``None`` for one that gives main no full verdict (quality-only, delta)."""
    if run.event == "push":
        return PUSH_LINE
    return VERIFICATION_LINE if run.event in VERIFICATION_EVENTS and run.verified_sha is not None else None


def waiting_since(runs: Sequence[MainCiRun]) -> dict[str, int]:
    """Since when each line waits for a verdict: the oldest run none has answered, or the last verdict if later."""
    since = {}
    for line in (PUSH_LINE, VERIFICATION_LINE):
        rows = [run for run in runs if line_of(run) == line]
        ended = [run for run in rows if run.status == "completed"]
        verdict = max((run.updated_epoch for run in ended if run.conclusion in VERDICT_CONCLUSIONS), default=0)
        asked = [run.created_epoch for run in rows if run.status != "completed" or run.updated_epoch > verdict]
        if asked:
            since[line] = max(verdict, min(asked))
    return since


def begun_with_a_successor(runs: Sequence[MainCiRun]) -> list[MainCiRun]:
    """The begun runs a newer live run of the same line waits behind: the only ones that can hold a line."""
    live = [run for run in runs if run.status != "completed" and line_of(run) is not None]
    newest = {line_of(run): run.run_id for run in sorted(live, key=lambda run: (run.created_epoch, run.run_id))}
    return [run for run in live if run.status in BEGUN and newest[line_of(run)] != run.run_id]


def end_cancelled_holders(
    superseded: Sequence[MainCiRun], why: Mapping[int, str], by: Mapping[int, int], clock: VerdictClock | None,
    log: Callable[[str], None],
) -> list[CancelAction]:
    """The end of each superseded run that was cancelled before; one GitHub gave no answer about is only named."""
    if clock is None:
        log("no verdict clock in the run list: the bound in time is not applied, and no cancelled run is ended")
        return []
    for run in superseded:
        if run.run_id in clock.unread:
            log(f"run {run.run_id}: not known whether it was cancelled, so it is not ended: {clock.unread[run.run_id]}")
    return [
        CancelAction(
            run.run_id, run.status, run.run_attempt, run.did_start,
            f"{run.status} {why[run.run_id]} (already cancelled, and a job that waits for a machine holds the line)",
            by.get(run.run_id), already_cancelled=True,
        )
        for run in superseded
        if run.run_id in clock.cancelled
    ]


def kept_runs(
    runs: Sequence[MainCiRun], clock: VerdictClock | None, now_epoch: int, log: Callable[[str], None]
) -> set[int]:
    """The runs to leave as they are: each one GitHub gave no answer about, and in a line that has waited too long the
    oldest begun one that was not cancelled."""
    if clock is None:
        return set()
    kept = set(clock.unread)
    for line, since in clock.waiting_since.items():
        rows = [run for run in runs if line_of(run) == line and run.status in BEGUN]
        begun = [run for run in rows if run.run_id not in clock.cancelled]
        if now_epoch - since < clock.overdue_sec or not begun:
            continue
        oldest = min(begun, key=lambda run: (run.created_epoch, run.run_id))
        kept.add(oldest.run_id)
        log(
            f"protect: run {oldest.run_id} ({oldest.status}, head {oldest.head_sha[:9]}) is the oldest begun run of the "
            f"{line} line, which has no verdict for {(now_epoch - since) // 60} min >= {clock.overdue_sec // 60} min"
        )
    return kept


def clock_from_payload(payload: object, overdue_sec: int) -> VerdictClock | None:
    """The clock beside the runs, or ``None``. A malformed one raises: read as empty, it would keep no run."""
    if not isinstance(payload, dict) or PAYLOAD_KEY not in payload:
        return None
    raw = payload[PAYLOAD_KEY]
    since, cancelled, unread = (
        raw.get(name) if isinstance(raw, dict) else None for name in ("waiting_since", "cancelled", "unread")
    )
    if not isinstance(since, dict) or not isinstance(cancelled, list) or not isinstance(unread, dict):
        raise ValueError(f"{PAYLOAD_KEY!r} must hold waiting_since, cancelled and unread, got {raw!r:.200}")
    if any(type(value) is not int for value in (*since.values(), *cancelled)):
        raise ValueError(f"{PAYLOAD_KEY!r} holds an epoch or a run id that is not an integer: {raw!r:.200}")
    return VerdictClock(
        waiting_since={str(line): epoch for line, epoch in since.items()}, cancelled=frozenset(cancelled),
        unread={int(run_id): str(reason) for run_id, reason in unread.items()}, overdue_sec=overdue_sec,
    )
