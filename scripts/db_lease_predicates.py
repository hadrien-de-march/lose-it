#!/usr/bin/env python3
"""What a lease MEANS: the predicates every decision path asks it about.

Split out of ``db_lease_state`` -- which had grown to 456 lines, past the
fleet's 400-line limit for new production files -- along the seam the module
already had. ``db_lease_state`` owns the FILE: where it lives, how it is read,
written and validated. This owns the QUESTIONS asked of one: who holds it,
whether it has expired, whether the two hosts have forked.

The dependency runs one way, which is why this is the seam that splits cleanly:
these predicates read a lease through ``as_int``/``as_float`` and nothing in
``db_lease_state`` calls back into them.

Every predicate here answers from the lease ALONE. None of them probes a host,
reads a clock it was not handed, or repairs what it finds -- a lease whose
fields cannot be trusted is refused when it is READ, by
``db_lease_shape.read_lease``, so that everything below can assume shape.
"""

from __future__ import annotations

import sys
from pathlib import Path

# The consumer symlinks this next to its siblings, and a symlinked script has
# its LINK directory on sys.path -- not the directory the file really lives in.
# Resolve first, exactly as db-lease.py does, or the import below looks in the
# wrong place.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_actors import (  # noqa: E402
    chains_disagree,
    continuation_verified,
    foreign_peer,
    local_actor,
    local_holds,
    peer_minted_over_local_release,
)
from db_lease_state import (  # noqa: E402
    DEFAULT_TTL_SECONDS,
    PEER_OBSERVATION_FIELDS,
    Lease,
    as_float,
    as_int,
    observe_seq,
)


def epoch_of(data: Lease | None) -> int:
    return as_int(data.get("epoch")) if data else 0


def peer_epoch_of(data: Lease | None) -> int:
    return as_int(data.get("peer_epoch")) if data else 0


def is_expired(data: Lease, now: float) -> bool:
    ttl = as_float(data.get("ttl_seconds"), float(DEFAULT_TTL_SECONDS))
    return now - as_float(data.get("last_heartbeat")) > ttl


