#!/usr/bin/env python3
"""What the operator is SHOWN: `status`, `list`, and the divergence report.

Split out of `db-lease.py` when that file reached 410 lines against the fleet's
under-400 limit (agent-review MEDIUM on hstack#1773). The seam is the one the
command set already had: everything here only READS a lease and prints, and
everything left there can change one. No command in this module takes a lock,
writes a file, or mints an epoch.

The dependency runs one way, as it does across the rest of this family: this
imports the predicates and the vocabulary and nothing imports back.
"""

from __future__ import annotations

import argparse
import shlex
import sys
import time
from pathlib import Path

# The consumer symlinks this next to its siblings, and a symlinked script has
# its LINK directory on sys.path -- not the directory the file really lives in.

sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_actors import (  # noqa: E402
    foreign_holder,
    foreign_peer,
    format_lineage,
    local_holds,
    release_minted_over,
)
from db_lease_authz import local_sighting, peer_chain_phrase  # noqa: E402
from db_lease_predicates import (  # noqa: E402
    epoch_of,
    is_expired,
    is_forked,
    is_stale_primary,
    known_holder,
    peer_epoch_of,
)
from db_lease_shape import read_lease  # noqa: E402
from db_lease_state import (  # noqa: E402
    EXIT_STALE_EPOCH,
    Lease,
    dataset_of_path,
    lease_path,
    lease_root,
    lineage_of,
    read_host_id,
)


def _state_of(data: Lease | None, host: str, now: float) -> str:
    """What this host may do — reading BOTH halves of the per-host store.

    `data.get("holder") is None` meant UNHELD, so a fresh host that had observed
    the peer holding epoch 5 reported UNHELD with an empty holder, while `acquire`
    on the same file correctly refused because the peer holds it. Status and the
    command that acts on it disagreed about the same fact (round 2 of
    hstack#1773), and status is the half a human reads.
    """
    if is_forked(data, host) or is_stale_primary(data, host):
        return "DIVERGED"
    holder, _epoch = known_holder(data, host)
    if holder is None:
        return "UNHELD"
    if holder != host:
        return "REPLICA"
    return "PRIMARY" if not is_expired(data, now) else "PRIMARY_STALE_HEARTBEAT"


def cmd_status(args: argparse.Namespace) -> int:
    data = read_lease(lease_path(args.dataset))
    host = read_host_id()
    # ONE `now` for the whole command: `_state_of` is called twice below (once
    # here, once through `summary_line`) and two clock reads can straddle a TTL
    # boundary, so the state printed would not be the state the exit code was
    # decided from.
    now = time.time()
    state = _state_of(data, host, now)
    # THE EPOCH THAT BELONGS TO THE HOLDER BEING REPORTED. This discarded it and
    # printed the LOCAL epoch, so a fresh host that had observed the peer at
    # epoch 5 reported `REPLICA holder=alpha epoch=0` — naming a holder and an
    # epoch that never went together (round 2 of hstack#1773).
    holder, holder_epoch = known_holder(data, host)
    if args.format == "shell":
        # QUOTED, because this output exists to be `eval`-ed.
        #
        # The LIVE guards are elsewhere and they are the ones under test:
        # `observe` refuses a `--peer-holder` that is not a host id, and
        # `read_lease` refuses a lease file whose recorded `peer_holder` is not
        # one — so a hand-edited `x; id` never reaches this line at all (round 2
        # of hstack#1773).
        #
        # This quoting is therefore UNREACHABLE with today's `HOST_ID_RE`, which
        # admits only `[a-z0-9-]`: no value that passes validation contains
        # anything a shell would act on, and a mutation removing the quoting
        # survives the suite for exactly that reason. It stays as the guard that
        # would still hold if that regex were ever widened — the failure it
        # prevents is a caller executing injected syntax — and it is documented
        # as such rather than counted as tested.
        print(f"DB_LEASE_STATE={shlex.quote(state)}")
        print(f"DB_LEASE_HOLDER={shlex.quote(holder or '')}")
        print(f"DB_LEASE_EPOCH={holder_epoch}")
        print(f"DB_LEASE_PEER_EPOCH={peer_epoch_of(data)}")
        # The release this record's epoch was minted over, for the PEER's
        # `observe --peer-minted-over-*`: only this store knows it, and without
        # it a peer that released reads this host's takeover as a fork.
        over_epoch, over_releaser = release_minted_over(data) or ("", "")
        print(f"DB_LEASE_MINTED_OVER_EPOCH={over_epoch}")
        print(f"DB_LEASE_MINTED_OVER_RELEASED_BY={shlex.quote(over_releaser)}")
        # This chain's lineage, for the peer's `observe --peer-lineage` (round 43).
        print(f"DB_LEASE_LINEAGE={format_lineage(lineage_of(data, 'lineage'))}")
    else:
        print(summary_line(args.dataset, data, host, now))
    # A DETECTED DIVERGENCE IS NOT A SUCCESSFUL STATUS. Both formats returned 0,
    # so a caller gating on the exit code — which is the whole reason the `shell`
    # format exists — read a stale primary as "all fine" (round 1 of hstack#1773).
    # The state is still printed on stdout for the caller that wants to parse it;
    # the exit code and stderr are what make it impossible to miss.
    if state == "DIVERGED":
        return report_divergence(args.dataset, data, host)
    return 0


