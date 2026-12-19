"""May THIS process write to this dataset, and what to say when it may not.

One module because the answer and its explanation are one unit: `require_holder`
builds its refusals from `refusal`/`stale_refusal`, so separating them only
created an import cycle back into `db_lease_state`.

It lives outside `db_lease_state` because that module crossed the 400-line cap and
this is the coherent piece to lift: everything left there describes what a lease
IS, while this decides what a caller may do with one.

The standard the messages hold to is in CLAUDE.md: a refusal names the affected
object, the observed and expected values, and the exact override — a refusal the
operator cannot act on is itself a defect. They are standing in front of a laptop
that will not let them write, and "denied" is not a next step.
"""

from __future__ import annotations

from db_lease_actors import (
    chains_disagree,
    handed_away_to,
    handoff_reminted,
    local_actor,
    recorded_fork,
    unexplained_lineage_clash,
)
from db_lease_predicates import (
    epoch_of,
    is_forked,
    is_stale_primary,
    local_holds,
    peer_epoch_of,
)
from db_lease_state import (
    EXIT_BAD_TOKEN,
    EXIT_CONFLICT,
    EXIT_NOT_ACTIVE,
    EXIT_STALE_EPOCH,
    Lease,
    die,
)


def observation_refusal(data: Lease | None, peer_epoch: int, peer_holder: str | None) -> str | None:
    """Why this observation must not be recorded, or None if it may be.

    Here rather than in the CLI because these are facts about epochs, not about
    argument parsing — and a refusal with its explanation is this module's one
    unit. `peer_holder=None` is the `--peer-unheld` form: the peer's store was
    SEEN holding nothing, which at the same epoch is a release — the one legal
    same-epoch transition — so only a NAMED holder can fork.

    Two rules, and they fail in opposite directions:

    * **Backward is stale.** An epoch is monotonic, so a lower reading is older
      news and never a correction. Applying one let a host that had correctly
      become DIVERGED return to PRIMARY on a late-delivered observation.
    * **Equal, from a different holder, is a FORK.** Overwriting the recorded
      holder at the same epoch laundered a conflict into an update, after which
      `acquire` saw a peer naming this host and minted the next epoch — taking a
      dataset the real peer may still be writing.
    """
    known = peer_epoch_of(data)
    if peer_epoch < known:
        return (
            f"peer epoch {peer_epoch} is behind the {known} already recorded. An epoch only "
            f"ever advances, so this is older news and applying it would un-detect a divergence."
        )
    if peer_epoch != known or peer_holder is None:
        return None
    return _same_epoch_refusal(data, known, peer_holder)


def _same_epoch_refusal(data: Lease | None, known: int, peer_holder: str) -> str | None:
    """Both ways a NAMED holder can contradict what this host already recorded at
    the same epoch.

    Extracted so each rule is read on its own -- the caller was over the 30-line
    cap, and these two fail in OPPOSITE directions (agent-review MEDIUM on
    hstack#1773). Reached only with ``peer_epoch == known`` and a named
    ``peer_holder``, so every early return the caller makes stays the caller's.
    """
    recorded = (data or {}).get("peer_holder")
    # WITHIN one epoch the peer holds and then releases, never the reverse. So a
    # record of "peer holds nothing at epoch N" is LATER news than any claim
    # that somebody holds epoch N, and accepting the claim rewrote a release
    # that had already been observed: after beta recorded alpha releasing epoch
    # 5 and acquired epoch 6, a delayed "alpha holds epoch 5" was applied and
    # marked beta DIVERGED against a fork that never happened, blocking
    # heartbeat and release until a human reconciled it (agent-review HIGH on
    # hstack#1773 round 7).
    #
    # Only when the epoch is one this host has actually recorded: `known` also
    # reads 0 for a lease that has never seen the peer, and refusing there would
    # drop the FIRST observation of epoch 0.
    if recorded is None and "peer_holder" in (data or {}):
        return (
            f"epoch {known} is already recorded with the peer holding NOTHING, and this "
            f"observation says {peer_holder!r} holds it. Within one epoch a holder releases "
            f"and does not re-acquire, so this is older news and applying it would invent a "
            f"divergence against a release already seen."
        )
    if isinstance(recorded, str) and recorded and recorded != peer_holder:
        return (
            f"epoch {known} is already recorded as held by {recorded!r}, and {peer_holder!r} "
            f"claims the same epoch. Two hosts minted one epoch, so the sequence has forked and "
            f"only a human can say which branch is real."
        )
    return None


