#!/usr/bin/env python3
"""Decide whether a non-completed Actions run is a ZOMBIE that can never progress.

Two measured incidents, ONE root shape: a run that GitHub still reports as live
while nothing inside it can ever move again. Such a run keeps its branch (or
`main-ci-<ref>-full`) concurrency slot, so the run on the CURRENT head sits
`pending` with `jobs=0` beside an IDLE runner — and every documented reading of
that state says WAIT, which is the one action that never resolves it.

  * issue #7503 — STRANDED (all jobs terminal). PR #7496 was pushed four times
    in ~30 min; `PR CI Supersede Cancel` cancelled the two most recent
    superseded heads and left run 32907553720 on the OLDEST alive. It read
    `in_progress` with every one of its 12 jobs `completed` (success /
    cancelled / skipped). Zero live jobs; the run never closed; the current
    head's run waited ~15 min while `mac-5` read `online busy=false`.
  * issue #7390 — WEDGED (the aggregate queued behind cancelled deps). On PR
    #7356, run 32731277106 had six lanes externally cancelled at the same
    instant and its `ci` aggregate job sat `queued` forever: every job it
    `needs:` was already cancelled, so it can never start and the run can never
    reach a terminal state. `gh run rerun` then REFUSES ("This workflow is
    already running"), because GitHub considers the run live on the strength of
    the very job that can never start.

WHAT THIS MODULE IS NOT ALLOWED TO CONFUSE THE ZOMBIE WITH
==========================================================
The VICTIM of #7503 — a run legitimately queued behind a held slot — presents as
`pending`/`queued` with NO jobs at all. Reaping it would be the janitor
destroying the very run the zombie is starving. A run with an empty job list is
therefore ALWAYS `alive` here, unconditionally, and no idle time changes that.

Likewise a run whose lanes are all `queued` under pool saturation has nothing
moving either — indistinguishable from the wedge by MOVEMENT alone. The
discriminator is a CANCELLED sibling: a queued job with a cancelled sibling and
no live job is the fail-fast/external-cancel signature of #7390, whereas a
capacity wait has no cancelled job at all. That test is required IN ADDITION to
an idle window as generous as sweep 1/4's runner-enforced stale line, so a slow
but healthy run is never mistaken for a wedge.

RECOVERY IS TWO EXISTING MECHANISMS, NOT A NEW ONE
==================================================
This module only decides. The caller (the zombie sweep of
ci-janitor-sweeps.sh) cancels via `janitor_cancel_run ... held`, whose
established escalation is exactly what both incidents needed: a plain cancel
that is ACCEPTED but does not take is proven still-live by the readback and
escalated to `force-cancel`. Making the run TERMINAL is the whole job here —
the rerun half of #7390's recovery is the runless-head sweep on the next tick,
which reruns the newest cancelled exact-head run for an open PR head that has
no non-cancelled CI run. Cancel-then-rerun, with the ordering constraint #7390
names satisfied by construction (a tick boundary separates them), and no
second rerun path to keep in sync.

The issue and PR numbers cited here are the DONOR repository's incident
records (this module was ported from a consumer's janitor); they name the
measured shapes, not issues in the repository running it.

``decide`` is PURE. The CLI reads ``{"run": {...}, "jobs": [...]}`` on stdin and
prints one ``<verdict>|<why>`` token, the same stdout-token contract the
sweeps' other bash-called oracles use (a non-zero return would abort the tick
under ``set -e``).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path
from typing import Any, NamedTuple

from ci_janitor_attempt import TERMINAL_JOB_STATUS
from ci_janitor_attempt import parse_epoch as _parse_epoch
from ci_janitor_decision import ALIVE, INDETERMINATE, REAP, Decision
from ci_janitor_run_capacity import _capacity_is_available
from ci_janitor_wedge_decision import _decide_no_live_job
from ci_janitor_wedge_witness import (
    DEFAULT_WITNESS_WINDOW_SECONDS,
    Confirmation,
    confirm,
    job_fingerprint,
    read_witness,
    record_witness,
)

#: Settle window for the STRANDED clause. Every job is terminal, so the run
#: genuinely cannot progress — but GitHub closes a finished run asynchronously,
#: and cancelling one in that window would be a race the janitor loses noisily.
#: 5 min is ~100x the observed close latency and still ~3x faster than the
#: 15-minute wait #7503 measured.
DEFAULT_SETTLE_GRACE_SECONDS = 300

#: Idle window for the WEDGED clause: 75m, a 60m max job cap + 15m margin.
#: The wedge is permanent, so a generous window costs only latency on a state
#: that never resolves on its own, while a short one would risk reaping a
#: healthy run whose lanes are queued for capacity. A DEFAULT, not a constant:
#: a repository whose jobs run longer than 60m passes its own runner-enforced
#: stale line through ``--wedge-idle-seconds`` so the two cannot disagree.
DEFAULT_WEDGE_IDLE_SECONDS = 4500

class Windows(NamedTuple):
    """The three clocks the oracle measures against, one value per knob.

    Carried as ONE value so the CLI, ``decide_or_indeterminate`` and the tests
    cannot pass two of them and silently default the third.
    """

    settle_grace_seconds: int = DEFAULT_SETTLE_GRACE_SECONDS
    wedge_idle_seconds: int = DEFAULT_WEDGE_IDLE_SECONDS
    witness_window_seconds: int = DEFAULT_WITNESS_WINDOW_SECONDS


#: Every job field the oracle READS. A caller projecting the jobs response
#: must keep every one of them: a projection that dropped `labels` made the
#: whole wedge arm unreachable while every oracle test still passed.
JOB_FIELDS = ("status", "conclusion", "started_at", "completed_at", "labels")

#: A job is terminal exactly when GitHub says `completed`; every other status
#: (`queued`, `in_progress`, `waiting`, `pending`, `requested`) can still move.
#: Enumerated as the LIVE side would be open-ended — new statuses must read as
#: "can still move", never as "terminal". ALIASED, not restated: the rerun gate
#: in ci_janitor_attempt decides attempt liveness from the same reading, and two
#: copies of "what counts as finished" is exactly the drift that let one arm
#: call an attempt dead while another watched it run.
_TERMINAL_JOB_STATUS = TERMINAL_JOB_STATUS


def _job_epochs(jobs: list[dict[str, Any]]) -> list[int]:
    """Every start/completion instant in the run's CURRENT attempt.

    MAX over BOTH timestamps, never either alone: a SKIPPED job can carry a
    `completed_at` from the PREVIOUS attempt (the same trap
    janitor_attempt_jobs_epoch documents), so the newest activity is the max of
    everything present.
    """
    epochs: list[int] = []
    for index, job in enumerate(jobs):
        for field in ("started_at", "completed_at"):
            raw = job.get(field)
            if raw in (None, ""):
                continue
            if not isinstance(raw, str):
                raise ValueError(f"job[{index}].{field} is not a string: {raw!r}")
            epochs.append(_parse_epoch(raw, field=f"job[{index}].{field}"))
    return epochs


def newest_activity_epoch(jobs: list[dict[str, Any]], *, fallback_epoch: int) -> int:
    """Newest job transition, or ``fallback_epoch`` when no job has moved yet."""
    epochs = _job_epochs(jobs)
    if not epochs:
        return fallback_epoch
    return max(max(epochs), fallback_epoch)


def _statuses(jobs: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for index, job in enumerate(jobs):
        status = job.get("status")
        if not isinstance(status, str) or not status:
            raise ValueError(f"job[{index}] has no usable status: {job.get('status')!r}")
        out.append(status)
    return out


def _decide_all_terminal(idle_seconds: int, settle_grace_seconds: int) -> Decision:
    """#7503: every job terminal and the run still open — it can never close itself."""
    if idle_seconds < settle_grace_seconds:
        return Decision(
            ALIVE,
            f"every job is terminal but the newest transition was {idle_seconds}s ago "
            f"(< {settle_grace_seconds}s settle window) — GitHub closes a finished run "
            f"asynchronously; not yet a stranded run",
        )
    return Decision(
        REAP,
        f"STRANDED (issue #7503): every job is terminal and the newest transition was "
        f"{idle_seconds}s ago (>= {settle_grace_seconds}s settle window), yet the run is "
        f"still open — zero live jobs can never close it, and it holds its concurrency "
        f"slot against the current head",
    )