def known_holder(data: Lease | None, host: str) -> tuple[str | None, int]:
    """Who holds this dataset as far as this host knows, and at which epoch.

    THE HELPER THE SIX ROUND-1 HIGHS WERE ALL MISSING. The lease store is
    per-host: this file records what THIS host holds in `holder`/`epoch`, and
    what it last learned about the peer in `peer_holder`/`peer_epoch`. Every
    decision path read only the first pair, so a host that had observed the peer
    holding the dataset still behaved as though nobody held it — `acquire`
    granted itself epoch 1 against a peer at epoch 5, and `force-take` recorded
    `taken_from=None` and `divergence_possible=False` while taking a dataset
    straight out from under a live writer.

    The peer only counts when it is AT OR AHEAD of this host's own epoch. A peer
    observation older than this host's lease describes a dataset this host has
    since legitimately taken, and must not un-take it.
    """
    local = data.get("holder") if data else None
    local_epoch = epoch_of(data)
    peer = data.get("peer_holder") if data else None
    peer_epoch = peer_epoch_of(data)
    # THE EPOCH COMPARISON ONLY SPEAKS FOR A LEASE THIS HOST STILL HOLDS. A
    # RELEASED record keeps its epoch as the sequence marker, and comparing a live
    # peer observation against it discarded the peer: alpha releases epoch 2,
    # observes beta still holding epoch 1, and `known_holder` reported NOBODY, so
    # alpha minted epoch 3 and wrote alongside beta (round 5 of hstack#1773).
    # "This host has since legitimately taken it" is a statement about HOLDING it,
    # so it is conditioned on holding it.
    local_held = isinstance(local, str) and bool(local)
    # EPOCH 0 IS THE NEVER-MINTED SENTINEL, so a peer NAMED at it is not a
    # live writer -- it is a record no mint path can produce (`next_epoch` of
    # an empty store is 1). Counting it as one refused a legitimate offline
    # `acquire` of an unheld dataset with exit 3 ("held by the PEER at epoch
    # 0"), and turned a live PRIMARY that recorded the same observation into
    # DIVERGED with heartbeat blocked at 8 -- writes stopped on evidence that
    # cannot exist (agent-review HIGH on hstack#1773).
    if isinstance(peer, str) and peer and peer != host and peer_epoch >= 1 and (
        not local_held or peer_epoch >= local_epoch
    ):
        return peer, peer_epoch
    # AN OBSERVED RELEASE IS NEWS TOO, and only the NAMED half of the peer record
    # was being read. `--peer-unheld` records `peer_holder: None` at an epoch, and
    # that is a positive statement -- the peer's store was SEEN holding nothing --
    # not an absence of information. Skipping it left the earlier foreign-holder
    # record standing: alpha hands epoch 2 to beta, later observes beta unheld at
    # epoch 3, and `status` still reported beta holding epoch 2 while `acquire`
    # refused instead of minting epoch 4 (agent-review HIGH on hstack#1773).
    #
    # It supersedes only a record naming SOMEONE ELSE, and only from at or ahead
    # of that record's epoch. A peer saying "I hold nothing" says nothing about a
    # lease THIS host holds, and an older reading is never a correction -- the two
    # halves of the same rule the named branch above applies.
    #
    # A NEWER HANDOFF BACK TO THIS HOST supersedes the same record. The peer
    # branch above skips a peer naming this host -- it is not a FOREIGN
    # holder -- and so the obsolete handed-away record won: alpha hands epoch
    # 2 to beta, beta takes epoch 3 and hands epoch 4 back, and alpha, having
    # observed `--peer-holder alpha --peer-epoch 4`, still read beta at epoch 2
    # and refused its own acquire (agent-review HIGH on hstack#1773, round 36).
    # The newest observed epoch wins. STRICTLY newer only: at the SAME epoch a
    # claim naming this host against a record naming beta is the conflict that
    # must keep refusing.
    peer_seen = data is not None and "peer_holder" in data
    if local_held and local != host and (
        (peer_seen and peer is None and peer_epoch >= local_epoch)
        or (peer == host and peer_epoch > local_epoch)
    ):
        return None, max(local_epoch, peer_epoch)
    if isinstance(local, str) and local:
        return local, local_epoch
    return None, local_epoch


def next_epoch(data: Lease | None) -> int:
    """One past the highest epoch this host knows about, local or peer.

    `epoch_of(data) + 1` alone re-issued an epoch the peer had already used, so
    two hosts could both believe they held epoch 1 (round 1 of hstack#1773).
    """
    return max(epoch_of(data), peer_epoch_of(data)) + 1


def _transfer_explains(data: Lease, other: str | None, peer_epoch: int) -> bool:
    """Whether a RECORDED transfer accounts for seeing *other* at *peer_epoch*.

    ONE transfer legitimately explains the peer sitting at an OLDER epoch: this
    host FORCE-TOOK it from that peer at or past the observed epoch, so the
    conflict was deliberately accepted and is already marked.

    THERE WAS A SECOND ARM AND IT COULD NEVER FIRE. It read "this lease was
    HANDED here by that peer", testing `handed_from == other`, which describes
    the RECEIVER's view of a handoff -- a view nothing ever writes.
    `handed_from` is set in exactly one place, `cmd_handoff`, always to the
    LOCAL host, on a record whose `holder` is the PEER; and `is_forked` returns
    early unless `holder == host`. So the field is never both present and equal
    to `other` on any record this function sees. Driven end to end -- acquire,
    handoff, observe, revert, reading the file back at each step -- `handed_from`
    is only ever the local name or absent (agent-review round 10 raised a
    dependency on this arm; the arm itself was the defect).

    A dead exemption is worse than none: it reads as a safety carve-out, so the
    next reader reasons about a case the code cannot reach. The giver's own
    store is already handled, and more cheaply -- `holder` is the peer there, so
    `is_forked` never gets this far.

    One rule, asked by both the named-holder and the released-peer paths, so the
    two cannot drift apart -- which they had: the released path once tested only
    for equal epochs and so waved a genuine fork through.
    """
    # A NAMELESS PEER IS EXPLAINED BY NOTHING, and must not be explained by
    # ABSENCE. Every recorded transfer names the host it came from, so an
    # observation carrying no name can never match one. Reached with `other`
    # None, the comparison below would have asked `data.get("taken_from") ==
    # None`, which is TRUE on the ordinary record that force-took nothing --
    # turning "no transfer was recorded" into "a transfer explains it".
    if other is None:
        return False
    return data.get("taken_from") == other and peer_epoch <= as_int(
        data.get("taken_from_epoch"), -1
    )


