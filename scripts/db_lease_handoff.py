"""The handoff protocol: give the lease away, and take it back if it was not taken.

Its own module because `db-lease.py` crossed the 400-line cap, and along the seam
the design document already draws: `acquire`, `force-take` and `observe` are about
who HOLDS a dataset, while these three are the ordered steps of moving it —
release, hand off, and the exit when the peer never accepted.

The ordering is the safety property and it lives in `docs/fleet-data-sync.md`:
the loser stops writing BEFORE the winner starts, so there is a window in which
neither host writes and never one in which both do. `release` is that window made
explicit; `handoff` closes it toward the peer; `revert` closes it back.
"""

from __future__ import annotations

import argparse
import time

from db_lease_actors import foreign_peer
from db_lease_authz import refuse_if_diverged, require_holder
from db_lease_lock import Lock
from db_lease_predicates import (
    epoch_of,
    next_epoch,
    peer_epoch_of,
)
from db_lease_shape import read_lease
from db_lease_state import (
    DEFAULT_TTL_SECONDS,
    EXIT_CONFLICT,
    EXIT_NO_HOST_ID,
    HOST_ID_RE,
    Lease,
    as_int,
    carry_forward,
    die,
    lease_path,
    new_lease,
    observe_seq,
    read_host_id,
    write_lease,
)


def cmd_release(args: argparse.Namespace) -> int:
    """Release leaves the dataset UNHELD, and promotes nobody.

    That is handoff step 3 from the design doc: a window in which neither host
    writes, entered deliberately, because a partition at this exact moment makes
    "who should take it" unanswerable. The epoch is kept so the next acquirer
    continues the sequence rather than restarting it.
    """

    path = lease_path(args.dataset)
    with Lock(path):
        host = read_host_id()
        data = require_holder(read_lease(path), args.dataset, host, args.token)
        epoch = epoch_of(data)
        # WHO HELD THE EPOCH THIS RECORD KEEPS. Clearing `holder` while keeping
        # `epoch` left the store saying "epoch 1, nobody" -- which is exactly what
        # a store that never minted epoch 1 also says, so the two are
        # indistinguishable at reunion. Two never-met hosts each mint epoch 1;
        # one writes, releases, and its release then reads as the legal
        # release-within-an-epoch, leaving the other PRIMARY and the fork
        # undetected (agent-review HIGH on hstack#1773). The identity is the only
        # thing that separates them, so the release keeps it.
        write_lease(path, {
            **data,
            "holder": None,
            "released_by": host,
            "released_at": time.time(),
            "token": None,
        })
    print(f"db-lease: released {args.dataset} at epoch {epoch}; nobody holds it now")
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    """Hand the lease to a named peer, bumping the epoch.

    Records the peer AS holder rather than clearing the lease: an interrupted
    handoff must leave a file that names who is supposed to have it, not one that
    names nobody.
    """

    path = lease_path(args.dataset)
    host = read_host_id()
    if not HOST_ID_RE.fullmatch(args.to):
        die(f"--to {args.to!r} is not a usable host id.", EXIT_NO_HOST_ID)
    if args.to == host:
        die(f"--to names this host ({host}); a handoff needs a different peer.", EXIT_CONFLICT)
    with Lock(path):
        data = require_holder(read_lease(path), args.dataset, host, args.token)
        ttl = as_int(data.get("ttl_seconds"), DEFAULT_TTL_SECONDS)
        # `carry_forward`, because `new_lease` starts fresh: a handoff after a
        # forced take was silently dropping `taken_from`/`divergence_possible`,
        # erasing the marker that says the displaced host must still export its
        # unseen writes before rejoining (round 4 of hstack#1773).
        handed = carry_forward(data, new_lease(args.dataset, args.to, next_epoch(data), ttl, time.time()))
        handed["handed_from"] = host
        write_lease(path, handed)
    print(f"db-lease: handed {args.dataset} to {args.to} at epoch {handed['epoch']}")
    return 0


