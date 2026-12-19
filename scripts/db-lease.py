#!/usr/bin/env python3
"""One writer per dataset, across two hosts that are rarely both awake.

The third lease in this repo's family (``pr-writer-lease``, ``gpu-training-lease``)
and deliberately shaped like them: TTL plus heartbeat, ``flock`` for local mutual
exclusion, a token so only the holder may act, an exit code per failure class, and
``--format shell`` for callers. There are exactly two deviations, and both come
from what a DATABASE lease has to mean:

    1. **Epoch.** The other leases answer "is it held right now". This one must
       also answer "was it transferred while I was offline", because a laptop that
       wakes still believing it is primary would write into a database the peer has
       moved past. See ``db_lease_state.is_stale_primary``.

    2. **Expiry does not transfer.** Elsewhere an expired lease is free to take.
       Here it is only *takeable by force*. A TTL cannot distinguish "the peer is
       gone" from "the peer cannot reach me", and with two nodes there is no quorum
       to ask — so promotion on expiry would be exactly the automatic failover this
       design refuses. Expiry lowers the bar to a deliberate act; it does not
       remove it.

The model this implements — the five states, the handoff protocol, what forced
takeover costs — is ``docs/fleet-data-sync.md``. This is the lease and nothing
else: it starts no replication, promotes no database, and is wired into no app.

EXIT CODES
    0  success
    3  conflict: another host holds it, or the lease file is unusable
    4  no lease exists for that dataset
    5  token does not match the lease
    7  this host has no usable ``~/.hstack/host-id``
    8  this host is behind the peer's epoch — it is a replica, not a primary
    9  refused, and a forced takeover is the deliberate act that would proceed
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import NoReturn

# The sibling state module lives beside this file, and ``scripts/db-lease.py`` is a
# symlink into ``templates/scripts/`` — so resolve() first, or the import looks in
# the wrong directory. This has to run BEFORE the import below, which is why the
# E402 on it is suppressed rather than avoided.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_authz import refusal, refuse_if_diverged, require_holder  # noqa: E402
from db_lease_handoff import (  # noqa: E402
    cmd_handoff,
    cmd_release,
    cmd_revert,
)
from db_lease_lock import Lock  # noqa: E402
from db_lease_observe import cmd_observe  # noqa: E402
from db_lease_predicates import (  # noqa: E402
    displaced_chain,
    epoch_of,
    is_expired,
    known_holder,
    next_epoch,
)
from db_lease_report import cmd_list, cmd_status  # noqa: E402
from db_lease_shape import read_lease  # noqa: E402
from db_lease_state import (  # noqa: E402
    DEFAULT_TTL_SECONDS,
    EXIT_CONFLICT,
    EXIT_NEEDS_FORCE,
    Lease,
    carry_forward,
    die,
    lease_path,
    new_lease,
    read_host_id,
    write_lease,
)


def _refuse_held_by_another(
    data: Lease | None, dataset: str, holder: str, holder_epoch: int, now: float, host: str
) -> NoReturn:
    """Refuse an acquire against a holder that is not this host, with the code
    that says what the operator should do next.

    Its own function because `cmd_acquire` reached the fleet's 30-executable-line
    cap (agent-review MEDIUM on hstack#1773), and the seam is real: everything
    left in the caller decides WHETHER the dataset is free, and this only
    explains a `no`.

    EXPIRY IS A LOCAL FACT. `is_expired` reads `last_heartbeat`, which only a
    lease recorded HERE carries; an observe-only record has none and the missing
    field reads as 0, so every peer observed through `known_holder` looked
    expired the instant it was recorded and `acquire` answered EXIT_NEEDS_FORCE
    -- steering the operator at a forced takeover of a lease that may have been
    taken seconds ago (agent-review MEDIUM on hstack#1773).

    A holder this host has no heartbeat for is simply not something this host can
    time out, so it reports the conflict rather than inventing an expiry.
    Under-claiming is the safe direction: the operator who really is looking at a
    dead peer still has `force-take --i-accept-divergence`, which the message
    names.
    """
    # A HANDED-AWAY RECORD IS NOT A HEARTBEAT THIS HOST KEEPS -- the same rule
    # the paragraph above states, at the one site that still broke it. After
    # `handoff`, `holder` IS the peer, so `holder == holder` held and this read
    # as a local lease; but `cmd_handoff` stamps `last_heartbeat` ONCE, as the
    # giver, and this host never heartbeats that file again. Past the TTL the
    # frozen stamp therefore aged into "expired" and `acquire` exited 9 with
    # "expired but NOT free", advertising `force-take --i-accept-divergence`
    # against a receiver that may be writing right now -- the split-brain this
    # command exists to prevent, recommended by the command itself
    # (agent-review HIGH on hstack#1773).
    #
    # The receiver keeps its own heartbeat in its OWN store. Nothing in this
    # one speaks for it, so this host cannot time it out.
    handed_away = data is not None and data.get("handed_from") == host
    local_record = data is not None and data.get("holder") == holder and not handed_away
    code = EXIT_NEEDS_FORCE if local_record and is_expired(data, now) else EXIT_CONFLICT
    if not local_record:
        die(
            f"{dataset!r} is held by the PEER {holder!r} at epoch {holder_epoch}, "
            f"as this host last observed. Acquiring here would create a second writer. "
            f"Use `handoff` from {holder!r}, or `force-take --i-accept-divergence` if it "
            f"is genuinely gone.",
            code,
        )
    assert data is not None
    why = "expired but NOT free:" if code == EXIT_NEEDS_FORCE else "already held:"
    die(refusal(data, dataset, why), code)


def cmd_acquire(args: argparse.Namespace) -> int:
    """Take an UNHELD dataset. Never takes a held one, expired or not."""
    path = lease_path(args.dataset)
    host = read_host_id()
    with Lock(path):
        data = read_lease(path)
        now = time.time()
        refuse_if_diverged(data, args.dataset, host)
        # THE PEER COUNTS. This asked only `data.get("holder")`, which on a host
        # that has merely OBSERVED the peer is None — so after
        # `observe --peer-epoch 5 --peer-holder alpha`, acquire happily granted
        # this host epoch 1 while alpha remained primary at 5, defeating exactly
        # the cross-laptop single-writer guarantee this command exists for
        # (round 1 of hstack#1773).
        holder, holder_epoch = known_holder(data, host)
        if holder is not None and holder != host:
            _refuse_held_by_another(data, args.dataset, holder, holder_epoch, now, host)
        if holder == host and data is not None and data.get("holder") == host:
            print(f"db-lease: {args.dataset} is already held by this host at epoch {epoch_of(data)}")
            return 0
        lease = carry_forward(data, new_lease(args.dataset, host, next_epoch(data), args.ttl_seconds, now))
        write_lease(path, lease)
    print(f"db-lease: acquired {args.dataset} at epoch {lease['epoch']}")
    print(f"DB_LEASE_TOKEN={lease['token']}")
    return 0


def cmd_heartbeat(args: argparse.Namespace) -> int:
    path = lease_path(args.dataset)
    with Lock(path):
        data = require_holder(read_lease(path), args.dataset, read_host_id(), args.token)
        data["last_heartbeat"] = time.time()
        write_lease(path, data)
    return 0


def _report_force_take(dataset: str, previous: str | None, previous_epoch: int,
                       taken: Lease, took_over: bool) -> None:
    """What the operator is told after the lock is released.

    Split from ``cmd_force_take`` at the fleet's 30-executable-line cap, along
    the seam the function already had: everything above the lock does the
    taking, everything here narrates it.
    """
    # THE SENTENCE FOLLOWS THE SAME DECISION AS THE MARKER (round 53). "FROM
    # <someone>" was printed on every take, so an empty store read "from a
    # chain with no actor recorded (epoch 0 -> 1)" and a re-take of this host's
    # own lease read as a takeover from itself, while `taken_from` -- correctly
    # -- recorded nothing. Only a take that wrote the marker names a victim.
    if not took_over:
        print(f"db-lease: FORCE-TOOK {dataset} at epoch {taken['epoch']}: no other chain was "
              f"displaced, so no divergence marker was written.")
    else:
        # A displaced chain can be real and still have no actor recorded, and
        # "FORCE-TOOK ... from None" reads as a bug rather than as the fact it is.
        from_whom = previous if previous is not None else "a chain with no actor recorded"
        print(f"db-lease: FORCE-TOOK {dataset} from {from_whom} (epoch {previous_epoch} -> {taken['epoch']})")
    # The token, because the CLI contract says holder commands require it: a
    # caller that force-took could not heartbeat, release or hand off what it
    # now holds without reading the internal JSON (round 4 of hstack#1773).
    print(f"DB_LEASE_TOKEN={taken['token']}")
    if taken.get("divergence_possible"):
        print("db-lease: the previous holder may hold writes this host has never seen.")
        print("db-lease: it must export them before it rejoins. See docs/fleet-data-sync.md.")


def cmd_force_take(args: argparse.Namespace) -> int:
    """The only path that can create two primaries in history, so the loudest.

    It refuses without the acknowledgement, and it records BOTH epochs and the
    peer's last-known position BEFORE it takes anything — the divergence has to be
    discoverable from the moment it becomes possible, not from the moment somebody
    notices it.
    """

    if not args.i_accept_divergence:
        die(
            "force-take requires --i-accept-divergence. It can leave the other host "
            "holding writes this one has never seen, which only a human can reconcile. "
            "Nothing was changed.",
            EXIT_NEEDS_FORCE,
        )
    path = lease_path(args.dataset)
    host = read_host_id()
    with Lock(path):
        data = read_lease(path)
        # `(data or {}).get("holder")` ignored the peer, so force-taking from an
        # OBSERVED remote holder recorded `taken_from=None`, epoch 0 and
        # `divergence_possible=False` — erasing the one record that tells the
        # displaced host it must export before rejoining (round 1 of hstack#1773).
        previous, previous_epoch = known_holder(data, host)
        # A FORKED lease has TWO holders, and `known_holder` names only the one
        # this host's own epoch ranks highest -- itself, whenever the peer is
        # BEHIND. Force-taking then recorded no takeover at all (`previous ==
        # host`), so the marker fields below were skipped, the peer observation
        # was carried forward unexplained, and the brand-new lease was DIVERGED
        # from birth: its printed token could neither heartbeat nor release
        # (round-9 HIGH). On a fork the displaced party IS the peer, whatever
        # the epoch ordering, so it is named here.
        #
        # Recording it also ends the DIVERGED-from-birth half: `taken_from` at
        # the observed epoch is exactly the recorded transfer that explains the
        # carried observation, so the new lease reads as PRIMARY rather than
        # forked against the host it just displaced.
        displaced = displaced_chain(data, host)
        if displaced is not None:
            previous, previous_epoch = displaced
        taken = carry_forward(data, new_lease(args.dataset, host, next_epoch(data), args.ttl_seconds, time.time()))
        # Fresh marker fields ONLY when a peer is actually displaced: overwriting
        # them unconditionally let a re-take of this host's own lease erase a
        # still-unreconciled marker from an earlier take — the same erasure the
        # round-3 handoff was flagged for (round 4 of hstack#1773).
        # DISPLACEMENT, NOT A NAME, decides whether the marker is written.
        # This asked only whether `previous` was somebody else, so a displaced
        # chain with no actor recorded fell into the else-branch and stamped
        # `divergence_possible=False` -- the exact erasure the marker exists to
        # prevent, on a record the operator had just been told was DIVERGED.
        took_over = displaced is not None or previous not in (None, host)
        if took_over:
            taken["taken_from"] = previous
            taken["taken_from_epoch"] = previous_epoch
            taken["taken_from_last_heartbeat"] = (data or {}).get("last_heartbeat")
            taken["divergence_possible"] = True
        else:
            # Explicit False when nothing was displaced AND nothing was carried:
            # taking an unheld dataset has nobody to diverge from.
            taken.setdefault("divergence_possible", False)
        write_lease(path, taken)
    _report_force_take(args.dataset, previous, previous_epoch, taken, took_over)
    return 0


def _add_taking_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The two ways to START holding a dataset. Both mint a new epoch."""
    for name, fn in (("acquire", cmd_acquire), ("force-take", cmd_force_take)):
        parser = sub.add_parser(name)
        parser.add_argument("dataset")
        parser.add_argument("--ttl-seconds", type=int, default=DEFAULT_TTL_SECONDS)
        if name == "force-take":
            parser.add_argument("--i-accept-divergence", action="store_true")
        parser.set_defaults(func=fn)


def _add_holder_commands(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """The three that require ALREADY holding it, so all three take `--token`."""
    for name, fn in (("heartbeat", cmd_heartbeat), ("release", cmd_release), ("handoff", cmd_handoff)):
        parser = sub.add_parser(name)
        parser.add_argument("dataset")
        parser.add_argument("--token")
        if name == "handoff":
            parser.add_argument("--to", required=True)
        parser.set_defaults(func=fn)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="db-lease.py", description="One writer per dataset.")
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status")
    status.add_argument("dataset")
    status.add_argument("--format", choices=("text", "shell"), default="text")
    status.set_defaults(func=cmd_status)

    _add_taking_commands(sub)
    _add_holder_commands(sub)

    # `revert` is authorised by `handed_from` in the file rather than by a token
    # (the handoff minted a new one for the peer), so it is not a holder command.
    revert = sub.add_parser("revert")
    revert.add_argument("dataset")
    revert.set_defaults(func=cmd_revert)

    observe = sub.add_parser("observe")
    observe.add_argument("dataset")
    observe.add_argument("--peer-epoch", type=int, required=True)
    # Exactly one: WHO the peer's store names, or that it verifiably names
    # nobody. An omitted holder must not silently mean "nobody" — absence of an
    # argument is not an observation.
    seen = observe.add_mutually_exclusive_group(required=True)
    seen.add_argument("--peer-holder")
    seen.add_argument("--peer-unheld", action="store_true")
    # WHO RELEASED IT, when the peer store names nobody. `release` keeps this in
    # the peer store precisely so an observation can carry it; without it a
    # released peer at this host's own epoch is indistinguishable from a peer
    # that never minted that epoch, and the fork goes unseen.
    observe.add_argument("--peer-released-by")
    # WHAT THE PEER'S EPOCH WAS MINTED OVER: its `peer_at_mint`, forwarded from
    # its `status --format shell`. A released chain cannot otherwise tell a
    # peer that took over its release from one that never saw it.
    observe.add_argument("--peer-minted-over-epoch", type=int)
    observe.add_argument("--peer-minted-over-released-by")
    # The peer store's `DB_LEASE_LINEAGE`: which mint of each epoch it descends from.
    observe.add_argument("--peer-lineage")
    observe.set_defaults(func=cmd_observe)

    listing = sub.add_parser("list")
    listing.set_defaults(func=cmd_list)
    return parser


def main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
