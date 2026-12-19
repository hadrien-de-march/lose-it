#!/usr/bin/env python3
"""Recording what the peer's store said when the two machines were last in contact.

Split out of ``db-lease.py`` when that file reached 402 lines against a cap that
is UNDER 400, and because ``cmd_observe`` alone was over the 30-line function cap
(agent-review MEDIUM on hstack#1773). It is the one command that takes evidence
from OUTSIDE this host, which is why it is also the one with a refusal path of
its own: an observation that cannot be told apart from its opposite is not a
weaker observation, it is an ambiguous one.

A carrier like the rest, so its packaged mirror is held to the same identity.
"""

from __future__ import annotations

import argparse
import copy
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_actors import (  # noqa: E402
    foreign_holder,
    handed_away_to,
    parse_lineage,
    peer_actor,
    peer_minted_over_local_release,
)
from db_lease_authz import (  # noqa: E402
    local_sighting,
    observation_is_a_fork,
    observation_refusal,
)
from db_lease_lock import Lock  # noqa: E402
from db_lease_predicates import (  # noqa: E402
    epoch_of,
    is_forked,
    is_stale_primary,
    local_actor,
    peer_epoch_of,
)
from db_lease_report import report_divergence  # noqa: E402
from db_lease_shape import read_lease  # noqa: E402
from db_lease_state import (  # noqa: E402
    EPOCH_MAX,
    EXIT_NO_HOST_ID,
    EXIT_STALE_EPOCH,
    HOST_ID_RE,
    LEASE_VERSION,
    PEER_MINT_FIELDS,
    Lease,
    as_int,
    die,
    is_epoch,
    lease_path,
    lineage_of,
    observe_seq,
    read_host_id,
    write_lease,
)


def _refuse_unusable_observe_args(args: argparse.Namespace) -> None:
    """Argument shapes no store may be written from. Extracted from ``cmd_observe``
    for the 30-line cap, and it reads better here: these are refusals about the
    COMMAND, while everything left in the caller is about the RECORD."""
    if not is_epoch(args.peer_epoch):
        die(f"--peer-epoch {args.peer_epoch} is not an epoch (0..{EPOCH_MAX}); nothing was recorded.",
            EXIT_NO_HOST_ID)
    if args.peer_holder is not None and not HOST_ID_RE.fullmatch(args.peer_holder):
        die(f"--peer-holder {args.peer_holder!r} is not a usable host id.", EXIT_NO_HOST_ID)
    _refuse_an_actor_on_epoch_zero(args)
    _refuse_unusable_mint_evidence(args)
    _refuse_unusable_lineage(args)
    if args.peer_released_by is None:
        return
    if args.peer_holder is not None:
        die(
            "--peer-released-by describes a peer store that holds NOTHING, so it cannot "
            "be combined with --peer-holder. Pass --peer-unheld with it.",
            EXIT_NO_HOST_ID,
        )
    if not HOST_ID_RE.fullmatch(args.peer_released_by):
        die(
            f"--peer-released-by {args.peer_released_by!r} is not a usable host id.",
            EXIT_NO_HOST_ID,
        )


def _refuse_an_actor_on_epoch_zero(args: argparse.Namespace) -> None:
    """ANY NAMED ACTOR, not only a holder, at epoch 0: releasing it is as impossible
    as holding it, and a `--peer-released-by` there was recorded, read as a fork,
    and stopped a valid heartbeat (round 41). Split out at the 30-line cap (round 52)."""
    named = args.peer_holder if args.peer_holder is not None else args.peer_released_by
    if named is not None and args.peer_epoch < 1:
        die(
            f"{named!r} at --peer-epoch {args.peer_epoch} names an actor on an epoch that was "
            f"never minted: epochs start at 1, so no peer store can report a holder or a "
            f"releaser at 0. Recording it would refuse this host's own acquire and stop its "
            f"heartbeat on evidence that cannot exist. First news of an unminted dataset is "
            f"a nameless `--peer-unheld`.",
            EXIT_NO_HOST_ID,
        )