def _never_reapable(
    run_status: str, jobs: list[dict[str, Any]]
) -> Decision | None:
    """The two shapes that are ALIVE before any clock is consulted."""
    if run_status == "completed":
        return Decision(ALIVE, "run already reports completed — nothing to reap")
    if not jobs:
        # The #7503 VICTIM shape. Never reapable, at any idle time.
        return Decision(
            ALIVE,
            "run has NO jobs — this is the shape of a run legitimately queued behind a "
            "held slot (the victim of a zombie, not the zombie); never reaped here",
        )
    return None


def decide(
    *,
    run_status: str,
    jobs: list[dict[str, Any]],
    now_epoch: int,
    run_started_epoch: int,
    runners: list[dict[str, Any]] | None = None,
    confirmation: Confirmation | None = None,
    settle_grace_seconds: int = DEFAULT_SETTLE_GRACE_SECONDS,
    wedge_idle_seconds: int = DEFAULT_WEDGE_IDLE_SECONDS,
) -> Decision:
    """Verdict for ONE run. Raises ``ValueError`` on unreadable job data.

    *runners* is the repo's self-hosted runner listing and *confirmation* is
    an EARLIER observation of this same run's job state. Omitting either makes
    the WEDGE branch unprovable and therefore ALIVE; the STRANDED branch needs
    neither.
    """
    never = _never_reapable(run_status, jobs)
    if never is not None:
        return never
    statuses = _statuses(jobs)
    if any(status == "in_progress" for status in statuses):
        return Decision(ALIVE, "at least one job is in_progress — the run is moving")
    idle_seconds = now_epoch - newest_activity_epoch(
        jobs, fallback_epoch=run_started_epoch
    )
    if all(status == _TERMINAL_JOB_STATUS for status in statuses):
        return _decide_all_terminal(idle_seconds, settle_grace_seconds)
    return _decide_no_live_job(
        jobs, statuses, idle_seconds, wedge_idle_seconds,
        _capacity_is_available(jobs, runners), confirmation,
    )