def is_forked(data: Lease | None, host: str) -> bool:
    """This host holds the dataset, and the peer's store was seen naming ANOTHER holder.

    Nothing can stop two disconnected hosts from each taking a dataset neither
    has ever seen held — with per-host stores and no link there is no
    coordinator to ask, and refusing on that basis would mean a host could never
    take an unheld dataset while offline. That is inherent. What this predicate
    guarantees is that reunion NOTICES: two hosts cannot both hold one dataset,
    so an observation of the peer holding it while this host does is a fork
    whatever the epochs.

    Round 2 caught only the equal-epoch case. Drill 6 then produced a fork with
    the peer BEHIND — a force-take by a host that never observed the other mints
    epoch 1, so on reunion this host at epoch 3 saw "not ahead, not equal" and
    both stayed PRIMARY (round 4 of hstack#1773). The peer-AHEAD case remains
    `is_stale_primary`.

    Exactly three RECORDED facts say the chains met, and only those:

    * this host minted its epoch with the observation in hand (``_minted_knowing``);
    * the PEER minted its epoch over this host's release, as its own mint
      snapshot records (``peer_minted_over_local_release``);
    * this host FORCE-TOOK it from that peer at or past the observed epoch, so
      the conflict was deliberately accepted and is already marked.
    """
    if chains_disagree(data, host):  # lineage, or an epoch this host handed away minted twice
        return True
    if not local_actor(data, host):
        return False
    # A RELEASED PEER STILL NAMES WHO MINTED THE EPOCH IT KEPT. `peer_holder` is
    # None for an observed release, so reading only that name missed a fork the
    # moment one side released (round-8 HIGH). Both names now feed ONE rule
    # rather than two: an earlier revision gave the released case its own weaker
    # test -- equal epochs only -- and that let a real fork through. With alpha
    # at epoch 3 and a never-met beta having minted, written and released epoch
    # 1, the epochs differ, so the release read as ordinary history and alpha
    # stayed PRIMARY over beta's unreconcilable writes (round-9 HIGH). "Behind"
    # means SUPERSEDED only when a RECORDED transfer says this host was there
    # for it, which is exactly what the shared rule asks.
    other = foreign_peer(data, host)
    peer_epoch, epoch = peer_epoch_of(data), epoch_of(data)
    # A RECORDED EPOCH IS A PEER, NAME OR NO NAME. `foreign_peer` answers WHO,
    # and returning False whenever it could not say made an observation that
    # names nobody indistinguishable from never having observed a peer at all.
    # `observe --peer-epoch 2 --peer-unheld` writes exactly that record -- both
    # name fields null, `peer_epoch` 2 -- so after a release it reported UNHELD
    # exit 0 and the next `acquire` minted epoch 3 as PRIMARY over a second
    # chain it had been TOLD about; the same nameless observe could even restore
    # PRIMARY on a record where a NAMED fork had already blocked heartbeat at
    # exit 8 (agent-review HIGH on hstack#1773).
    #
    # ONLY THE AHEAD SHAPE. `_unheld_needs_releaser` already refuses a nameless
    # EQUAL-epoch observation at the surface that would record it, and a peer
    # BEHIND is older news this host superseded -- so calling either a fork here
    # would be a second, harsher answer to a question already answered. A
    # nameless peer AHEAD is the shape nothing else covers: `is_stale_primary`
    # declines it because this host no longer holds, and no name means no
    # recorded transfer can account for it.
    if other is None and peer_epoch <= epoch:
        return False
    # DELEGATED ONLY WHERE THE DELEGATE ACTUALLY LOOKS. "Peer ahead" was handed
    # wholesale to `is_stale_primary`, but that predicate answers about a host
    # that still BELIEVES IT HOLDS the dataset (`holder == host`). A local chain
    # that has been RELEASED matched neither: `is_forked` returned False here
    # and `is_stale_primary` returned False on the holder test, so
    #
    #     acquire (epoch 1); release;
    #     observe --peer-epoch 2 --peer-unheld --peer-released-by beta
    #
    # reported UNHELD, exit 0, and the next `acquire` minted epoch 3 as PRIMARY
    # with no divergence marker -- two chains that never met, both released,
    # which is exactly what the EQUAL-epoch form of this already calls DIVERGED
    # (agent-review HIGH on hstack#1773). The epochs differing is not evidence
    # the chains met.
    #
    # So the early return keeps only the case its delegate covers, and a
    # released chain falls through to the shared rule below: behind or ahead, a
    # peer is SUPERSEDED only when a recorded transfer says this host was there
    # for it.
    #
    # WHETHER THE PEER STILL HOLDS IS NOT EVIDENCE THE CHAINS MET. This return
    # also exempted a released local chain whenever the peer was seen HOLDING
    # the later epoch, on the theory that a live holder is simply the current
    # owner. But the question is not who writes NEXT, it is whether this host's
    # released writes are on the peer's branch -- and a peer that still holds
    # knows no more about them than one that has released. The same history
    # read REPLICA exit 0 with the peer holding and DIVERGED exit 8 once it
    # released, so a sync agent gating on the exit code re-synced over the
    # unreplicated branch in the first shape (agent-review MEDIUM on
    # hstack#1773). Both shapes now take the shared rule below.
    if peer_epoch > epoch and local_holds(data, host):
        return False
    if peer_minted_over_local_release(data, host) or continuation_verified(data, host):
        return False
    if _minted_knowing(data):
        # THIS HOST MINTED ITS EPOCH WITH THAT OBSERVATION ALREADY IN HAND, so
        # the two chains met and this is a continuation. Removing the dead
        # `handed_from` arm left no exemption for the ordinary release-then-
        # reacquire: beta releases the epoch alpha handed it, alpha observes
        # the release, alpha acquires above it -- and the carried release then
        # read as a fork, blocking heartbeat on a lease nobody ever contested
        # (agent-review HIGH, round 11, on a regression this PR introduced in
        # round 10).
        #
        # The discriminator is NOT the epoch ordering -- a never-met peer is
        # also "behind" -- it is WHEN the observation arrived relative to the
        # mint, which is the same `last_sync_at` vs `acquired_at` comparison
        # `revert` already uses to ask whether there has been contact since a
        # handoff.
        return False
    return not _transfer_explains(data, other, peer_epoch)


