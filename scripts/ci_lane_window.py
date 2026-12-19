#!/usr/bin/env python3
"""Decide whether the shared compute pool can admit one CI lane RIGHT NOW.

A quality lane acquires its pool slot INSIDE the job, so a lane dispatched
while the pool is full spends its own ``timeout-minutes`` queueing and then
dies at the admission deadline. Dispatching into a full pool is therefore not
merely slow, it is a wasted runner and a red row on the head. This answers the
one question a dispatcher needs first: is there room for my lane at this
instant?

The pool payload arrives on STDIN -- the JSON that ``host-compute status
--json`` prints -- so nothing passes through argv, the caller reuses a payload
it usually already has, and the predicate is testable without a live pool.

``probe --need-cpu <n> [--own-id <job-id>]``
    Exit 0 and print ``WINDOW`` when a lane needing ``<n>`` CPU can be
    admitted; exit 1 and print ``BUSY`` with the reason when it cannot; exit 2
    naming the defect when the payload cannot be read. A payload this cannot
    parse is never reported as a window: an unreadable pool is indistinguishable
    from a full one, and only one of those two mistakes costs a runner.

Three arithmetic rules here were each measured against a lane that died for
want of them, and together they are the reason this is a script rather than an
inline jq:

* Every non-QUEUED entry holds its slot and counts as USED, whatever its label:
  ``starting`` is the post-admission hot path and ``orphaned`` is a job whose
  supervisor died while its process group did not, so the pool still reserves
  its resources (``hstack.compute_pool.state`` keeps such a row and only drops
  a job once nothing of it is live). Only a QUEUED entry is excluded, being a
  request that holds nothing yet. Excluding a running own-label entry reported
  11 free CPU on a host where a lane held 8, and the dispatch that followed
  expired at the deadline.
* Self-identity is the pool job ``id``, never the label. Labels are shared by
  construction -- every lane dispatched through the canonical semaphore carries
  the SAME one -- so "skip queued entries whose label is mine" hid a peer lane
  already queued at 8 CPU and printed WINDOW for a second one. With ``--own-id``
  omitted (the before-dispatch case, where the caller has no entry yet) every
  queued job is foreign.
* A queued FOREIGN job blocks the window only when it would itself consume the
  headroom (``cpu >= need``). A peer repo's steady trickle of 1-CPU jobs never
  drains, so "wait for an empty queue" is a predicate that may never fire,
  while "wait for room" fires as soon as room exists.

Capacity, reserve and every occupancy fact come from the payload, and the only
caller-supplied name is an opaque job id, so no host size, runner label, repo
or account is baked into this canonical asset.

Guard test: tests/test_ci_lane_window.py
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass

QUEUED = "queued"
STARTING = "starting"
RUNNING = "running"
ORPHANED = "orphaned"
# The statuses that hold pool resources. Mirrors the non-queued rows that
# ``hstack.compute_pool.state`` keeps against capacity; a queued row is a
# request, not an occupant.
OCCUPYING_STATUSES = (STARTING, RUNNING, ORPHANED)
KNOWN_STATUSES = (QUEUED, *OCCUPYING_STATUSES)


class PoolPayloadError(Exception):
    """The pool payload cannot be read, so no admission claim may be made."""


@dataclass(frozen=True)
class Pool:
    """The three payload facts an admission decision needs."""

    capacity_cpu: int
    reserve_cpu: int
    entries: tuple[dict[str, object], ...]


@dataclass(frozen=True)
class Verdict:
    """Whether a lane fits, and the arithmetic that decided it."""

    window: bool
    free_cpu: int
    running: tuple[str, ...]
    blocking: tuple[str, ...]


def _int_at(block: object, key: str, where: str) -> int:
    """Return ``block[key]`` as a non-negative int, or raise naming what was wrong.

    Negative is refused here rather than tolerated downstream: a CPU count
    below zero is not a quantity the arithmetic can mean anything by, and
    ``capacity - reserve - used`` would silently turn it into free room.
    """

    if not isinstance(block, dict):
        raise PoolPayloadError(f"{where}: expected a JSON object, got {type(block).__name__}")
    if key not in block:
        raise PoolPayloadError(f"{where}: missing required key '{key}'")
    value = block[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise PoolPayloadError(f"{where}.{key}: expected an integer, got {value!r}")
    if value < 0:
        raise PoolPayloadError(f"{where}.{key}: expected a non-negative integer, got {value}")
    return value


def _entry_at(entry: object, index: int) -> dict[str, object]:
    """Validate one queue entry COMPLETELY, or raise naming the entry.

    Everything ``decide`` will later read is checked here, so by the time a
    :class:`Pool` exists no field of it can still be malformed: the status must
    be one the pool itself can emit, and the CPU must be a non-negative
    integer. An entry with an unknown status is refused rather than skipped,
    because a skipped entry is one the arithmetic silently did not count --
    and refusing a status the pool DOES emit (``starting``, ``orphaned``) is
    the same mistake wearing a fail-closed costume: it turns a readable payload
    into exit 2 on the pool's own hot path.
    """

    where = f"pool payload.queue[{index}]"
    if not isinstance(entry, dict):
        raise PoolPayloadError(f"{where}: expected a JSON object, got {type(entry).__name__}")
    status = entry.get("status")
    if status not in KNOWN_STATUSES:
        raise PoolPayloadError(f"{where}.status: expected one of {list(KNOWN_STATUSES)}, got {status!r}")
    _int_at(entry.get("resources"), "cpu", f"{where}.resources")
    return entry


def parse_pool(payload: str) -> Pool:
    """Parse a ``host-compute status --json`` payload into a :class:`Pool`."""

    try:
        raw = json.loads(payload)
    except json.JSONDecodeError as exc:
        raise PoolPayloadError(f"pool payload is not JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise PoolPayloadError(f"pool payload: expected a JSON object, got {type(raw).__name__}")
    capacity_cpu = _int_at(raw.get("capacity"), "cpu", "pool payload.capacity")
    reserve_cpu = _int_at(raw.get("reserve"), "cpu", "pool payload.reserve")
    # ``queue`` is REQUIRED, not defaulted: a payload without it is not an
    # empty pool, it is a pool whose occupancy this script was not told, and
    # reading that as "nothing running" is the one mistake that grants a
    # window into a full host.
    if "queue" not in raw:
        raise PoolPayloadError("pool payload: missing required key 'queue'")
    queue = raw["queue"]
    if not isinstance(queue, list):
        raise PoolPayloadError(f"pool payload.queue: expected a list, got {type(queue).__name__}")
    entries = [_entry_at(entry, index) for index, entry in enumerate(queue)]
    return Pool(capacity_cpu=capacity_cpu, reserve_cpu=reserve_cpu, entries=tuple(entries))


def _entry_cpu(entry: dict[str, object], index: int) -> int:
    """Return the CPU an entry holds or wants, naming the entry when absent."""

    return _int_at(entry.get("resources"), "cpu", f"pool payload.queue[{index}].resources")


def _label(entry: dict[str, object]) -> str:
    """Return an entry's label, or a placeholder that cannot match a real one."""

    label = entry.get("label")
    return label if isinstance(label, str) else "<unlabelled>"