def _refuse_unusable_mint_evidence(args: argparse.Namespace) -> None:
    """The peer's mint snapshot arrives WHOLE, and describes an epoch it minted past.

    Both values are read off ONE record -- the peer store's ``peer_at_mint``,
    printed by its ``status --format shell`` -- so one without the other is a
    transcription error, not a weaker claim. And a mint over epoch N produces an
    epoch above N, so a snapshot at or past ``--peer-epoch`` cannot be the one
    that epoch was minted with.
    """
    over, releaser = args.peer_minted_over_epoch, args.peer_minted_over_released_by
    if over is None and releaser is None:
        return
    if over is None or releaser is None:
        die("--peer-minted-over-epoch and --peer-minted-over-released-by are one fact, the "
            "peer store's `peer_at_mint`; pass both or neither.", EXIT_NO_HOST_ID)
    if not HOST_ID_RE.fullmatch(releaser):
        die(f"--peer-minted-over-released-by {releaser!r} is not a usable host id.", EXIT_NO_HOST_ID)
    if not is_epoch(over, 1) or over >= args.peer_epoch:
        die(f"--peer-minted-over-epoch {over} cannot be what --peer-epoch {args.peer_epoch} was "
            f"minted over: a mint over epoch N produces an epoch above N, and epochs start at 1.",
            EXIT_NO_HOST_ID)


def _refuse_unusable_lineage(args: argparse.Namespace) -> None:
    """``--peer-lineage`` is the peer's ``DB_LEASE_LINEAGE``, verbatim, or absent.

    It cannot name an epoch past ``--peer-epoch``: a store's lineage ends at the
    epoch it is at, so a later one belongs to some other record.
    """
    if args.peer_lineage is None:
        return
    parsed = parse_lineage(args.peer_lineage)
    if parsed is None or max(int(epoch) for epoch in parsed) > args.peer_epoch:
        die(f"--peer-lineage {args.peer_lineage[:60]!r} is not the peer store's DB_LEASE_LINEAGE at "
            f"--peer-epoch {args.peer_epoch}: expected `<epoch>:<16-hex mint id>` pairs, comma-"
            f"separated, each epoch named once and none past the peer epoch.", EXIT_NO_HOST_ID)


def _releaser_contradicts_record(data: Lease, args: argparse.Namespace) -> str | None:
    """A same-epoch release naming someone other than the recorded actor: a fork, never applied.

    Within one epoch only its holder releases it. After "beta holds 1",
    "released by gamma at 1" replaced beta and `force-take` wrote
    `taken_from=gamma` -- the export marker on the wrong host (round 51).
    """
    if not args.peer_unheld or args.peer_released_by is None or "peer_epoch" not in data:
        return None
    recorded = peer_actor(data)
    if args.peer_epoch != peer_epoch_of(data) or recorded is None or recorded == args.peer_released_by:
        return None
    return (
        f"epoch {args.peer_epoch} is recorded with {recorded!r} as its actor, and this observation "
        f"says {args.peer_released_by!r} released it. Within one epoch only its holder releases it, "
        f"so the two contradict each other; re-read the peer store, or use "
        f"`force-take --i-accept-divergence` if the sequence has forked."
    )