def _forked_epochs_phrase(data: Lease, host: str, epoch: int, peer_epoch: int) -> str:
    """How the two forked chains stand, in the words the record supports.

    This said "BOTH hold epoch N" for every equal-epoch fork. But the fork that
    round 18 taught this command to detect is precisely the one where NEITHER
    side still holds -- two hosts that never met, each acquired, wrote and
    released epoch 1 -- so the surface an operator reads first told them two
    hosts were holding a dataset nobody was holding. `_peer_sighting` already
    draws this distinction on the acquire and heartbeat refusals; the report
    did not (agent-review MEDIUM on hstack#1773).

    Only what each side is RECORDED as doing is claimed, so an operator can
    tell "stop the other writer" from "reconcile two finished branches".
    """
    holds_here = local_holds(data, host)
    peer_holds = foreign_holder(data, host) is not None
    if peer_epoch != epoch:
        # The same three-way split the equal-epoch branch makes below. This
        # said "hold it at epochs N and M" whenever EITHER side still held, so a
        # live local lease beside a RELEASED peer read as both holding -- while
        # the record one field over named the peer as having released
        # (agent-review MEDIUM on hstack#1773).
        if holds_here and peer_holds:
            return f"hold it at epochs {epoch} and {peer_epoch}"
        if not holds_here and not peer_holds:
            return f"recorded epochs {epoch} and {peer_epoch}, and neither still holds it"
        still = "this host" if holds_here else "the peer"
        return f"recorded epochs {epoch} and {peer_epoch}, and only {still} still holds it"
    if holds_here and peer_holds:
        return f"BOTH hold epoch {epoch}"
    if not holds_here and not peer_holds:
        return f"BOTH minted epoch {epoch}, and neither still holds it"
    still = "this host" if holds_here else "the peer"
    return f"BOTH minted epoch {epoch}, and only {still} still holds it"