def _minted_knowing(data: Lease) -> bool:
    """Whether this host minted its current epoch AFTER recording the observation.

    Asked of the OBSERVATION COUNTER, not of two wall clocks. `last_sync_at`
    and `acquired_at` are both adjustable, and a clock that moves backwards
    reorders them -- the same defect `revert` was carrying, in the predicate
    that answers the same question (agent-review HIGH on hstack#1773). Fixing
    one and leaving the other is how this file has found the next site every
    round, so the two moved together.

    FAILS CLOSED on a record with no snapshot: `observe_seq_at_mint` is stamped
    by `carry_forward` on every mint, so its absence means the record predates
    this rule, and treating that as "minted knowing" would hand out the
    exemption to exactly the records that cannot support it.
    """

    if "peer_at_mint" not in data:
        return False
    # NOTHING COUNTED MEANS NOTHING KNOWN. A record can carry a peer observation
    # whose count is 0 -- written by hand, or by a version that predates the
    # counter -- and `0 <= 0` would read that as "minted with it in hand" and
    # grant the continuation exemption to exactly the records that cannot
    # support it. The old clock version failed CLOSED here because an absent
    # `last_sync_at` is not a number; the counter has to be told to.
    if observe_seq(data) == 0:
        return False
    # THE OBSERVATION THIS RECORD WAS MINTED WITH, still the one it has. A
    # REPEAT of it changes the counter and not the answer; a peer that has moved
    # -- different actor, or a later epoch -- changes the answer and lifts the
    # exemption, which is the case this predicate exists to catch.
    minted_with = data.get("peer_at_mint")
    if not isinstance(minted_with, dict):
        return False
    return all(_still_the_mint_snapshot(field, data, minted_with) for field in PEER_OBSERVATION_FIELDS)


