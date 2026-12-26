#!/usr/bin/env python3
"""Refresh the branch tip's shard proofs BEFORE a deploy needs them.

A deploy must never be the first thing to notice a missing or expiring proof:
the evidence gate (``deploy_evidence_gate.py``) never waits on shards, so a tip
whose proofs lapsed is refused until a producer run lands. The reference
consumer measured exactly that (2026-10-07: a deploy waited ~1 h on one shard
that had never run green), and ported its hourly refresher; this is that idea
for the group's per-shard rule (``deploy_evidence_shards``), reusing the gate's
OWN reader and rule so the two can never disagree.

Each tick (``.github/workflows`` schedule) reads the tip of ``branch`` and asks
the rule a FORWARD question: would every shard still be proven
``--refresh-before-hours`` from now? The answer decides:

* yes -> nothing to do (exit 0);
* a shard whose NEWEST run on the tip or an ancestor is RED -> exit 1 naming
  it: a red is a defect to fix, never re-dispatched to launder a green. When
  every red is proven on the tip's OWN head and other shards are owed, only the
  red ones are skipped: the producer is dispatched for the others alone
  (``shards=<numbers>``, read from this checkout's matrix, so a checkout that is
  not the tip, or has tracked changes, is exit 3, and so is a branch that moved
  since the proofs were read) and the red stays named in the output;
* otherwise (a shard owed, or the newest complete run ages out within the
  margin) -> dispatch ``producer_workflow`` on ``branch`` WITHOUT waiting,
  unless a producer run is already live, in any status before ``completed`` (exit 0);
* GitHub unreadable -> exit 3, UNKNOWN and never red: its line starts ``UNREADABLE:`` and says what WAS read; the
  dispatch itself refused -> exit 4.

While a deploy's check walks the same evidence on this machine, the reads pause, for a bounded part of their budget
(``deploy_evidence_turn``).

``--dry-run`` decides and prints, dispatching nothing.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import deploy_evidence_shards as shards  # noqa: E402
from deploy_candidate_still_red import require_checkout_at, shard_numbers  # noqa: E402
from deploy_evidence_api import (  # noqa: E402
    EvidenceUnavailableError,
    configure_reads_from,
)
from deploy_evidence_config import CONFIG_PATH, EvidenceConfig, load  # noqa: E402
from deploy_evidence_deadline import DeadlineExpired, budget  # noqa: E402
from deploy_evidence_gate import bank_owed, branch_tip  # noqa: E402
from deploy_evidence_turn import background_turn  # noqa: E402
from deploy_evidence_walk import tracking  # noqa: E402

RED = frozenset({"failure", "timed_out"})
DEFAULT_REFRESH_BEFORE_HOURS = 24
#: Seconds the READ phases may take: below the workflow's 10-minute job timeout, so a slow GitHub ends as exit 3
#: naming the phase instead of a silent cancel (hstack#6556).
DEFAULT_READ_BUDGET_SECONDS = 480


@dataclass(frozen=True)
class Plan:
    """What this tick does: ``action`` is ``ok``, ``red`` or ``dispatch``."""

    action: str
    message: str
    proof: shards.ShardProof | None = None
    #: Shards proven red on the tip's own head that this dispatch leaves out.
    skip: tuple[str, ...] = ()


def red_shards(jobs: tuple[shards.ShardJob, ...]) -> tuple[str, ...]:
    """Shards whose NEWEST job (highest run id) on the tip or an ancestor concluded red.

    Fed :func:`deploy_evidence_shards.read_newest_per_shard` (ANY age), never the
    TTL-filtered history: an unresolved red must not age out into a re-dispatch.
    """

    newest: dict[str, shards.ShardJob] = {}
    for job in jobs:
        if job.name not in newest or job.run_id > newest[job.name].run_id:
            newest[job.name] = job
    return tuple(sorted(name for name, job in newest.items() if job.conclusion in RED))


def same_head_reds(newest: tuple[shards.ShardJob, ...], tip: str) -> tuple[str, ...]:
    """The red shards when EVERY one's newest job ran on ``tip`` itself (proven red on this very head), else ()."""

    red = red_shards(newest)
    on_tip = {job.name for job in newest if tip and job.head_sha == tip}
    return red if red and all(name in on_tip for name in red) else ()


def plan(jobs: tuple[shards.ShardJob, ...], newest: tuple[shards.ShardJob, ...], now: datetime, ttl_hours: int,
         margin_hours: int, tip: str = "") -> Plan:
    """PURE: ``jobs`` (within the TTL) are judged ``margin_hours`` AHEAD; ``newest`` (any age) guards reds."""

    red = red_shards(newest)
    ahead = shards.judge(jobs, now + timedelta(hours=margin_hours), ttl_hours)
    if red:
        live = tuple(name for name in ahead.owed if name not in red)
        if not (live and same_head_reds(newest, tip)):
            return Plan("red", f"RED on the tip or its newest ancestor run: {', '.join(red)}; fix it, it is never "
                        "re-dispatched to launder a green")
        return Plan("dispatch", f"RED on this head, skipped: {', '.join(red)}; refreshing only {', '.join(live)}",
                    replace(ahead, owed=live), skip=red)
    if ahead.verdict is shards.Verdict.SATISFIED:
        return Plan("ok", f"every shard stays proven for at least {margin_hours} h more: {ahead.message}")
    return Plan("dispatch", f"in {margin_hours} h the proof would be MISSING ({ahead.message}); refreshing now",
                ahead)