def cmd_revert(args: argparse.Namespace) -> int:
    """Undo a handoff the peer never took. The safe exit, which had no command.

    `docs/fleet-data-sync.md` names `revert` as one of the four exits from a
    handoff and defines it precisely: allowed when the peer has NOT taken the
    lease, and safe *because* no write was accepted anywhere in between. There was
    no `revert` subcommand. An operator following the runbook could only get back
    through `force-take --i-accept-divergence`, which stamps
    `divergence_possible=true` and tells the other host to export its writes
    before rejoining — declaring a divergence that provably did not happen, on the
    one path the document calls safe.

    AUTHORISED BY THE FILE, not by a token. `handoff` mints a fresh lease for the
    peer with a new token, so the host that handed off no longer holds one. What
    it does have is `handed_from`, which that same handoff wrote and which names
    it. Only the host that handed the lease away may take it back this way.

    REFUSED once the peer has moved, and refused when nothing is KNOWN. An
    observation of the peer at or past the handed epoch means it accepted, so
    taking it back is a takeover and must go through `force-take`. No observation
    since the handoff means the peer's state is UNKNOWN — the `stuck` row of the
    design doc's step-2 table, where the handoff may have arrived while its
    acknowledgement did not — so the revert demands a post-handoff observation
    showing the peer holding nothing (see `_revert_evidence_refusal`).
    """
    path = lease_path(args.dataset)
    host = read_host_id()
    with Lock(path):
        data = read_lease(path)
        handed_epoch = epoch_of(data)
        refuse_if_diverged(data, args.dataset, host)
        refusal_why = _revert_refusal(data, host, args.dataset)
        if refusal_why is not None:
            die(refusal_why, EXIT_CONFLICT)
        assert data is not None
        ttl = as_int(data.get("ttl_seconds"), DEFAULT_TTL_SECONDS)
        restored = carry_forward(data, new_lease(args.dataset, host, next_epoch(data), ttl, time.time()))
        restored["reverted_from_epoch"] = handed_epoch
        write_lease(path, restored)
    print(f"db-lease: REVERTED the handoff of {args.dataset} at epoch {restored['epoch']}")
    print("db-lease: no divergence is possible — the peer never took the lease.")
    print(f"DB_LEASE_TOKEN={restored['token']}")
    return 0


def _revert_refusal(data: Lease | None, host: str, dataset: str) -> str | None:
    """Why this handoff may not be reverted, or None if it may."""
    if data is None:
        return f"there is no lease for {dataset!r} on this host, so there is no handoff to revert."
    if data.get("handed_from") != host:
        return (
            f"the lease on {dataset!r} was not handed away by this host "
            f"(handed_from={data.get('handed_from')!r}), so this host has nothing to take back. "
            f"Only the host that handed a lease away may revert it."
        )
    peer_epoch = peer_epoch_of(data)
    if peer_epoch >= epoch_of(data):
        return (
            f"the peer has been observed at epoch {peer_epoch}, at or past the {epoch_of(data)} "
            f"this host handed it. It ACCEPTED the handoff, so taking it back is a takeover and "
            f"not a revert: use `force-take --i-accept-divergence`, which records that the peer "
            f"may hold writes this host has never seen."
        )
    return _revert_evidence_refusal(data, host, dataset)


def _revert_absent_field_refusal(data: Lease, dataset: str) -> str | None:
    """The two fields `revert` cannot ask its question without.

    Split from ``_revert_evidence_refusal`` at the fleet's
    30-executable-line cap, along the seam its comments already draw:
    these two refuse because the record cannot SUPPORT the question --
    "nothing observed since" has no since -- while the arm left behind
    refuses because of what the record actually SAYS.

    Both read absence as a refusal rather than as a number nobody wrote:
    a missing `acquired_at` made every contact look post-handoff, and a
    missing `observe_seq_at_mint` did the same through the counter that
    replaced it (agent-review HIGH on hstack#1773, twice).
    """
    # `_require_lease_shape`, and a handed-away one inherits it through `{**data}`;
    # this refuses the remaining shape, a hand-written released lease that never
    # had one, rather than reasoning from a number nobody wrote.
    if "acquired_at" not in data:
        return (
            f"the lease for {dataset!r} records no 'acquired_at', so this host cannot say when it "
            f"was handed away, and 'nothing observed since' has no since. Reading it as 0 would "
            f"make any contact at all look like contact after the handoff and permit a `revert` "
            f"against a peer that already took it. Repair the lease, or use "
            f"`force-take --i-accept-divergence`."
        )
    # THE COUNTER, not the two clocks. `last_sync_at > acquired_at` are both
    # ADJUSTABLE wall-clock values, and a clock that moves BACKWARD between a
    # pre-handoff observation and the handoff makes the stale timestamp look
    # newer -- so this check passed with no post-handoff evidence at all and
    # `revert` minted a second writer while the peer was already writing
    # (agent-review HIGH on hstack#1773). `observe_seq` is written only by
    # `observe` and cannot move backwards, so "more observations than when this
    # record was minted" is a fact no clock change can fake.
    # ABSENCE IS NOT ZERO, and this counter inherited exactly the hole the
    # clocks had. `as_int(..., 0)` turned a MISSING stamp into "minted before
    # any observation", so every pre-handoff observation counted as
    # post-handoff evidence and `revert` minted this host as holder claiming
    # "no divergence is possible" -- the stuck case this check exists to refuse
    # (agent-review HIGH on hstack#1773). The `acquired_at` guard directly above
    # already refuses absence for the same reason; this one reasoned from a
    # number nobody wrote.
    if "observe_seq_at_mint" not in data:
        return (
            f"the lease for {dataset!r} records no 'observe_seq_at_mint', so this host cannot say "
            f"how much had been observed when the record was minted, and 'nothing observed since' "
            f"has no since. Reading it as 0 would make any earlier observation look like evidence "
            f"gathered after the handoff and permit a `revert` against a peer that already took "
            f"it. Repair the lease, or use `force-take --i-accept-divergence`."
        )
    return None