def _still_the_mint_snapshot(field: str, data: Lease, minted_with: dict[str, object]) -> bool:
    """Whether one observation field still reads as it did at mint.

    Equal is equal. The one asymmetry is ``peer_released_by`` going from
    UNRECORDED to a name at the SAME epoch and the same holder: that is the
    ADD ``_apply_observation`` already accepts as a refinement of a nameless
    unheld sighting, not a peer that has moved. Reading it as movement lifted
    the continuation exemption on the record this host minted with that very
    sighting in hand -- ``status`` flipped to DIVERGED and the acquire token
    stopped heartbeating (agent-review HIGH on hstack#1773).

    Asymmetric on purpose: a releaser CHANGING (beta, then gamma) is a
    different actor and still lifts it, and a releaser DISAPPEARING is not a
    shape ``_apply_observation`` can produce.
    """
    live, minted = data.get(field), minted_with.get(field)
    if live == minted:
        return True
    if field != "peer_released_by" or minted is not None:
        return False
    # The ADD is only an ADD if everything ELSE about the sighting still matches.
    return all(data.get(other) == minted_with.get(other) for other in PEER_OBSERVATION_FIELDS if other != field)

def displaced_chain(data: Lease | None, host: str) -> tuple[str | None, int] | None:
    """The peer chain a force-take would displace, or None if it displaces nothing.

    `force-take` chose its displaced party from `known_holder`, which ranks by
    epoch and so names THIS host whenever the peer is behind. Round 9 patched
    the fork case only, and the other half of divergence was left uncovered:
    `is_forked` delegates peer-AHEAD-while-holding to `is_stale_primary`, so a
    stale primary force-took itself -- printing "FORCE-TOOK ... from alpha"
    over its own name, writing `divergence_possible=False` and NO `taken_from`,
    and turning a DIVERGED record into a clean PRIMARY. The marker this command
    exists to write was skipped on the one command that always needs it, and
    the displaced host's unseen writes stopped being discoverable at all
    (agent-review HIGH on hstack#1773).

    So displacement is asked ONCE, of both halves of divergence together.

    A NAMELESS chain still displaces something. A peer epoch with no actor
    recorded is a second chain whose identity is missing, not the absence of
    one -- the same reading `is_forked` now takes -- so it reports a
    displacement whose name is None rather than no displacement. Callers must
    branch on the None RESULT, not on a None name; a missing name is exactly
    how the round-1 bug wrote `taken_from=None` and called it a self-take.
    """
    if data is None:
        return None
    if not (is_forked(data, host) or is_stale_primary(data, host)):
        return None
    peer_epoch = peer_epoch_of(data)
    if peer_epoch <= 0:
        return None
    return foreign_peer(data, host), peer_epoch


def is_stale_primary(data: Lease | None, host: str) -> bool:
    """This host believes it holds the dataset; the peer has moved past it.

    See the module docstring for why this cannot be discovered without an
    ``observe``. What matters here is that once it IS known, every write path must
    refuse — a laptop resuming writes into a database the other machine has moved
    on from is the failure the whole epoch mechanism exists to catch.
    """

    if data is None:
        return False
    return data.get("holder") == host and peer_epoch_of(data) > epoch_of(data)