def _is_own(entry: dict[str, object], own_id: str | None) -> bool:
    """Return whether ``entry`` is the caller's OWN pool job.

    Only an explicit ``--own-id`` matching the entry's pool job ``id`` counts.
    A non-string id cannot match, so an entry the payload did not identify is
    foreign -- the fail-closed reading, since mistaking a peer for self is what
    grants a window the pool cannot honour.
    """

    if own_id is None:
        return False
    return entry.get("id") == own_id


def used_cpu(pool: Pool) -> tuple[int, tuple[str, ...]]:
    """Return CPU held by every non-QUEUED entry, and their labels.

    Every occupant counts, including one carrying the caller's own label: such
    an entry is a lane that already holds the slot, which is precisely the
    thing that leaves no room. There is deliberately no label parameter here --
    the earlier version took one and excluded matching entries, which reported
    11 free CPU while a lane held 8.
    """

    total = 0
    labels: list[str] = []
    for index, entry in enumerate(pool.entries):
        if entry.get("status") not in OCCUPYING_STATUSES:
            continue
        total += _entry_cpu(entry, index)
        labels.append(_label(entry))
    return total, tuple(labels)


def blocking_queued(pool: Pool, own_id: str | None, need_cpu: int) -> tuple[str, ...]:
    """Return labels of queued foreign jobs that would consume the headroom."""

    blocking: list[str] = []
    for index, entry in enumerate(pool.entries):
        if entry.get("status") != QUEUED or _is_own(entry, own_id):
            continue
        if _entry_cpu(entry, index) >= need_cpu:
            blocking.append(_label(entry))
    return tuple(blocking)


def decide(pool: Pool, own_id: str | None, need_cpu: int) -> Verdict:
    """Return whether a lane needing ``need_cpu`` fits, with its arithmetic."""

    used, running = used_cpu(pool)
    free = pool.capacity_cpu - pool.reserve_cpu - used
    blocking = blocking_queued(pool, own_id, need_cpu)
    return Verdict(
        window=free >= need_cpu and not blocking,
        free_cpu=free,
        running=running,
        blocking=blocking,
    )


def render(verdict: Verdict, need_cpu: int) -> str:
    """Return the one-line report for ``verdict``."""

    if verdict.window:
        return f"WINDOW free_cpu={verdict.free_cpu} need={need_cpu} nothing large queued ahead"
    parts = [f"BUSY free_cpu={verdict.free_cpu} need={need_cpu}"]
    if verdict.running:
        parts.append(f"running={list(verdict.running)}")
    if verdict.blocking:
        parts.append(f"queued_ahead={list(verdict.blocking)}")
    return " ".join(parts)


def _positive(raw: str) -> int:
    """Parse a strictly positive integer for argparse, refusing anything else."""

    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value}")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Return the CLI parser."""

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    probe = sub.add_parser("probe", help="decide from a pool payload on stdin whether a lane fits now")
    probe.add_argument("--need-cpu", type=_positive, required=True, help="CPU the lane requests")
    probe.add_argument(
        "--own-id",
        default=None,
        help="pool job id of the caller's own QUEUED entry, if it already has one; omit before dispatch",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. 0 = window, 1 = no window, 2 = unreadable payload."""

    args = build_parser().parse_args(argv)
    # ``decide`` sits inside the same boundary as ``parse_pool``: it reads the
    # entries too, and a PoolPayloadError from either is the same fact -- the
    # payload could not be read -- owed the same exit 2 and the same
    # diagnostic, never a traceback and never the BUSY code.
    try:
        pool = parse_pool(sys.stdin.read())
        verdict = decide(pool, args.own_id, args.need_cpu)
    except PoolPayloadError as exc:
        print(f"ci-lane-window: REFUSING to claim a window: {exc}", file=sys.stderr)
        return 2
    print(render(verdict, args.need_cpu))
    return 0 if verdict.window else 1


if __name__ == "__main__":
    raise SystemExit(main())
