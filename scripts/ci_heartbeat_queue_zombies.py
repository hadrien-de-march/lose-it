#!/usr/bin/env python3
"""Classify the repo's QUEUED Actions runs for ci-heartbeat.sh §7 — by ATTEMPT age.

Ported from a consumer's heartbeat (the donor), where the rule used to be a
heredoc inside ``ci-heartbeat.sh``. It lives in a module so a test can EXECUTE it, and so the age
it measures comes from the same ruler the janitor uses
(``ci_janitor_attempt.attempt_age_seconds``). The issue numbers below are the
DONOR repository's incident records; they name measured shapes, not issues in the
repository running this.

WHY ATTEMPT AGE, NEVER ``created_at`` (donor issue #7205)
==========================================================
For a RERUN, ``created_at`` is the ORIGINAL run's birth and never moves when an
attempt restarts. Aged by it, a freshly restarted attempt of an old run reads as a
multi-hour zombie the instant it re-enters ``queued`` — and once §7 cancels
zombies, it is cancelled seconds after it starts. It cannot escape by
construction, because the run only gets older (measured on the donor: cancelled
at attempt 18 with ``created_at`` 8h32m old and ``run_started_at`` 58s old).
``run_started_at`` resets on every rerun, so it says how old the work queued
RIGHT NOW is.

THE CAPACITY GATE (donor issue #5677)
=====================================
Age is only a PROXY for "this run can never start". Behind a drained pool, an
outage, or the §10c base throttle holding runners paused, a startable run ages
past 6h and looks identical to an immortal one; cancelling it destroys real work
and frees a slot no runner can fill. So the caller cancels only when
``pool_capacity`` says an ONLINE runner is EXPLICITLY idle. The per-runner
reading is ``ci_janitor_run_capacity.runner_idle_state``, the same one the
janitor's wedge argument uses, so the two cannot drift apart.

The pool-wide gate is only a cheap early out: an idle CPU-only runner says
nothing about a GPU job whose GPU runner is busy (agent-review HIGH). Before
cancelling ONE run, §7 fetches that run's jobs and ``run_capacity`` requires
EVERY queued job to have an online, explicitly idle runner carrying ALL of its
labels — matched by ``ci_janitor_run_capacity.queued_job_capacity``, the same
per-job match the janitor's wedge argument reads. Anything it cannot prove (a
label-less or unreadable job, an unreadable runner, a run with no queued job, a
truncated jobs page) blocks the cancel, and so does any sign in the FRESH jobs
that the run moved on after the queue snapshot (a job no longer ``queued``, a
runner assigned, a ``completed_at``).

THE SNAPSHOT ONLY NOMINATES (agent-review HIGHs on c733ef090, c834bd62d, e4d0eabac)
===================================================================================
Closed rule: the run object read last must prove id, attempt, queued status and
>6h attempt age; the snapshot only nominates. The reap list carries the
snapshot's attempt (``<id>@<attempt>``), and ``run-capacity`` refuses unless the
FRESH run object reports that id, that attempt, ``queued`` and its OWN
``run_started_at`` older than ``ZOMBIE_SECONDS``, and every fresh job reports
that attempt. The license lives in ``ci_heartbeat_zombie_license``.

A queued run whose ``run_started_at`` is missing or unparseable is UNDATED: it is
never a zombie candidate (``created_at`` is never substituted) and is not counted
toward DEEP QUEUE either, because that count is an attempt-age reading too. It is
named on its own operator-facing line instead, so a payload that stops carrying
the field is visible rather than silently reaped or silently dropped.

Three subcommands, all called by §7:

``classify QUEUE_JSON ALLOWLIST``
    DEEP QUEUE line, the machine-readable ``__ZOMBIE_IDS__`` line the caller
    reaps from, and the operator-facing ZOMBIE line.
    With ``--backoff-dir DIR --repo OWNER/REPO``, exact paired refusals are
    suppressed from the reap/report until their hourly state check, through
    ``ci_heartbeat_zombie_backoff``. Queue-depth counts remain unchanged.
``capacity RUNNERS_JSON``
    Two lines: ``has_capacity`` or ``saturated``, then the counts behind it.
``run-capacity RUNNERS_JSON JOBS_JSON --run-json RUN_JSON --run-id ID --snapshot-attempt N``
    Two lines: ``compatible`` or ``incompatible``, then the fresh-run-object or
    per-job reason. ``--now-epoch`` pins the clock for ``classify`` and ``run-capacity``.

An unreadable payload or allowlist exits 2 with ONE stderr line naming the file,
so the caller surfaces the cause instead of reading an empty report as "no
zombies".
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from ci_heartbeat_zombie_backoff import filter_zombies
from ci_heartbeat_zombie_license import (
    INCOMPATIBLE,
    ZOMBIE_SECONDS,
    attempt_age_evidence,
    attempt_identity_blocker,
    attempt_number,
    run_capacity,
)
from ci_janitor_run_capacity import runner_idle_state

#: Saturation signal: more than DEEP_QUEUE_MIN_RUNS attempts queued this long.
DEEP_QUEUE_SECONDS = 600
DEEP_QUEUE_MIN_RUNS = 5

#: Machine-readable prefix ci-heartbeat.sh §7 reads the reap list from. Bash
#: cannot import this constant, so the heartbeat spells it again and a test
#: executes both halves together.
ZOMBIE_IDS_PREFIX = "__ZOMBIE_IDS__"

HAS_CAPACITY = "has_capacity"
SATURATED = "saturated"

#: Exit code for an unreadable input; the caller names it as a probe failure.
EXIT_UNREADABLE = 2

#: Stands in for an absent/malformed snapshot attempt: one token per run, and the cancel defers.
UNKNOWN_ATTEMPT = "?"

#: One reap candidate: the run id and the ``run_attempt`` the queue snapshot aged.
Zombie = tuple[int, int | None]


def read_allowlist(path: Path) -> set[int]:
    """Run ids an operator has PERMANENTLY excused, ``#``-commented. A missing file means none."""
    allowed: set[int] = set()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return allowed
    for lineno, line in enumerate(raw.splitlines(), start=1):
        value = line.split("#", 1)[0].strip()
        if not value:
            continue
        try:
            allowed.add(int(value))
        except ValueError:
            raise ValueError(f"{path}:{lineno}: invalid run id {value!r}") from None
    return allowed


