"""Two observations, spaced apart — the only sound proof that a run is WEDGED.

Every single-sample version of this test was an inference, and three review
rounds each found another legitimate reason a job can sit `queued`: an
environment-approval gate waiting on a human, a saturated runner pool,
job-level concurrency, and a runner that went idle a moment before the probe.
The jobs response carries no dependency or queue-cause information at all, so
no amount of narrowing can turn "queued beside a cancelled job" into "can never
start".

What separates the two is TIME, not detail. A capacity wait, a concurrency
wait and an approval wait all RESOLVE — the pool frees, the group drains, a
human clicks — and every one of them changes the run's job state when it does.
A wedge is permanent and changes nothing, ever. So the janitor records what it
saw and reaps only when a LATER tick sees byte-identical state after a
confirmation window: a transient cause cannot survive two spaced samples, and
a wedge cannot fail to.

ONE transient cause does survive them: a pool that stays full for longer than
the window. The job state stands still all that time, and the first runner to
go idle is about to take the job. So the clock starts only at a tick that
measured an idle runner for a queued job: both samples must have seen one. A
tick with a full or unread pool records the job state WITHOUT a time. It starts
no clock and stops none, so a wedge on a busy pool is still confirmed by two
idle moments a window apart; but a job that moved meanwhile is not forgotten.

The cost is deliberate and small: the first sighting never reaps, so a genuine
wedge is cleared one window later than before. A wedged run is already
permanent by definition, and the alternative is force-cancelling healthy runs.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, NamedTuple

#: How long the SAME job state must persist across two observations. Well
#: above a concurrency wait's turnover (a full pool can last longer, see
#: above), well below the 75m idle line it sits inside, so it never becomes
#: the dominant delay.
DEFAULT_WITNESS_WINDOW_SECONDS = 900


class Confirmation(NamedTuple):
    """Did an EARLIER observation see this exact state long enough ago?"""

    confirmed: bool
    why: str


def job_fingerprint(jobs: list[dict[str, Any]]) -> str:
    """A stable digest of the job state a wedge would freeze.

    Includes the timestamps: a run that is merely slow still MOVES one of them
    between ticks, and that movement is exactly what disqualifies it.
    """
    rows = sorted(
        json.dumps(
            {field: job.get(field) for field in
             ("status", "conclusion", "started_at", "completed_at")},
            sort_keys=True,
        )
        for job in jobs
    )
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()[:32]


def read_witness(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """`(observation, None)`, or `(None, why)` when it could not be read.

    An absent witness is `(None, None)` — genuinely no earlier observation, the
    ordinary first-sighting case. An UNREADABLE one is `(None, why)`: it never
    reaps either, but the caller has to be able to SAY so, because a witness
    directory that cannot be read disables WEDGED recovery permanently and
    would otherwise look exactly like a first sighting forever.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot read the witness at {path}: {exc}"
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        return None, f"the witness at {path} is not valid JSON: {exc}"
    if not isinstance(payload, dict):
        return None, f"the witness at {path} is {type(payload).__name__}, not an object"
    return payload, None


def record_witness(
    path: Path,
    prior: dict[str, Any] | None,
    fingerprint: str,
    now_epoch: int | None,
) -> str | None:
    """Record this tick's observation. Returns why, if it could not be written.

    The `observed_epoch` is the moment this state was FIRST seen, and it must
    survive every tick that sees the same state again. Re-stamping it on each
    unchanged observation made the measured age equal ONE TICK INTERVAL
    forever, so the confirmation window could never be reached and the whole
    WEDGED arm was inert — the mechanism looked present and did nothing.

    So an unchanged fingerprint is left ALONE, and only a new or changed one
    starts a fresh clock.

    `now_epoch` is None when this tick saw no idle runner: the state is then
    written without a time, which `confirm` never accepts as an observation.
    """
    if prior is not None and prior.get("fingerprint") == fingerprint:
        if now_epoch is None or isinstance(prior.get("observed_epoch"), int):
            return None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"fingerprint": fingerprint, "observed_epoch": now_epoch}),
            encoding="utf-8",
        )
    except OSError as exc:
        return f"cannot write the witness at {path}: {exc}"
    return None


def confirm(
    prior: dict[str, Any] | None,
    fingerprint: str,
    now_epoch: int,
    window_seconds: int = DEFAULT_WITNESS_WINDOW_SECONDS,
) -> Confirmation:
    """Has this EXACT state been standing since an observation long enough ago?"""
    if prior is None:
        return Confirmation(False, "no earlier observation of this run yet")
    if prior.get("fingerprint") != fingerprint:
        return Confirmation(
            False,
            "the job state CHANGED since the last observation — something is "
            "still moving, which a wedge never does",
        )
    observed = prior.get("observed_epoch")
    if not isinstance(observed, int):
        return Confirmation(False, "no earlier observation beside an idle runner carries a usable timestamp")
    held = now_epoch - observed
    if held < window_seconds:
        return Confirmation(
            False,
            f"the same state has only been standing for {held}s "
            f"(< {window_seconds}s confirmation window)",
        )
    return Confirmation(
        True,
        f"the SAME job state has been standing for {held}s across two "
        f"observations (>= {window_seconds}s)",
    )
