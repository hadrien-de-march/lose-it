#!/usr/bin/env python3
"""The ATTEMPT is the janitor's unit of work — the run RECORD is not.

Three measured defects, ONE missing concept. Every arm of the CI janitor
reasoned about a *run* as though a run were a single piece of work, when what
actually executes is an ATTEMPT: `gh run rerun` starts attempt N+1 on the SAME
run id, resetting `run_started_at` and the job list while `created_at`, the id
and the run's own status summary keep describing the ORIGINAL run.

  * **#7201 — the rerun cancels the attempt it is trying to recover.** Sweep 2
    fires on *"no non-cancelled CI verdict (>5min)"*, which describes the
    VERDICT and says nothing about whether an attempt is RUNNING. Ticks are
    ~180s apart and a `pytest-unit` lane needs far longer, so each tick killed
    the lane the previous tick started: PR #7191 head `5dccb8e46` was rerun at
    22:00:14Z (attempt 1) and again at 22:04:04Z (attempt 2), reaching attempt 3
    in ten minutes with no lane completing. Four PRs sat at 6-7 cancelled
    attempts. The sweep already states the underlying constraint on its
    lanes-only path — *"GitHub refuses sibling job reruns once an attempt is in
    flight"* — and did not apply it to the rerun decision.
  * **#7205 — the zombie reaper ages runs by `created_at`.** For a rerun that
    is the ORIGINAL run's birth and never moves, so a freshly restarted attempt
    presents as a multi-hour-old queued zombie the instant it re-enters
    `queued` and is cancelled ~30-40s in. It cannot escape BY CONSTRUCTION: the
    run only gets older. Measured on PR #7198 run `32403195283`, cancelled at
    attempt 18 with `created_at` 8h32m old and `run_started_at` 58s old.
  * **#7379 — a rerun replays the ORIGINAL merge ref.** A `pull_request` run
    tests a merge of the head with the base AS IT STOOD when the event fired,
    and a rerun re-executes THAT commit. A head whose red is a base defect can
    therefore never be rerun green — 6 of 14 open PRs on 2026-08-23. That half
    is deterministic, so no timing concept reaches it; it needs an explicit
    verdict (see ``base_state`` in ci-janitor-sweeps.sh) rather than an
    unbounded retry.

This module owns the first two concepts as PURE functions so every arm measures
with one ruler:

  ``attempt_age_seconds`` — age of the WORK, from `run_started_at`, with
  `created_at` used only when the run carries no attempt start at all.

  ``live_job_statuses`` / ``rerun_readiness`` — whether the CURRENT attempt is
  still executing, which is a property of its JOBS and not of the run's status
  summary. GitHub marks a run `completed`/`cancelled` as soon as cancellation is
  requested, while self-hosted lanes keep executing; a rerun issued in that
  window is precisely what killed them.

WHAT THIS MUST NOT BECOME
=========================
The janitor exists because runs DO get stuck, so every gate here only ever
DELAYS a rerun — none of them can refuse one forever. A permanently "in flight"
attempt is sweep 5's subject (it force-cancels, after which the jobs read
terminal and this gate opens), and the grace window is a rate limit measured in
minutes against a defect that burned an attempt every ~230 seconds.

The CLI reads ``{"run": {...}, "jobs": [...]}`` on stdin and prints one
``<verdict>|<why>`` token — the same stdout-token contract the sweeps' other
bash-called oracles use, because a non-zero return would abort the tick under
``set -e``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from typing import Any

from ci_janitor_decision import HOLD, INDETERMINATE, READY, Decision

#: A job is terminal exactly when GitHub says `completed`; every other status
#: (`queued`, `in_progress`, `waiting`, `pending`, `requested`) can still move.
#: Enumerated on the TERMINAL side because the live side is open-ended — a
#: status GitHub adds later must read as "can still move", never as "finished".
TERMINAL_JOB_STATUS = "completed"

#: Minimum age of the CURRENT attempt before the janitor may replace it.
#: NOT a guess: the janitor ticks every ~180s and #7201's measured re-fire was
#: 230s, so anything below ~4 ticks leaves the loop reachable. 600s bounds a run
#: to ~6 attempts/hour instead of the ~15/hour observed, and costs at most ten
#: minutes of recovery latency on a genuinely stuck run — a delay, never a
#: refusal.
DEFAULT_ATTEMPT_GRACE_SECONDS = 600


def parse_epoch(value: str, *, field: str) -> int:
    """ISO-8601 (Z-suffixed) -> unix seconds. Never silently returns a sentinel."""
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"unparseable {field} {value!r}: {exc}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)  # noqa: UP017 - runs under Python 3.9 too
    return int(parsed.timestamp())


def attempt_start_field(run: dict[str, Any]) -> tuple[str, str]:
    """``(field_name, value)`` for the start of the run's CURRENT attempt.

    `run_started_at` RESETS on every rerun; `created_at` does not, and reading
    it is #7205 exactly. It is kept only as the fallback for a payload that
    carries NO attempt start at ALL, and the field NAME is returned so every
    caller can say which one it used.

    A PRESENT but MALFORMED `run_started_at` (`42` instead
    of a timestamp string) must NOT silently fall through to `created_at` the
    same way an ABSENT key does — that is #7205 by a different route, the
    original run's creation time standing in for the current attempt's start,
    just triggered by bad data instead of missing data. Only a key that is
    genuinely absent falls back; a key that is present but unusable is loud.
    """
    if "run_started_at" in run:
        started = run["run_started_at"]
        if isinstance(started, str) and started:
            return "run_started_at", started
        raise ValueError(
            f"run_started_at is present but not a non-empty string: {started!r}"
        )
    created = run.get("created_at")
    if isinstance(created, str) and created:
        return "created_at", created
    raise ValueError("run carries neither run_started_at nor created_at")


def attempt_age_seconds(run: dict[str, Any], *, now_epoch: int) -> int:
    """Seconds since the CURRENT attempt began — never since the run was created."""
    field, value = attempt_start_field(run)
    return now_epoch - parse_epoch(value, field=field)


def live_job_statuses(jobs: list[Any]) -> list[str]:
    """Every non-terminal job status in the run's CURRENT attempt.

    ``/actions/runs/<id>/jobs`` returns the latest attempt only, so a non-empty
    answer here means work is executing RIGHT NOW under this run id.
    """
    live: list[str] = []
    for index, job in enumerate(jobs):
        # `job.get(...)` on a non-dict element (e.g. a
        # `null` entry in `jobs`) raised AttributeError, crashing the CLI
        # with exit 1 and NO token at all — the exact contract this whole
        # module promises never to break.
        if not isinstance(job, dict):
            raise ValueError(f"job[{index}] is not an object: {job!r}")
        status = job.get("status")
        if not isinstance(status, str) or not status:
            raise ValueError(f"job[{index}] has no usable status: {status!r}")
        if status != TERMINAL_JOB_STATUS:
            live.append(status)
    return live


def rerun_readiness(
    *,
    run: dict[str, Any],
    jobs: list[dict[str, Any]],
    now_epoch: int,
    grace_seconds: int = DEFAULT_ATTEMPT_GRACE_SECONDS,
) -> Decision:
    """May the janitor replace this run's current attempt with a new one?

    HOLD is always temporary — the next tick re-asks — so neither branch can
    strand a genuinely stuck run. The age is read first: a start time that cannot
    be read is a data fault to report, also while a job is live.
    """
    age = attempt_age_seconds(run, now_epoch=now_epoch)
    live = live_job_statuses(jobs)
    if live:
        return Decision(
            HOLD,
            f"the CURRENT attempt is IN FLIGHT ({len(live)} live job(s): "
            f"{','.join(sorted(set(live)))}) — a rerun starts a new attempt and "
            f"CANCELS this one, which is issue #7201's loop; the run's own "
            f"status summary goes terminal before its lanes do",
        )
    if age < grace_seconds:
        return Decision(
            HOLD,
            f"the current attempt started {age}s ago (< {grace_seconds}s grace) — "
            f"the janitor ticks every ~180s, so rerunning inside the grace is the "
            f"#7201 rate loop; retried on a later tick",
        )
    return Decision(
        READY,
        f"no job of the current attempt is live and the attempt is {age}s old "
        f"(>= {grace_seconds}s grace)",
    )


def readiness_or_indeterminate(
    payload: object, *, now_epoch: int, grace_seconds: int
) -> Decision:
    """``rerun_readiness`` over a raw payload; unreadable input is INDETERMINATE.

    Unreadable is NOT ready: the caller must refuse the rerun rather than let a
    data fault pass as permission, matching every other probe in the sweeps.

    ``payload`` is untyped ``object``, not ``dict[str, Any]``: decoded JSON
    `null` or a bare list satisfies neither type checker nor caller intent,
    but nothing PREVENTS ``json.loads`` from producing one, and
    ``payload.get(...)`` on either crashed with an uncaught AttributeError —
    exit 1, no token at all, breaking the one contract every docstring in this
    module cluster promises.
    """
    if not isinstance(payload, dict):
        return Decision(
            INDETERMINATE, f"payload is not an object: {payload!r}"
        )
    run = payload.get("run")
    jobs = payload.get("jobs")
    if not isinstance(run, dict) or not isinstance(jobs, list):
        return Decision(INDETERMINATE, "payload must be {'run': {...}, 'jobs': [...]}")
    try:
        return rerun_readiness(
            run=run, jobs=jobs, now_epoch=now_epoch, grace_seconds=grace_seconds
        )
    except ValueError as exc:
        return Decision(INDETERMINATE, str(exc))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="rerun-readiness oracle for one run")
    parser.add_argument(
        "--now-epoch",
        type=int,
        default=None,
        help="unix seconds to measure the attempt against (default: now); tests pin it",
    )
    parser.add_argument(
        "--grace-seconds",
        type=int,
        default=DEFAULT_ATTEMPT_GRACE_SECONDS,
        help="minimum age of the current attempt before it may be replaced",
    )
    return parser


def _emit(decision: Decision) -> None:
    """Write the token to stdout ALWAYS, and mirror it to stderr when it is
    ``INDETERMINATE``: exit stays 0 either way — a
    non-zero return would abort the janitor tick under ``set -e``, the
    documented contract this whole module cluster shares — but a detected
    failure must not be invisible to process supervision and logs just
    because the tick correctly kept going.
    """
    sys.stdout.write(decision.token())
    if decision.verdict == INDETERMINATE:
        print(decision.token(), file=sys.stderr)


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        _emit(Decision(INDETERMINATE, f"stdin is not valid JSON: {exc}"))
        return 0
    now_epoch = args.now_epoch
    if now_epoch is None:
        now_epoch = int(dt.datetime.now(dt.timezone.utc).timestamp())  # noqa: UP017 - runs under Python 3.9 too
    if args.grace_seconds < 0:
        _emit(
            Decision(
                INDETERMINATE, f"--grace-seconds must be >= 0, got {args.grace_seconds}"
            )
        )
        return 0
    _emit(
        readiness_or_indeterminate(
            payload, now_epoch=now_epoch, grace_seconds=args.grace_seconds
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