def observation_is_a_fork(
    data: Lease | None, peer_epoch: int, peer_holder: str | None, host: str
) -> bool:
    """Whether this observation is the DEFINITIVE fork, not merely older news.

    Two refusals share one exit and mean opposite things. "This is stale" says
    the record already holds a later truth, so changing nothing is right. "Two
    hosts minted one epoch" says the record does NOT yet hold the truth -- and
    it was refused with the same "Nothing was changed", so a split-brain was
    diagnosed in a sentence and then dropped, after which the next heartbeat
    with a valid token succeeded (agent-review HIGH on hstack#1773).

    A fork is the one refused observation that must still be WRITTEN: it IS the
    evidence, and the refusal is only about not letting the run continue.

    A CLAIM NAMING THIS HOST IS A FORK TOO, and is recorded WITHOUT touching
    the peer fields. Round 2's defect was the overwrite: recording "alpha holds
    2" replaced the peer's name with our own, and `acquire` -- which ignores a
    peer naming this host -- minted over a peer that may still be writing. The
    cure refused the claim and changed nothing, which threw the fork away: the
    next observation (the peer releasing 2) then read as ordinary and `acquire`
    minted epoch 3 without force-take (agent-review HIGH on hstack#1773, round
    50). So both claims are forks; `_record_refused_observation` writes
    `recorded_fork` for both and applies the observation only when it names
    another host, so the known peer holder is never replaced by this host.
    """

    if peer_holder is None:
        return False
    if peer_epoch != peer_epoch_of(data):
        return False
    recorded = (data or {}).get("peer_holder")
    return isinstance(recorded, str) and bool(recorded) and recorded != peer_holder


def refusal(data: Lease, dataset: str, why: str) -> str:
    """Every refusal names the holder, the epoch, and the exact override.

    A refusal the operator cannot act on is a defect: they are standing in front of
    a laptop that will not let them write, and "denied" is not a next step.
    """

    return (
        f"{why} dataset {dataset!r} is held by {data.get('holder')!r} at epoch "
        f"{epoch_of(data)} (last heartbeat {data.get('last_heartbeat')}). To take it "
        f"anyway, accepting that the other host's unseen writes must be reconciled "
        f"by hand:\n"
        f"    db-lease.py force-take {dataset} --i-accept-divergence"
    )


def _peer_sighting(data: Lease, host: str) -> str:
    """What the peer was last seen DOING, named after the field that saw it.

    A fork reaches here through EITHER peer field, and this refusal said "was
    last seen still holding it" for both. On the ``peer_released_by`` path
    ``peer_holder`` is None, so the operator was told ``None`` was still holding
    the dataset -- while the record names the actual actor one field over
    (agent-review MEDIUM on hstack#1773). The two sightings mean different
    things to whoever has to reconcile this, so they are worded differently.

    A peer store naming THIS host at an epoch this host handed away is the
    handed epoch minted a second time (round 42), so it is said as that.
    """
    chain = peer_chain_phrase(data, host)
    if chain is not None:
        return chain
    holder = data.get("peer_holder")
    if isinstance(holder, str) and holder:
        return f"the peer {holder!r} was last seen still holding it"
    released = data.get("peer_released_by")
    if isinstance(released, str) and released:
        return f"the peer {released!r} was last seen having RELEASED it"
    return "the peer's chain was last seen with no actor recorded"


