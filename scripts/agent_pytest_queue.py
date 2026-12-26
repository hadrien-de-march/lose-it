#!/usr/bin/env python3
"""The FIFO wait for a reservation slot of ``gated-pytest.sh --remote`` (``agent_pytest_slots``).

qtp-reference-2026-12/b8b, part 1: waiters take slots in the order they joined. The waiters of one machine come here
one at a time (``agent_pytest_line``, n9). A waiter joins a queue ref
``refs/tags/agent-pytest-queue/<created>-g<turn>-<request>`` (``created`` is its owner object's GitHub timestamp, so
every host orders by the same clock; ``turn`` orders the requests of one second, see ``join_queue``) and, on each
pass:

1. lists the slot and queue refs in ONE ``git/matching-refs`` read (``agent_pytest_slots.LISTING``);
2. counts the live waiters ahead of it: a queue ref older than the dispatch cutoff plus the skew is STALE (its
   waiter stopped waiting at that cutoff, or died) and is ignored and deleted;
3. collects the slots free now (unlisted, or occupied by a holder whose release is proven: a stale reservation);
4. creates a slot only when no live waiter is ahead of it, or waits (``pause``).

It waits until its slot deadline or its owner's dispatch cutoff, whichever is first; each command of a pass is
capped by the time left (``until_deadline``), and the refusal names who holds the slots. It leaves the queue on every
exit path. A request whose own entry could not be deleted keeps its slot until that entry is gone (``give_back``,
``occupant``): a leftover entry belongs to a request holding a slot, and waiters skip it (DatasightCatalog#448).
Guard tests: tests/test_agent_pytest_slots.py
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from agent_pytest_github import CommandFailed, RemoteRefusal, checked_read, say
from agent_pytest_slots import (
    DISPATCH_CUTOFF_SECONDS,
    LISTING,
    RESERVATION_PREFIX,
    SKEW_SECONDS,
    SLOT_REF_PREFIX,
    Lane,
    NoSlotInTime,
    Owner,
    Reservation,
    confirm_claim,
    read_owner,
    release,
    release_proof,
    try_create,
)

QUEUE_REF_PREFIX = "refs/tags/agent-pytest-queue/"
#: PROVENANCE (reference consumer's SLOT_POLL_SECONDS, measured 2026-11-26): a freed slot is noticed within 60 s.
SLOT_POLL_SECONDS = 60
#: The pause while more slots are free than waiters stand ahead: the first claims one, the next follows.
SPARE_POLL_SECONDS = 5
#: A queue entry older than this is stale: its waiter stops waiting at its dispatch cutoff.
QUEUE_STALE_SECONDS = DISPATCH_CUTOFF_SECONDS + SKEW_SECONDS


def listed_refs(lane: Lane) -> frozenset[str]:
    """Every slot and queue ref on GitHub now; raises when the answer cannot be read, so an unreadable listing never
    reads as free slots."""
    what = f"listing the agent-pytest reservations ({LISTING}) in {lane.repo}"
    out = checked_read(lane.run, ["gh", "api", f"repos/{lane.repo}/{LISTING}"], lane.root, what)
    try:
        answer = json.loads(out)
        if not isinstance(answer, list):
            raise TypeError(f"a {type(answer).__name__}, not a list of refs")
        refs = frozenset(str(item["ref"]) for item in answer)
    except (ValueError, KeyError, TypeError) as exc:
        raise RemoteRefusal(f"{what}: unreadable answer ({exc}): {out.strip()[:300]}; not dispatched") from exc
    stray = sorted(ref for ref in refs if not ref.startswith(RESERVATION_PREFIX))
    if stray:
        raise RemoteRefusal(f"{what}: the listing names refs outside {RESERVATION_PREFIX}: {stray[:3]}")
    return refs


def queue_ref(owner: Owner, turn: int = 0) -> str:
    """The entry's name; every waiter, on any checkout, orders the queue by these raw names. A checkout older than
    hstack#6891 writes ``<seconds>-<request>`` with a hexadecimal request id: ``g`` sorts after all of those, so an
    older checkout's entry already listed stays ahead of a request that joins later in its second."""
    return f"{QUEUE_REF_PREFIX}{int(owner.created):010d}-g{turn:04d}-{owner.request_id}"