def _unheld_needs_releaser(
    data: Lease, args: argparse.Namespace, host: str
) -> str | None:
    """Why a `--peer-unheld` observation cannot be recorded without a releaser.

    REFUSED rather than warned, and refused only in the one case where the
    missing field changes an answer: this host is the LAST ACTOR on the local
    chain -- holding it, or having released it -- and the peer store reports the
    SAME epoch. There, "the peer holds nothing at epoch N" has two readings that
    demand opposite acts -- the peer released the epoch this host was handed
    (ordinary), or the peer minted epoch N independently and the sequence has
    forked (writes must stop). `release` records `released_by` precisely so the
    observation can tell them apart, so an observation that omits it is not a
    weaker observation, it is an ambiguous one, and recording it would resolve
    the ambiguity silently in the direction that keeps writing.

    Every other shape is untouched: a peer BEHIND is older news this host has
    already superseded, a peer AHEAD is `is_stale_primary`, and a host that
    never acted on this chain at all has nothing to fork against.

    The refusal opens with `local_sighting`, the SHARED sentence `acquire` and
    `status` use, rather than a fourth hand-written "this host HOLDS": the
    condition is `local_actor`, so a host that RELEASED reaches here too and was
    being told it still held the dataset (agent-review MEDIUM, round 29).
    """
    if not args.peer_unheld or args.peer_released_by is not None:
        return None
    # ``local_actor``, not ``holder == host``: a RELEASED chain is still this
    # host's, and missing it let a nameless equal-epoch release erase a detected
    # fork (agent-review HIGH on hstack#1773). A HANDED-AWAY epoch is this host's
    # mint too (round 54): nameless, it recorded exit 0 and `acquire` minted over
    # the recipient.
    ours = local_actor(data, host) or handed_away_to(data, host) is not None
    if not ours or args.peer_epoch != epoch_of(data):
        return None
    return (
        f"{local_sighting(data, args.dataset, host, args.peer_epoch)}, and the peer store "
        f"reports the same epoch holding nothing. That is either the peer releasing this "
        f"epoch or the peer having minted it independently -- a fork -- and only the "
        f"releasing host id separates them. Re-run with "
        f"`--peer-released-by <host>` read from the peer store's `released_by` field; if "
        f"that field is absent the peer never held this epoch, which IS the fork, and "
        f"`force-take --i-accept-divergence` is the deliberate override."
    )


def cmd_observe(args: argparse.Namespace) -> int:
    """Record what the peer reported when the two were last in contact.

    The only input by which a host can learn the dataset moved on without it. The
    sync agent calls this on every successful contact; recording a peer epoch that
    is AHEAD is what turns this host's own lease into a refusal. `--peer-unheld`
    records the OTHER thing contact can establish — the peer's store holds
    nothing — which is the evidence `revert` demands, since only a seen-empty
    peer proves a handoff was never taken.
    """

    _refuse_unusable_observe_args(args)
    path = lease_path(args.dataset)
    host = read_host_id()
    with Lock(path):
        data = read_lease(path) or {"version": LEASE_VERSION, "dataset": args.dataset, "epoch": 0}
        # THE PEER EPOCH ONLY EVER GOES FORWARD. Assigning it unconditionally let
        # an out-of-order observation move it BACKWARD: a host at epoch 1 observes
        # 5 and correctly becomes DIVERGED, then a late-delivered observation of
        # epoch 1 arrives and it becomes PRIMARY again, re-enabling writes into a
        # database the peer has moved past (round 1 of hstack#1773). An epoch is a
        # monotonic counter, so a lower reading is stale by definition — it is
        # older news, never a correction.
        refusal_why = observation_refusal(data, args.peer_epoch, args.peer_holder) or _releaser_contradicts_record(
            data, args)
        if refusal_why is not None:
            return _record_refused_observation(path, data, args, host, refusal_why)
        missing = _unheld_needs_releaser(data, args, host) or _would_clear_a_fork(data, args, host)
        if missing is not None:
            print(f"db-lease: REFUSED an observation of {args.dataset}: {missing} "
                  f"Nothing was changed.", file=sys.stderr)
            return EXIT_STALE_EPOCH
        _apply_observation(data, args, host)
        write_lease(path, data)
    seen = "holding nothing" if args.peer_holder is None else f"peer {args.peer_holder}"
    print(f"db-lease: recorded {seen} at epoch {args.peer_epoch} for {args.dataset}")
    # THE EXIT CODE IS THE STATE THE RECORD IS NOW IN, as `status` would report
    # it. A recorded observation that leaves the dataset DIVERGED exited 0 with
    # only "recorded peer beta", so a sync agent gating on the code carried on
    # over a fork it had just been told about (agent-review MEDIUM on
    # hstack#1773, round 39). Same message and code as `status`.
    if _diverged(data, host):
        return report_divergence(args.dataset, data, host)
    return 0