def local_sighting(data: Lease, dataset: str, host: str, epoch: int) -> str:
    """What THIS host is recorded as doing -- the local half of ``_peer_sighting``.

    The fork arm said "this host holds ... at epoch N" for every forked record,
    including one this host had RELEASED (``holder`` is None): after
    ``acquire; release; observe --peer-released-by beta``, ``status`` correctly
    said neither still held it and ``acquire`` in the same breath died with
    "this host holds". The peer side already drew this line one function up;
    the local side did not (agent-review MEDIUM on hstack#1773).

    PUBLIC because a THIRD surface then said it too. ``observe`` refuses an
    ambiguous equal-epoch ``--peer-unheld`` on ``local_actor`` -- held OR
    released, correctly -- but phrased its own refusal "this host HOLDS", so a
    host that had already released was told it still held the dataset (round 29
    of the same MEDIUM). Round 23 fixed two surfaces by hand and the third grew
    the same sentence back; there is now ONE sentence for "what is this host
    recorded as doing", and ``test_every_local_sighting_is_the_shared_one`` pins
    that no surface writes a second.
    """
    if local_holds(data, host):
        return f"this host holds {dataset!r} at epoch {epoch}"
    recipient = handed_away_to(data, host)
    if recipient is not None:
        return f"this host handed {dataset!r} to {recipient!r} at epoch {epoch}"
    # Only a RELEASED chain of this host's own supports "minted and released";
    # an observe-only store (epoch 0, no `released_by`) has none (round 52).
    if not local_actor(data, host):
        return f"this host has never held {dataset!r}"
    return f"this host minted epoch {epoch} of {dataset!r} and has since RELEASED it"


def peer_chain_phrase(data: Lease, host: str) -> str | None:
    """What the peer's CHAIN shows, when a lineage-level check is what forked it.

    The actor sentences (holding / released) cannot say these: the peer may
    name THIS host, or name the right recipient on a branch that never met this
    one. One sentence per check in ``chains_disagree``, shared by ``acquire``,
    heartbeat and ``status`` so the three cannot word it differently.
    """
    if not chains_disagree(data, host):
        return None
    fork = recorded_fork(data)
    if fork is not None:
        # "Actors", not "holders who minted it": a contradictory RELEASE is
        # recorded here too, and it claims no mint (round 52).
        return (f"the peer's store was recorded naming both {fork[1][0]!r} and {fork[1][1]!r} as the "
                f"actor of epoch {fork[0]}, which cannot both be true")
    reminted = handoff_reminted(data, host)
    if reminted is not None:
        return f"the peer's store names {reminted[1]!r} as that epoch's actor, so it was minted twice"
    clash = unexplained_lineage_clash(data)
    if clash is not None:
        return (f"the peer's lineage records a different mint of epoch {clash}, so the two chains "
                f"are independent branches")
    return (f"the peer is at epoch {peer_epoch_of(data)} with no lineage recording this host's "
            f"handoff, so its chain cannot be shown to descend from it")