def classify(runs: list[object], *, allowed: set[int], now_epoch: int) -> tuple[list[Zombie], int, list[str]]:
    """``(zombies, attempts_queued_over_DEEP_QUEUE_SECONDS, undated)``, aged by the CURRENT attempt.
    Each zombie carries the snapshot's ``run_attempt`` (``None`` when absent or
    malformed), so the cancel can refuse a run re-run after this snapshot.
    ``undated`` names each run whose ``run_started_at`` is missing or
    unparseable: never a zombie, never counted, never aged by ``created_at``.

    A run without a readable integer id is a payload fault and is NAMED, never
    skipped: dropping rows silently is how a reaper stops reaping and still
    looks healthy.
    """
    zombies: list[Zombie] = []
    deep = 0
    undated: list[str] = []
    for index, run in enumerate(runs):
        if not isinstance(run, dict):
            raise ValueError(f"workflow_runs[{index}] is {type(run).__name__}, not an object")
        run_id = run.get("id")
        if not isinstance(run_id, int) or isinstance(run_id, bool):
            raise ValueError(f"workflow_runs[{index}] has no integer id: {run_id!r}")
        if run_id in allowed:
            continue
        age, why = attempt_age_evidence(run, now_epoch=now_epoch)
        if age is None:
            undated.append(f"{run_id} ({why})")
            continue
        if age > DEEP_QUEUE_SECONDS:
            deep += 1
        if age > ZOMBIE_SECONDS:
            zombies.append((run_id, attempt_number(run.get("run_attempt"))))
    return zombies, deep, undated


def report(zombies: list[Zombie], deep: int, undated: list[str]) -> list[str]:
    """The lines §7 reads: problems for the operator, plus the ``<id>@<attempt>`` reap list."""
    lines: list[str] = []
    if undated:
        lines.append(
            "UNDATED queued run(s), never zombie candidates and not counted toward DEEP QUEUE: "
            + ", ".join(undated)
            + " — only the current attempt's run_started_at can age a queued run (created_at is the "
            "ORIGINAL run's birth, so it would condemn a fresh rerun); nothing is cancelled for them"
        )
    if deep > DEEP_QUEUE_MIN_RUNS:
        lines.append(f"DEEP QUEUE: {deep} runs queued >10min — pool saturated")
    if zombies:
        ids = " ".join(str(run_id) for run_id, _attempt in zombies)
        reap = " ".join(f"{run_id}@{UNKNOWN_ATTEMPT if a is None else a}" for run_id, a in zombies)
        lines.append(f"{ZOMBIE_IDS_PREFIX} {reap}")
        lines.append(
            f"ZOMBIE queued runs (>6h): {ids} — aged by the CURRENT attempt's "
            "run_started_at, never created_at (a rerun keeps the original run's "
            "created_at). The cancel is gated on the runner pool having an "
            "online-idle slot AND on an idle runner carrying every queued job's "
            "labels, with the fresh run and jobs still at the snapshot's attempt and the "
            "fresh run object still queued with its own run_started_at >6h old; "
            "the outcome (cancelled, deferred or retried) is reported separately, and nothing is ever auto-allowlisted"
        )
    return lines


def _runner_name(runner: object) -> str:
    name = runner.get("name") if isinstance(runner, dict) else None
    return name if isinstance(name, str) and name else "<unnamed>"