def _record_refused_observation(
    path: Path, data: Lease, args: argparse.Namespace, host: str, refusal_why: str
) -> int:
    """An observation `observation_refusal` refused: recorded only if it is a fork.

    Split from ``cmd_observe`` at the fleet's 30-executable-line cap when round
    39 gave that function a divergence exit of its own; everything here is the
    refused half, which never reaches the success path.
    """
    # A FORK IS EVIDENCE: it was dropped like "older news", and the next heartbeat
    # succeeded over a detected split-brain. The run still stops; the record now
    # carries what was seen, so `is_forked` reports DIVERGED afterwards.
    released_by_other = _releaser_contradicts_record(data, args) is not None
    if released_by_other or observation_is_a_fork(data, args.peer_epoch, args.peer_holder, host):
        # THE FORK ITSELF, not only the takeover warning (round 49): the next
        # observation overwrites the peer fields, and with them the only trace
        # of the second actor. `recorded_fork` is carried by no mint and every
        # mint but force-take refuses a forked record, so only force-take clears it.
        claimed = args.peer_released_by if released_by_other else args.peer_holder
        data["recorded_fork"] = {"epoch": args.peer_epoch, "holders": sorted({str(peer_actor(data)), str(claimed)})}
        # Never replace the known peer holder -- with THIS host (rounds 2/50) or
        # with a contradictory releaser (round 51): force-take must name it.
        if not released_by_other and args.peer_holder != host:
            _apply_observation(data, args, host)
        data["divergence_possible"] = True
        write_lease(path, data)
        what = ("The fork was recorded; the contradictory release itself was NOT applied, so the "
                "recorded holder is unchanged" if released_by_other else "The observation was written")
        print(f"db-lease: RECORDED a fork on {args.dataset}: {refusal_why} {what}, and this dataset "
              f"is now DIVERGED.", file=sys.stderr)
        return EXIT_STALE_EPOCH
    print(f"db-lease: IGNORED an observation of {args.dataset}: {refusal_why} "
          f"Nothing was changed.", file=sys.stderr)
    return EXIT_STALE_EPOCH


def record_verified_continuation(data: Lease, host: str) -> None:
    """Pin the peer MINT that took over this host's release, once it is proven.

    The mint snapshot (``peer_minted_over_*``) describes the peer's CURRENT
    record, so the peer's next mint replaces it -- a handoff back included -- and
    the proof that the chains met was lost: alpha released 1, beta took 2 over
    it, beta handed 3 back, and alpha read DIVERGED on an uncontested history
    (agent-review HIGH on hstack#1773, round 47). While the snapshot is still
    current AND the peer's lineage names the mint it describes, that mint is
    recorded here; ``continuation_verified`` then asks the peer's LATER lineage
    whether it still descends from it. No lineage, nothing recorded: fail closed.
    """
    peer_epoch = as_int(data.get("peer_epoch"), -1)
    peer_mint = lineage_of(data, "peer_lineage").get(str(peer_epoch))
    if peer_mint is not None and peer_minted_over_local_release(data, host):
        data["verified_continuation"] = {
            "released_epoch": as_int(data.get("epoch"), -1), "peer_epoch": peer_epoch, "peer_mint": peer_mint,
        }


def _diverged(data: Lease, host: str) -> bool:
    return is_forked(data, host) or is_stale_primary(data, host)