def report_divergence(dataset: str, data: Lease | None, host: str) -> int:
    """Say WHICH divergence this is; the operator acts differently on each.

    Its own step because `cmd_status` reached the 30-line cap, and the seam is
    real: everything above decides what to PRINT for a healthy dataset, and this
    explains a broken one.

    The message said "the peer has moved to epoch N" unconditionally, which is
    simply false for a fork where both hosts minted the SAME epoch — and it hid
    the one fact that tells the two situations apart (round 2 of hstack#1773).
    Drill 6 added the third shape: a fork with the peer BEHIND, where the two
    epochs differ and naming only one of them would hide the fork entirely.
    """
    chain = peer_chain_phrase(data, host) if data is not None else None
    if data is not None and chain is not None:
        # The actor sentences below cannot say it: the peer may name THIS host,
        # or the right recipient on a branch that never met this one.
        why = (
            f"{local_sighting(data, dataset, host, epoch_of(data))}, and {chain}. The sequence "
            f"forked while the two could not see each other, so neither copy is authoritative."
        )
    elif is_forked(data, host):
        peer_epoch, epoch = peer_epoch_of(data), epoch_of(data)
        # The ACTOR, from whichever field carries it. A fork detected through a
        # released peer has `peer_holder` null and the identity in
        # `peer_released_by`, so reading only the first diagnosed a real fork as
        # involving `None` -- naming nobody in the one message whose whole job is
        # to say who the other branch belongs to (agent-review MEDIUM, round 9).
        peer = foreign_peer(data, host)
        # AND A THIRD TIME, FOR A PEER WITH NO NAME AT ALL. The comment above
        # records this message once diagnosing a real fork as involving `None`.
        # An observation carrying an epoch and neither name is now a fork too
        # (round 19), and it arrives here with `foreign_peer` returning None --
        # printing that literal `None` again, in the one message whose whole job
        # is to say whose the other branch is. The record has no actor, so the
        # message says THAT rather than a Python repr of the absence.
        other = repr(peer) if peer is not None else "a chain with no actor recorded"
        held = _forked_epochs_phrase(data, host, epoch, peer_epoch)
        why = (
            f"this host and {other} {held}. The sequence forked while the two could not "
            f"see each other, so neither copy is authoritative."
        )
    else:
        why = (
            f"this host believes it holds the lease, but the peer has moved to epoch "
            f"{peer_epoch_of(data)}."
        )
    print(
        f"db-lease: {dataset} is DIVERGED — {why} Writes must stay refused until a human "
        f"resolves it. See docs/fleet-data-sync.md.",
        file=sys.stderr,
    )
    return EXIT_STALE_EPOCH

def summary_line(dataset: str, data: Lease | None, host: str, now: float) -> str:
    """The one sentence `status` and `list` both print about a dataset.

    Extracted so the two surfaces cannot disagree, which they did: `list` read
    `data["holder"]` directly -- the LOCAL half of a per-host store -- so after
    observing peer `alpha` holding epoch 5, `status` said `REPLICA holder=alpha
    epoch=5` while `list` said `holder=None epoch=0`, hiding the live holder on
    the surface an operator sweeps FIRST (agent-review MEDIUM on hstack#1773).
    That is the same defect `known_holder` was introduced to end for the
    decision paths; `list` was simply never moved onto it.
    """
    holder, holder_epoch = known_holder(data, host)
    return (
        f"{dataset}: {_state_of(data, host, now)} holder={holder or None} "
        f"epoch={holder_epoch}"
    )


def cmd_list(_args: argparse.Namespace) -> int:
    root = lease_root()
    # `lease_root` refuses a root that exists and is NOT a directory, so the only
    # thing left to tolerate here is a root that does not exist yet -- nothing
    # has ever been leased, which is a genuine empty store and not an error.
    if not root.exists():
        return 0
    host = read_host_id()
    now = time.time()
    diverged: list[str] = []
    for entry in sorted(root.glob("*.json")):
        data = read_lease(entry)
        dataset = dataset_of_path(entry)
        print(
            f"{summary_line(dataset, data, host, now)} "
            f"peer_epoch={peer_epoch_of(data)}"
        )
        if _state_of(data, host, now) == "DIVERGED":
            diverged.append(dataset)
    # A DETECTED DIVERGENCE IS NOT A SUCCESSFUL LISTING, for the same reason
    # `status` already exits non-zero on one: automation gating on this command
    # received neither a non-zero status nor a stderr diagnostic, so a fork
    # scrolled past in stdout as though it were an ordinary row (agent-review
    # MEDIUM, round 9). The rows still print in full -- a caller parsing stdout
    # is unaffected -- and the exit code is what makes it impossible to miss.
    if diverged:
        print(
            f"db-lease: {len(diverged)} dataset(s) DIVERGED — {', '.join(diverged)}. "
            f"Writes must stay refused until a human resolves it. "
            f"See docs/fleet-data-sync.md.",
            file=sys.stderr,
        )
        return EXIT_STALE_EPOCH
    return 0