def queue_turn(ref: str) -> int:
    """The turn a queue ref's name carries; 0 for a name without one (a checkout older than hstack#6891)."""
    parts = ref.removeprefix(QUEUE_REF_PREFIX).split("-")
    turn = parts[1].removeprefix("g") if len(parts) == 3 else ""
    return int(turn) if turn.isdigit() else 0


def join_queue(lane: Lane, owner: Owner, scan: Lane | None = None,
               remaining: Callable[[], float] = lambda: 1.0) -> str:
    """Create this request's queue entry and return its ref. GitHub stamps whole seconds, so the entry's turn is one
    past the last entry listed for its second: a request that starts joining after another one joined is behind it
    (hstack#6891). Two joins that overlap may share a turn; neither asked first, and the request id orders them the
    same way for every waiter. ``scan`` is the deadline-capped lane of the listing; the create keeps ``lane``'s own
    timeout, like a slot's, and never starts once ``remaining`` (seconds to the slot deadline) is spent."""
    second = f"{QUEUE_REF_PREFIX}{int(owner.created):010d}-"
    turns = [queue_turn(ref) for ref in listed_refs(scan or lane) if ref.startswith(second)]
    mine = queue_ref(owner, max(turns, default=-1) + 1)
    if remaining() <= 0:
        raise NoSlotInTime(f"the slot deadline passed before the queue entry {mine} was created in {lane.repo}; "
                           "not dispatched")
    if not try_create(lane, mine, owner.oid):
        raise RemoteRefusal(f"the queue entry {mine} already exists; not dispatched")
    return mine


def queue_created(ref: str) -> float | None:
    """The creation time a queue ref's name carries, None when the name is not ``<seconds>-...``."""
    stamp, _, request = ref.removeprefix(QUEUE_REF_PREFIX).partition("-")
    return float(stamp) if stamp.isdigit() and request else None


def drop_ref(lane: Lane, ref: str, own: bool = False) -> bool:
    """Delete a queue ref (this waiter's, or a stale one): True once it is gone; a failure is said and returns
    False. A timeout on the waiter's OWN entry (``own``) raises: ``await_slot`` keeps an acquired reservation
    anyway."""
    argv = ["gh", "api", "--method", "DELETE", f"repos/{lane.repo}/git/{ref}"]
    try:
        proc = lane.run(argv, lane.root)
    except subprocess.TimeoutExpired as exc:
        if own:
            raise RemoteRefusal(f"deleting the queue entry {ref} in {lane.repo} timed out after "
                                f"{exc.timeout} s") from exc
        say(f"WARNING: deleting the queue entry {ref} timed out ({exc}); it is still listed")
        return False
    except OSError as exc:
        say(f"WARNING: could not delete the queue entry {ref} ({exc}); it is still listed")
        return False
    gone = "Reference does not exist" in proc.stderr + proc.stdout or "HTTP 404" in proc.stderr + proc.stdout
    if proc.returncode != 0 and not gone:
        say(f"WARNING: deleting the queue entry {ref} exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout).strip()[-300:]}; it is still listed")
        return False
    return True


def queue_request(ref: str) -> str:
    """The request id a queue ref's name ends with (``<seconds>-g<turn>-<request>``)."""
    return ref.removeprefix(QUEUE_REF_PREFIX).rpartition("-")[2]


def leftover_of(owner: Owner, listed: set[str]) -> str | None:
    """The queue entry ``owner``'s request left among the ``listed`` refs, whatever its turn."""
    return next((ref for ref in sorted(listed)
                 if ref.startswith(QUEUE_REF_PREFIX) and queue_request(ref) == owner.request_id), None)


def waiters_ahead(lane: Lane, refs: frozenset[str], mine: str, holding: frozenset[str] = frozenset(),
                  remaining: Callable[[], float] = lambda: 1.0) -> int:
    """How many live waiters joined before ``mine`` or this machine's first entry: at its turn a request stands for its
    line (``Lane.machine``). Stale and ended entries are never counted, and each is deleted only while ``remaining``
    (seconds to the slot deadline) is left: a waiter past its deadline sends no DELETE. An entry whose request held a
    slot in this pass's listing (``holding``: its request ids) is a leftover of a failed own-entry delete, not a waiter:
    it is skipped, and reaped like any other entry once stale."""
    live, (ours, ended) = list[str](), lane.machine()
    for ref in sorted(ref for ref in refs if ref.startswith(QUEUE_REF_PREFIX)):
        created = queue_created(ref)
        gone = queue_request(ref) in ended or created is None or lane.wall() - created >= QUEUE_STALE_SECONDS
        if ref != mine and gone:
            if remaining() > 0:
                say(f"the queue entry {ref} is stale (over {QUEUE_STALE_SECONDS} s old, unnamed or ended): deleting it")
                drop_ref(lane, ref)
            continue
        if ref != mine and queue_request(ref) in holding:
            continue
        live.append(ref)
    return next((n for n, ref in enumerate(live) if ref == mine or queue_request(ref) in ours), len(live))