def _confirmation_for(
    jobs: list[dict[str, Any]],
    now_epoch: int,
    witness_file: Path | None,
    window_seconds: int = DEFAULT_WITNESS_WINDOW_SECONDS,
    *,
    idle_runner_seen: bool,
) -> Confirmation | None:
    """Compare this tick's job state to the last one, then record this tick,
    with its time only when it saw an idle runner (a full pool starts no clock).

    Every witness I/O fault is NAMED on stderr rather than swallowed. Neither
    kind can make this tick reap something it otherwise would not — both only
    postpone a confirmation — but a witness directory that is permanently
    unreadable disables WEDGED recovery forever while looking exactly like an
    endless run of first sightings.
    """
    if witness_file is None:
        return None
    fingerprint = job_fingerprint(jobs)
    prior, read_error = read_witness(witness_file)
    if read_error is not None:
        print(f"ci-janitor: witness UNREADABLE — {read_error}", file=sys.stderr)
    write_error = record_witness(witness_file, prior, fingerprint, now_epoch if idle_runner_seen else None)
    if write_error is not None:
        print(f"ci-janitor: witness UNWRITABLE — {write_error}", file=sys.stderr)
    return confirm(prior, fingerprint, now_epoch, window_seconds)


def _payload_fault(payload: object) -> str | None:
    """Why *payload* cannot be decided at all — ``None`` when it can.

    Checked BEFORE the witness is touched: a job entry that is not an object
    would otherwise crash the fingerprint with an AttributeError instead of
    reaching the INDETERMINATE the sweeps' taxonomy expects. ABSENT and EMPTY
    ``runners`` are different answers (unprovable vs a pool with nothing
    free), so only a PRESENT non-list is a fault.
    """
    if not isinstance(payload, dict):
        return f"payload is {type(payload).__name__}, not an object"
    run, jobs = payload.get("run"), payload.get("jobs")
    if not isinstance(run, dict) or not isinstance(jobs, list):
        return "payload must be {'run': {...}, 'jobs': [...]}"
    for index, job in enumerate(jobs):
        if not isinstance(job, dict):
            return f"job[{index}] is {type(job).__name__}, not an object"
    started = run.get("run_started_at") or run.get("created_at")
    if not isinstance(started, str) or not started:
        return "run carries no run_started_at/created_at"
    runners = payload.get("runners")
    if runners is not None and not isinstance(runners, list):
        return "payload 'runners' must be a list when present"
    return None