def _revert_evidence_refusal(data: Lease, host: str, dataset: str) -> str | None:
    """The peer must have been SEEN not holding it since the handoff.

    `revert` is defined only for a peer that has NOT taken the lease, and the
    ABSENCE of an observation cannot establish that: the handoff may have
    arrived while its acknowledgement did not, in which case the peer is
    already writing and a revert mints the second writer. The design doc calls
    that state `stuck`, not `revert` — an operator whose link is genuinely up
    records the evidence in one command (round 4 of hstack#1773).
    """
    # AN ABSENT TIMESTAMP IS NOT A ZERO ONE. `as_float(..., 0.0)` made a lease
    # carrying no `acquired_at` compare as "handed away at the epoch", so ANY
    # real `last_sync_at` looked like contact SINCE the handoff and `revert` was
    # allowed against a peer that had already accepted it — two writers (round 5
    # of hstack#1773). A holder-bearing lease is required to carry the field by
    absent = _revert_absent_field_refusal(data, dataset)
    if absent is not None:
        return absent
    if observe_seq(data) <= as_int(data.get("observe_seq_at_mint"), 0):
        return (
            f"nothing has been observed of the peer since {dataset!r} was handed away, so this "
            f"host cannot establish that the peer never took it — the handoff may have arrived "
            f"while its acknowledgement did not. That is `stuck`, not `revert`: re-establish "
            f"contact and record what the peer's store holds (`observe {dataset} --peer-epoch "
            f"<its epoch> --peer-unheld` if it holds nothing), or use "
            f"`force-take --i-accept-divergence`."
        )
    # ``foreign_peer``, not ``peer_holder``: an observed RELEASE still names who
    # minted the epoch its record kept. Reading only the held name let alpha
    # hand epoch 2 to beta, observe beta's independently minted-and-released
    # epoch 1, and revert -- the mint then treated that observation as a
    # continuation and reported no divergence possible, over beta's unseen
    # writes (agent-review HIGH on hstack#1773). Same predicate ``is_forked``
    # uses, so the evidence `revert` demands and the evidence a fork is detected
    # from cannot disagree.
    #
    # HOST-FILTERED ON PURPOSE. The peer's `status` names THIS host when the
    # peer is still a replica of this host's chain -- it has not taken the
    # handoff, which is the state `revert` exists for. A FORK behind that name
    # is caught before this runs, by `refuse_if_diverged` (lineage): that guard
    # is what round 45's revert-over-a-fork was missing.
    observed = foreign_peer(data, host)
    if observed is not None:
        return (
            f"at last contact the peer's store named {observed!r} on {dataset!r} "
            f"(epoch {peer_epoch_of(data)}), held OR released — either way the peer has been "
            f"on this chain, so this is not a handoff nobody took. If it holds nothing now, "
            f"`acquire` mints above it; if the two chains have both written, that is "
            f"`force-take --i-accept-divergence`. Not `revert`."
        )
    return None