def stale_refusal(data: Lease, dataset: str, host: str) -> str:
    """Stale and forked demand different acts, so the refusal says which this is.

    "You are a REPLICA, re-sync" is simply wrong for a fork: when the peer was
    seen HOLDING the dataset at or behind this host's own epoch, both copies
    accepted writes and no re-sync can pick the real branch — the same
    two-causes split `report_divergence` makes for `status` (round 4 of
    hstack#1773).

    And "re-sync" ALONE is unsafe even where it is the right act. The peer may
    have advanced by a FORCED TAKEOVER, which by design never saw this host's
    later writes; `taken_from` and `divergence_possible` record that, but they
    live in the TAKER's local store and no observation transports them, so this
    host cannot distinguish the two causes. Since one of them makes re-syncing a
    silent discard of writes only this host holds, the refusal names the export
    as a precondition in BOTH cases -- the invariant docs/fleet-data-sync.md
    states as "no host discards writes it holds without first exporting them"
    (agent-review HIGH on hstack#1773).
    """
    epoch, peer_epoch = epoch_of(data), peer_epoch_of(data)
    # ONE PREDICATE DECIDES WHAT THIS RECORD IS. This arm re-derived "fork" from
    # a bare epoch comparison while `is_forked` was answering the same question
    # with a richer rule, so once that predicate learned about released chains
    # whose peer is AHEAD the two surfaces disagreed about one record: `status`
    # reported DIVERGED and `acquire` died with "this host is a REPLICA"
    # (agent-review MEDIUM on hstack#1773). A second copy of a decision is a
    # second answer waiting to differ.
    if is_forked(data, host):
        return (
            f"{local_sighting(data, dataset, host, epoch)}, and {_peer_sighting(data, host)} at epoch "
            f"{peer_epoch}. The sequence forked while the two could not see each other, so "
            f"neither copy is authoritative and only a human can say which branch is real. "
            f"See docs/fleet-data-sync.md."
        )
    return (
        f"this host's lease on {dataset!r} is at epoch {epoch} but the peer was "
        f"last seen at epoch {peer_epoch}. The dataset moved while this host was "
        f"away, so this host is a REPLICA. EXPORT this host's unreplicated writes "
        f"BEFORE re-syncing: re-syncing overwrites them, and this host cannot tell "
        f"from its own record whether the peer advanced by a handoff it took part "
        f"in or by a forced takeover that never saw those writes -- the marker for "
        f"that lives in the TAKER's record and no observation carries it here. "
        f"See docs/fleet-data-sync.md."
    )


def refuse_if_diverged(data: Lease | None, dataset: str, host: str) -> None:
    """Exit 8 with the fork/stale explanation when this record reads DIVERGED.

    The ONE guard every path that mints or writes under an existing lease calls
    -- `acquire`, `revert` and, through `require_holder`, heartbeat, release and
    handoff. `revert` had none, so it minted epoch 5 over a detected lineage
    fork, said "no divergence is possible", and printed a token its own
    heartbeat then refused (agent-review HIGH on hstack#1773, round 45).
    `force-take` is the deliberate override and the only mint that skips it;
    `test_every_mint_but_force_take_refuses_a_DIVERGED_record` pins that.
    """
    if data is not None and (is_stale_primary(data, host) or is_forked(data, host)):
        die(stale_refusal(data, dataset, host), EXIT_STALE_EPOCH)


def require_holder(data: Lease | None, dataset: str, host: str, token: str | None) -> Lease:
    if data is None or data.get("holder") is None:
        die(f"no lease is held for dataset {dataset!r}.", EXIT_NOT_ACTIVE)
    # A DETECTED FORK MUST BLOCK EVERY HOLDER PATH, not just status. This
    # checked only `is_stale_primary` — the peer-is-AHEAD case — so once
    # fork detection started reporting DIVERGED, that host could still
    # heartbeat, release and hand off using its perfectly valid token. A
    # divergence that is visible but not enforced is a report, not a guard
    # (round 2 of hstack#1773).
    refuse_if_diverged(data, dataset, host)
    if data.get("holder") != host:
        die(refusal(data, dataset, "not the holder:"), EXIT_CONFLICT)
    # AN OMITTED TOKEN IS NOT A VALID TOKEN. This validated only when `--token`
    # was PASSED, and heartbeat, release and handoff all declare it optional — so
    # omitting it skipped the check completely and any unrelated or stale process
    # on the holder's machine could release or hand off an active writer's lease
    # (round 1 of hstack#1773). The token exists to distinguish the process that
    # took the lease from every other process on the same host; a check that is
    # skipped by not supplying the credential is not a check.
    expected = data.get("token")
    if isinstance(expected, str) and expected:
        if token is None:
            die(
                f"the lease on {dataset!r} carries a holder token, so --token is required: "
                f"being on the holding HOST is not the same as being the holding PROCESS. "
                f"It was printed as DB_LEASE_TOKEN when the lease was acquired.",
                EXIT_BAD_TOKEN,
            )
        if token != expected:
            die(
                f"token does not match the lease on {dataset!r}; only the holder may do this.",
                EXIT_BAD_TOKEN,
            )
    return data