def occupant(lane: Lane, ref: str, holding: set[str] | None = None, listed: set[str] | None = None,
             remaining: Callable[[], float] = lambda: 1.0) -> str | None:
    """Who keeps the occupied slot ``ref``, or None when the slot is free now (its stale reservation was released
    on proof). A slot whose state cannot be proven stays occupied, and the cause is said. ``holding`` collects the
    request ids that held a slot in this pass, released ones included: a finished request is no waiter. The
    holder's leftover queue entry (in ``listed``) is deleted BEFORE its slot is released, and the slot is kept
    while that delete fails or the slot deadline (``remaining``) has passed, so a leftover never outlives its slot
    (DatasightCatalog#448). That entry leaves ``listed`` either way: the slot it rides on is held or reclaimed
    here, so the pass never counts it nor deletes it twice."""
    owner: Owner | None = None
    try:
        owner = read_owner(lane, ref)
        if owner is None:
            return None
        if holding is not None:
            holding.add(owner.request_id)
        proof = release_proof(lane, owner)
        if proof is None:
            return owner.describe()
        entry = leftover_of(owner, listed) if listed is not None else None
        if listed is not None and entry is not None:
            listed.discard(entry)  # handled here: the pass neither counts it nor sends it a second DELETE
            if remaining() <= 0 or not drop_ref(lane, entry):
                return f"{owner.describe()}, kept until its leftover queue entry {entry} is deleted"
        freed = release(lane, ref, owner)
    except (RemoteRefusal, ValueError, KeyError, TypeError) as exc:
        say(f"{ref} stays reserved: its release could not be proven ({exc})")
        return f"{owner.describe() if owner else 'a holder'} whose release could not be proven ({exc})"
    say(f"{ref} released for request {owner.request_id}: {proof}" if freed else
        f"{ref} was re-created or deleted by another request meanwhile; no create this pass")
    return None if freed else "another request (it changed during this pass)"


def still_ahead(lane: Lane, queue: frozenset[str], mine: str, holding: frozenset[str]) -> int:
    """The waiters ahead among the entries of ``queue`` still listed now. A holder's ``give_back`` may delete its
    entry and its slot between this pass's listing and its slot read: the slot then reads free while the deleted entry
    still counts, and the waiter would sleep a whole poll behind it (hstack#5796, #6338). The re-count sends no
    DELETE: the stale entries were already handled by the first count."""
    return waiters_ahead(lane, queue & listed_refs(lane), mine, holding, lambda: 0.0)


def recount(lane: Lane, queue: frozenset[str], mine: str, holding: frozenset[str], first: int,
            remaining: Callable[[], float]) -> tuple[int, str]:
    """``still_ahead`` and an empty note; when the deadline cut that listing, the pass's ``first`` count and a note
    saying so, so the holders and waiters this pass did read are still reported (#7062). A listing that fails with
    time left refuses."""
    try:
        return still_ahead(lane, queue, mine, holding), ""
    except CommandFailed as exc:
        if remaining() > 0:
            raise
        say(f"the slot deadline passed during the second count of the waiters ({exc})")
        return first, "the waiters are this pass's first count: the deadline cut the second one"


@dataclass
class Pass:
    """One look at the slots: the reservation taken, or the holders of the slots and the waiters ahead. ``note`` says
    which part of it this look did not read itself; ``slots_read`` that every slot was, so no holder means none held."""

    held: Reservation | None
    holders: list[str]
    ahead: int
    note: str = ""
    slots_read: bool = False