def decide_or_indeterminate(
    payload: object,
    *,
    now_epoch: int,
    witness_file: Path | None = None,
    windows: Windows = Windows(),
) -> Decision:
    """``decide`` over a raw payload, mapping unreadable input to INDETERMINATE.

    Unreadable is NOT alive and NOT reapable: the sweeps' established taxonomy
    makes a probe/data fault red the tick rather than let a skipped reaping
    decision pass as a clean one.
    """
    fault = _payload_fault(payload)
    if fault is not None or not isinstance(payload, dict):
        return Decision(INDETERMINATE, fault or "payload is not an object")
    run, jobs = payload["run"], payload["jobs"]
    started = run.get("run_started_at") or run.get("created_at")
    # The witness is READ before the verdict and WRITTEN after it, always —
    # including when the verdict is ALIVE. Recording only on a near-miss would
    # mean the confirming observation never exists, and the arm could never
    # fire at all. Only a measured idle runner starts its clock: a wait for a
    # full pool looks the same on every tick until the pool frees.
    confirmation = _confirmation_for(
        jobs, now_epoch, witness_file, windows.witness_window_seconds,
        idle_runner_seen=_capacity_is_available(jobs, payload.get("runners")) is True,
    )
    try:
        return decide(
            run_status=str(run.get("status", "")),
            jobs=jobs,
            runners=payload.get("runners"),
            confirmation=confirmation,
            now_epoch=now_epoch,
            run_started_epoch=_parse_epoch(started, field="run_started_at"),
            settle_grace_seconds=windows.settle_grace_seconds,
            wedge_idle_seconds=windows.wedge_idle_seconds,
        )
    except ValueError as exc:
        return Decision(INDETERMINATE, str(exc))


def _positive_seconds(raw: str) -> int:
    """argparse type: a window of zero or less would reap on first sight."""
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{raw!r} is not an integer") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"{raw!r} must be a positive number of seconds")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--now-epoch",
        type=int,
        default=None,
        help="unix seconds to measure idle against (default: now); tests pin it",
    )
    parser.add_argument(
        "--witness-file",
        default="",
        help=(
            "path holding the PREVIOUS observation of this run's job state. "
            "Without it the WEDGE arm can never be confirmed and never reaps"
        ),
    )
    for flag, default, what in (
        ("--settle-grace-seconds", DEFAULT_SETTLE_GRACE_SECONDS, "STRANDED settle window"),
        ("--wedge-idle-seconds", DEFAULT_WEDGE_IDLE_SECONDS, "WEDGED idle line"),
        ("--witness-window-seconds", DEFAULT_WITNESS_WINDOW_SECONDS, "wedge confirmation window"),
    ):
        parser.add_argument(
            flag, type=_positive_seconds, default=default,
            help=f"{what} in seconds (default: {default})",
        )
    return parser


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.stdout.write(
            Decision(INDETERMINATE, f"stdin is not valid JSON: {exc}").token()
        )
        return 0
    now_epoch = args.now_epoch
    if now_epoch is None:
        now_epoch = int(dt.datetime.now(dt.timezone.utc).timestamp())  # noqa: UP017 - runs under Python 3.9 too
    witness = Path(args.witness_file) if args.witness_file else None
    windows = Windows(
        args.settle_grace_seconds, args.wedge_idle_seconds, args.witness_window_seconds
    )
    sys.stdout.write(
        decide_or_indeterminate(
            payload, now_epoch=now_epoch, witness_file=witness, windows=windows
        ).token()
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