def pool_capacity(runners: list[object]) -> tuple[str, str]:
    """``(state, detail)``: does ANY runner have a slot a queued run could start on?

    ``has_capacity`` only on an explicitly idle online runner. An unreadable
    runner counts AGAINST capacity: wrongly "saturated" defers a cancel by one
    tick, wrongly "has_capacity" cancels a run that could have started.
    """
    idle: list[str] = []
    busy = offline = unknown = 0
    for runner in runners:
        state = runner_idle_state(runner)
        if state is None:
            unknown += 1
        elif state:
            idle.append(_runner_name(runner))
        elif isinstance(runner, dict) and runner.get("status") == "online":
            busy += 1
        else:
            offline += 1
    detail = (
        f"{len(idle)} online-idle, {busy} online-busy, {unknown} UNKNOWN-busy-state "
        f"(status or busy unreadable), {offline} offline of {len(runners)} registered"
    )
    if idle:
        detail += " (idle: " + " ".join(idle) + ")"
    return (HAS_CAPACITY if idle else SATURATED), detail


def _read_json(path: Path) -> object:
    try:
        with path.open(encoding="utf-8") as handle:
            payload: object = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: not valid JSON: {exc}") from None
    return payload


def load_object(path: Path) -> dict[str, object]:
    """A single GitHub object response (e.g. ``actions/runs/<id>``); any other shape is a loud error."""
    payload = _read_json(path)
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: expected a JSON object, got {type(payload).__name__}")
    return payload


def load_payload(path: Path, key: str) -> tuple[dict[str, object], list[object]]:
    """A GitHub list response and its ``key`` array; any other shape is a loud error."""
    payload = _read_json(path)
    items = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(payload, dict) or not isinstance(items, list):
        raise ValueError(f"{path}: expected a JSON object carrying a {key!r} list")
    return payload, items


def load_list(path: Path, key: str) -> list[object]:
    """The ``key`` array of a GitHub list response; any other shape is a loud error."""
    return load_payload(path, key)[1]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="ci-heartbeat.sh §7 queued-run classifier")
    commands = parser.add_subparsers(dest="command", required=True)
    classify_cmd = commands.add_parser("classify", help="DEEP QUEUE + zombie report over a queued-runs payload")
    classify_cmd.add_argument("queue_json", type=Path, help="body of actions/runs?status=queued")
    classify_cmd.add_argument("allowlist", type=Path, help="path to zombie-allowlist.txt")
    classify_cmd.add_argument("--now-epoch", type=int, default=None, help="tests pin this")
    classify_cmd.add_argument("--backoff-dir", type=Path)
    classify_cmd.add_argument("--repo", default="")
    capacity_cmd = commands.add_parser("capacity", help="pool capacity over a runners payload")
    capacity_cmd.add_argument("runners_json", type=Path, help="body of actions/runners")
    run_cmd = commands.add_parser("run-capacity", help="could EVERY queued job of one run start now?")
    run_cmd.add_argument("runners_json", type=Path, help="body of actions/runners")
    run_cmd.add_argument("jobs_json", type=Path, help="body of actions/runs/<id>/jobs")
    run_cmd.add_argument("--run-json", type=Path, required=True, help="body of actions/runs/<id>, read fresh")
    run_cmd.add_argument("--run-id", type=int, required=True, help="the run id the reap list named")
    run_cmd.add_argument("--snapshot-attempt", required=True, help="the run_attempt the queue snapshot aged")
    run_cmd.add_argument("--now-epoch", type=int, default=None, help="tests pin this")
    return parser


def _now_epoch(args: argparse.Namespace) -> int:
    pinned: int | None = args.now_epoch
    return int(dt.datetime.now(dt.UTC).timestamp()) if pinned is None else pinned


def _run_capacity_command(args: argparse.Namespace) -> list[str]:
    runners = load_list(args.runners_json, "runners")
    payload, jobs = load_payload(args.jobs_json, "jobs")
    run = load_object(args.run_json)
    blocker = attempt_identity_blocker(args.run_id, args.snapshot_attempt, run, jobs, now_epoch=_now_epoch(args))
    if blocker is not None:
        return [INCOMPATIBLE, blocker]
    return list(run_capacity(jobs, runners, total_count=payload.get("total_count")))


def _run(args: argparse.Namespace) -> list[str]:
    if args.command == "capacity":
        return list(pool_capacity(load_list(args.runners_json, "runners")))
    if args.command == "run-capacity":
        return _run_capacity_command(args)
    if args.command == "classify":
        runs = load_list(args.queue_json, "workflow_runs")
        zombies, deep, undated = classify(runs, allowed=read_allowlist(args.allowlist), now_epoch=_now_epoch(args))
        messages: list[str] = []
        if args.backoff_dir is not None:
            if not args.repo:
                raise ValueError("--repo is required with --backoff-dir")
            zombies, messages = filter_zombies(zombies, args.backoff_dir, args.repo, _now_epoch(args))
        return report(zombies, deep, undated) + messages
    raise ValueError(f"unknown subcommand {args.command!r}")


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    try:
        lines = _run(args)
    except (OSError, ValueError) as exc:
        print(f"ci_heartbeat_queue_zombies {args.command}: {exc}", file=sys.stderr)
        return EXIT_UNREADABLE
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