def claim_one(lane: Lane, owner: Owner, free: list[str], remaining: Callable[[], float]) -> Reservation | None:
    """The first of the ``free`` slots this request creates and proves its own; None once the deadline passed or
    every one was taken meanwhile."""
    for ref in free:
        if remaining() <= 0:
            return None
        if try_create(lane, ref, owner.oid):
            confirm_claim(lane, ref, owner)  # keyed on (request id, head SHA): never another request's slot
            say(f"reserved {ref} for request {owner.request_id} (commit {owner.sha[:12]})")
            return Reservation(ref, owner)
    return None


def acquire(lane: Lane, owner: Owner, mine: str, remaining: Callable[[], float] = lambda: 1.0,
            scan: Lane | None = None) -> Pass:
    """One pass: only the head of the queue creates a slot (strict FIFO), reclaiming stale slots on the way. The
    pass stops reading slots once ``remaining`` (seconds to the deadline) is spent. ``scan`` is the lane it reads and
    reclaims with (``until_deadline``); the claim itself keeps ``lane``'s own timeouts, because a create cut short may
    still have landed on GitHub and would leave a slot nobody knows it holds."""
    scan = scan or lane
    refs = listed_refs(scan)
    queue = set(refs)  # the listing, less the leftover entries ``occupant`` deletes during this pass
    free: list[str] = []
    holders: list[str] = []
    holding: set[str] = set()
    for n in range(1, lane.slots + 1):
        if remaining() <= 0:
            say(f"the slot deadline passed during the pass: slots {n}..{lane.slots} not read")
            return Pass(None, holders, waiters_ahead(scan, frozenset(queue), mine, frozenset(holding), remaining))
        ref = f"{SLOT_REF_PREFIX}{n}"
        holder = occupant(scan, ref, holding, queue, remaining) if ref in refs else None
        if holder is None:
            free.append(ref)
        else:
            holders.append(f"slot {n}: {holder}")
    ahead, note = waiters_ahead(scan, frozenset(queue), mine, frozenset(holding), remaining), ""
    if ahead and free and remaining() > 0:
        ahead, note = recount(scan, frozenset(queue), mine, frozenset(holding), ahead, remaining)
    if ahead:
        return Pass(None, holders, ahead, note, slots_read=True)
    return Pass(claim_one(lane, owner, free, remaining), holders, ahead, slots_read=True)


@dataclass(frozen=True)
class Wait:
    """``left`` gives the seconds of slot deadline left, ``sleep`` pauses, ``seen`` is given each pass."""

    left: Callable[[], float]
    sleep: Callable[[float], None]
    deadline: float
    seen: Callable[[Pass], None] = field(default=lambda _look: None)