def _say(text: str) -> None:
    print(f"deploy-proof-refresher: {text}", flush=True)


def _read(config: EvidenceConfig, margin_hours: int, now: datetime, read_budget_seconds: float) -> tuple[str, Plan]:
    """The tip and this tick's plan, every read bounded; a phase line precedes each so a kill names where it stopped."""
    phase = "reading the branch tip"
    try:
        with tracking() as log, budget(read_budget_seconds), background_turn(config, read_budget_seconds):
            _say(f"phase 1/3: {phase}")
            tip = branch_tip(config)
            phase = f"reading the {config.branch} producer jobs within the TTL"
            _say(f"phase 2/3: {phase} (tip {tip})")
            # plan() judges these jobs margin_hours AHEAD: the read may stop once they satisfy the rule there.
            jobs = shards.read_producer_jobs(config, tip, now, satisfied_at=now + timedelta(hours=margin_hours))
            phase = f"reading each shard's newest {config.branch} job (red guard)"
            _say(f"phase 3/3: {phase}")
            newest = shards.read_newest_per_shard(config, tip, now)
    except DeadlineExpired as exc:
        raise EvidenceUnavailableError(
            f"the {read_budget_seconds:g} s read budget ran out while {phase}: {exc}; {log.summary()}") from exc
    except EvidenceUnavailableError as exc:  # one read that failed, or gave no answer twice: the same context
        raise EvidenceUnavailableError(f"while {phase}: {exc}; {log.summary()}") from exc
    return tip, plan(jobs, newest, now, config.proof_ttl_hours, margin_hours, tip)


def _bank(config: EvidenceConfig, decided: Plan, tip: str) -> str:
    """Dispatch the producer: whole, or for the owed non-red shards alone when a red is skipped (their numbers come
    from this checkout's matrix, so it must be ``tip`` itself, and ``tip`` must still be the branch's: the workflow
    runs on the branch, where a newer matrix may give the red shard's number to a shard dispatched here)."""

    assert decided.proof is not None
    if not decided.skip:
        return bank_owed(config, decided.proof, dispatch=True)
    require_checkout_at(tip)
    numbers = shard_numbers(decided.proof.owed)
    current = branch_tip(config)
    if current != tip:
        raise EvidenceUnavailableError(f"{config.branch} moved from {tip} to {current} after its proofs were read: the "
                                       "shard numbers may name other shards there; nothing dispatched")
    return bank_owed(config, decided.proof, dispatch=True, shards_input=numbers)


def run(config: EvidenceConfig, *, margin_hours: int, dry_run: bool, now: datetime,
        read_budget_seconds: float = DEFAULT_READ_BUDGET_SECONDS) -> int:
    try:
        tip, decided = _read(config, margin_hours, now, read_budget_seconds)
        print(f"deploy-proof-refresher: {config.branch} tip {tip}: {decided.message}")
        if decided.action != "dispatch":
            return 1 if decided.action == "red" else 0
        assert decided.proof is not None
        if dry_run:
            print(f"deploy-proof-refresher: dry run: would dispatch {config.producer_workflow} on {config.branch}")
            return 0
        outcome = _bank(config, decided, tip)
    except EvidenceUnavailableError as exc:
        print(f"deploy-proof-refresher: UNREADABLE: {exc}", file=sys.stderr)
        return 3
    print(f"deploy-proof-refresher: {outcome}")
    return 4 if outcome.startswith("DISPATCH FAILED") else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dispatch the producer before the tip's shard proofs lapse.")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--refresh-before-hours", type=int, default=DEFAULT_REFRESH_BEFORE_HOURS,
                        help="refresh when the proof would lapse within this many hours (default: %(default)s)")
    parser.add_argument("--read-budget-seconds", type=float, default=DEFAULT_READ_BUDGET_SECONDS,
                        help="stop reading GitHub after this long and exit 3 naming the phase (default: %(default)s)")
    parser.add_argument("--dry-run", action="store_true", help="decide and print; dispatch nothing")
    args = parser.parse_args(argv)
    config = load(args.config)
    configure_reads_from(config)
    if not config.shard_lanes:
        print("deploy-proof-refresher: no shard lane configured; nothing to refresh")
        return 0
    if not 0 <= args.refresh_before_hours < config.proof_ttl_hours:
        parser.error(f"--refresh-before-hours must be in [0, {config.proof_ttl_hours}) (proof_ttl_hours)")
    return run(config, margin_hours=args.refresh_before_hours, dry_run=args.dry_run, now=datetime.now(UTC),
               read_budget_seconds=args.read_budget_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