def _would_clear_a_fork(data: Lease, args: argparse.Namespace, host: str) -> str | None:
    """Why this observation may not be recorded because it would UN-DETECT a fork.

    A FORK, ONCE DETECTED, CLEARS ONLY THROUGH ``force-take``. Each round found
    another observation SHAPE that walked a DIVERGED record back (round 36), so
    the rule is asked of the OUTCOME: apply the observation to a copy and refuse
    if a DIVERGED record would stop being DIVERGED -- or a FORKED one stop being
    forked. A record never forked is untouched; an uncontested release records.
    """
    if not _diverged(data, host):
        return None
    after = copy.deepcopy(data)
    _apply_observation(after, args, host)
    # FORKED STAYS FORKED, not merely DIVERGED (round 55): a fork re-read as a
    # stale primary is still DIVERGED, so it passed -- and the operator was told
    # "you are a REPLICA, re-sync" over two unreconciled branches.
    unforked = is_forked(data, host) and not is_forked(after, host)
    if _diverged(after, host) and not unforked:
        return None
    return (
        f"the record already reads DIVERGED, and recording this observation would make it "
        f"read as undiverged without anything having been reconciled. A detected fork is "
        f"cleared only by `force-take --i-accept-divergence`, which records who was displaced."
    )


def _apply_observation(data: Lease, args: argparse.Namespace, host: str) -> None:
    """Fold the observation into the record, in place.

    AN OMITTED OPTIONAL FIELD IS "NOT OBSERVED", NOT "OBSERVED ABSENT". Writing
    all three unconditionally meant that repeating an equal-epoch
    ``--peer-unheld`` without ``--peer-released-by`` ERASED a releaser already
    recorded: ``foreign_peer`` then returned None and a known fork silently
    restored PRIMARY write access (agent-review HIGH, round 10).

    ``peer_holder`` is different and is always written: one of ``--peer-holder``
    / ``--peer-unheld`` is required, so a None there is the POSITIVE fact "the
    peer's store was seen holding nothing".

    A HIGHER epoch is newer news and replaces the whole observation, stale
    releaser included; the SAME epoch may only ADD to it.

    A SAME-EPOCH RELEASE WAS RELEASED BY THE HOLDER ALREADY RECORDED. Within
    one epoch a holder releases and nothing else, so "the peer holds nothing at
    epoch N" after "beta holds epoch N" names beta as the releaser even when
    the observation omits it. Dropping the name erased a detected fork's other
    party: ``foreign_peer`` returned None and heartbeat was re-authorised
    (agent-review HIGH on hstack#1773, round 36).
    """
    known = peer_epoch_of(data) if "peer_epoch" in data else None
    releaser = args.peer_released_by
    if releaser is None and args.peer_holder is None and args.peer_epoch == known:
        releaser = foreign_holder(data, host)
    newer = known is None or args.peer_epoch > known
    data["peer_epoch"] = args.peer_epoch
    data["peer_holder"] = args.peer_holder
    if releaser is not None or newer:
        data["peer_released_by"] = releaser
    # The mint snapshot follows the SAME rule as the releaser: it belongs to the
    # peer's epoch, so a newer epoch replaces it -- dropping a stale one -- and
    # the same epoch may only add it.
    if newer or args.peer_minted_over_epoch is not None:
        minted_over = (args.peer_minted_over_epoch, args.peer_minted_over_released_by)
        for field, value in zip(PEER_MINT_FIELDS, minted_over, strict=True):
            if value is None:
                data.pop(field, None)
            else:
                data[field] = value
    # The peer's lineage, by the same rule: it describes the peer's CURRENT record.
    if args.peer_lineage is not None:
        data["peer_lineage"] = parse_lineage(args.peer_lineage)
    elif newer:
        data.pop("peer_lineage", None)
    data["last_sync_at"] = time.time()
    # The MONOTONIC half of the same fact. `last_sync_at` stays because it is
    # what a human reads; the counter is what the decisions read, because it
    # cannot move backwards and no clock change can reorder it.
    data["observe_seq"] = observe_seq(data) + 1
    record_verified_continuation(data, host)