def until_deadline(lane: Lane, remaining: Callable[[], float]) -> Lane:
    """``lane`` with every command capped by ``remaining``: a pass makes several calls per slot, each with its own
    timeout, so unbounded ones could hold the caller minutes past its deadline (hstack#6891). With no time left the
    command is not started and reads as timed out."""
    def run(argv: list[str], cwd: Path, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        left = remaining()
        if left <= 0:
            raise subprocess.TimeoutExpired(argv, 0)
        return lane.run(argv, cwd, left if timeout is None else min(left, timeout))

    return replace(lane, run=run)


def _pass_or_last(lane: Lane, owner: Owner, mine: str, remaining: Callable[[], float], last: Pass) -> Pass:
    """One deadline-bounded pass. One that the deadline cut short saw only some of the holders: it keeps those, and
    its note adds what ``last``, the pass before it, saw, never as current. A listing the deadline cut leaves
    ``last``, noted as such; one that failed with time left refuses."""
    try:
        look = acquire(lane, owner, mine, remaining, until_deadline(lane, remaining))
    except CommandFailed as exc:
        if remaining() > 0:
            raise
        say(f"the slot deadline passed during the pass ({exc})")
        return replace(last, note=last.note or "holders and waiters as the previous pass saw them, possibly stale: "
                                               "the deadline cut the last listing")
    if look.held is None and remaining() <= 0 and last.holders and look.holders != last.holders:
        previous = "the deadline passed during this pass; the previous pass saw, possibly stale: "
        return replace(look, note="; ".join(filter(None, (look.note, previous + "; ".join(last.holders)))))
    return look


def pause(lane: Lane, look: Pass, quick: dict[int, int], left: float) -> float:
    """Seconds to sleep after ``look``: short when every slot was read and more are free than waiters stand ahead.
    ``quick`` counts the short ones per number of waiters ahead (updated here): past a full poll's worth, the one
    ahead is taken for dead (its entry stays until stale) and only the last minute before the deadline is short: a
    full poll beside a spare slot ends where that minute starts."""
    spare = look.slots_read and 0 < look.ahead < lane.slots - len(look.holders)
    short = spare and (quick.get(look.ahead, 0) * SPARE_POLL_SECONDS <= SLOT_POLL_SECONDS or left <= SLOT_POLL_SECONDS)
    quick[look.ahead] = quick.get(look.ahead, 0) + short
    until = left - SLOT_POLL_SECONDS if spare and not short else left
    return max(0.0, min(SPARE_POLL_SECONDS if short else SLOT_POLL_SECONDS, until))


def await_slot(lane: Lane, owner: Owner, wait: Wait) -> Reservation:
    """Hold the request until it holds a slot, in FIFO order; RemoteRefusal naming the holders at the deadline."""
    last, quick = Pass(None, [], 0, "no pass read the slots before the deadline"), dict[int, int]()

    def remaining() -> float:
        return min(wait.left(), owner.dispatch_cutoff() - lane.wall())

    mine = join_queue(lane, owner, until_deadline(lane, remaining), remaining)
    try:
        while remaining() > 0:
            wait.seen(last := _pass_or_last(lane, owner, mine, remaining, last))
            if last.held is not None:
                return last.held
            if remaining() <= 0:
                break
            nap = pause(lane, last, quick, remaining())
            say(f"no turn yet for one of the {lane.slots} agent-pytest slots: {last.ahead} waiter(s) ahead "
                f"({'; '.join(last.holders) or 'none held'}); waiting up to {nap:.0f} s")
            wait.sleep(nap)
        holders = "; ".join(last.holders) or ("none held" if last.slots_read else "unread")
        seen = "; ".join(filter(None, (holders, f"{last.ahead} waiter(s) ahead", last.note)))
        raise NoSlotInTime(f"no agent-pytest slot of {lane.slots} came free within the {wait.deadline:.0f} s slot wait "
                           f"(holders: {seen}); not dispatched")
    finally:
        leave_queue(lane, mine, last.held, sys.exception())


def leave_queue(lane: Lane, mine: str, held: Reservation | None, pending: BaseException | None) -> None:
    """Delete this waiter's own entry. A timeout without a slot refuses, naming the acquisition's own failure
    (``pending``) beside it; with a slot, the reservation is kept and records the leftover for ``give_back``."""
    try:
        gone = drop_ref(lane, mine, own=True)
    except RemoteRefusal as exc:
        if held is None:
            cause = str(pending or "").removesuffix("; not dispatched")
            kind = NoSlotInTime if isinstance(pending, NoSlotInTime) else RemoteRefusal
            raise kind(f"{cause}; {exc}; not dispatched" if cause else f"{exc}; not dispatched") from exc
        say(f"WARNING: {exc}; keeping {held.ref} for request {held.owner.request_id} and dispatching: waiters skip "
            "the leftover entry while the request holds the slot, and the slot is kept until the entry is deleted")
        gone = False
    if held is not None and not gone:
        held.queued = mine


def give_back(lane: Lane, held: Reservation) -> str | None:
    """The holder's own release: only when its dispatch was never sent or its run read ``completed``, and only once
    its leftover queue entry (``queued``) is gone. Returns the release's failure; a slot left held is freed by the
    next acquirer's proven reclaim."""
    if held.sent and not held.terminal:
        say(f"{held.ref} stays reserved for request {held.owner.request_id}: its run is not proven terminal; "
            "the next acquirer frees it once the run listing shows it completed")
        return None
    if held.queued is not None and not drop_ref(lane, held.queued):
        failure = (f"{held.ref} stays reserved for request {held.owner.request_id}: its leftover queue entry "
                   f"{held.queued} could not be deleted, and waiters skip it only while the request holds a slot; "
                   "the next acquirer deletes it and frees the slot")
        say(f"ERROR: {failure}")
        return failure
    try:
        freed = release(lane, held.ref, held.owner)
    except RemoteRefusal as exc:
        say(f"ERROR: {exc}; the next acquirer frees it once its release is proven")
        return str(exc)
    say(f"released {held.ref}" if freed else f"{held.ref} was no longer request {held.owner.request_id}'s")
    return None
