#!/usr/bin/env python3
"""WHO acted on a chain: the four actor fields, behind one helper each.

Split out of ``db_lease_predicates`` when round 21 took it past the fleet
400-line limit for new production files, along the seam that module already
drew in prose. ``db_lease_predicates`` answers what STATE a record is in --
expired, forked, stale, whose displacement a force-take would be. This answers
the question those all rest on: which host does this chain belong to, and is it
still HOLDING it or has it released?

That question was got wrong once per side. ``release`` writes ``holder: None``
and ``released_by: <host>``, so a chain a host wrote and then released still
belongs to it; asking only ``holder == host`` said it belonged to nobody. Round
8 fixed the PEER side and round 12 the LOCAL side, each alone, because one half
asked "who holds it?" while the other asked "who last acted on it?". Both are
legitimate questions and they have SEPARATE helpers here -- held-or-released
(``foreign_peer`` / ``local_actor``) and still-holding (``foreign_holder`` /
``local_holds``) -- so that a caller must say which one it means.

``test_no_carrier_grows_a_NEW_raw_read_of_an_actor_field`` pins the class by
COUNT: a raw read of one of these four fields anywhere else is a new place to
ask this question without asking these helpers, which is the defect the pair
kept re-acquiring.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# The consumer symlinks this next to its siblings, and a symlinked script has
# its LINK directory on sys.path -- not the directory the file really lives in.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_state import (  # noqa: E402
    EPOCH_DIGITS,
    EXIT_CONFLICT,
    HOST_ID_RE,
    Lease,
    as_int,
    die,
    is_epoch,
    lineage_of,
)


def _foreign_name(value: object, host: str) -> str | None:
    """A usable host id naming SOMEONE ELSE, or None."""
    if not isinstance(value, str) or not value or value == host:
        return None
    return value

def foreign_holder(data: Lease | None, host: str) -> str | None:
    """The peer that currently HOLDS the dataset, or None.

    The held half of `foreign_peer`: who is WRITING now, which is what a
    report of the live writer needs. It is NOT an answer to whether the two
    chains met -- a never-met peer holding a later epoch has seen this host's
    released writes no more than one that has since released, and `is_forked`
    no longer asks it that (agent-review MEDIUM on hstack#1773).
    """
    if data is None:
        return None
    return _foreign_name(data.get("peer_holder"), host)

def foreign_peer(data: Lease | None, host: str) -> str | None:
    """The peer this store knows about, held or released, or None.

    Public because `force-take` needs the same answer `is_forked` does: which
    OTHER host this record is about. Asking it twice in two places is how the
    two drifted apart once already.
    """
    if data is None:
        return None
    return foreign_holder(data, host) or _foreign_name(data.get("peer_released_by"), host)


def peer_actor(data: Lease | None) -> str | None:
    """Whoever the peer's store names -- holder, else releaser -- THIS host included.

    ``handoff_reminted`` needs it: at an epoch this host handed away, a peer
    naming THIS host is the strongest evidence of a second mint, and the
    host-filtered ``foreign_peer`` would read it as nobody.
    """
    if data is None:
        return None
    holder, releaser = data.get("peer_holder"), data.get("peer_released_by")
    actor = holder if isinstance(holder, str) and holder else releaser
    return actor if isinstance(actor, str) and actor else None


def local_holds(data: Lease | None, host: str) -> bool:
    """Whether THIS host still HOLDS the dataset, as opposed to having released it.

    The local mirror of ``foreign_holder``, and the same split as
    ``local_actor`` vs ``foreign_peer``: those two answer "is this chain
    THIS host's, held or released", which is the wrong question for any
    surface that must tell a live writer from a finished one. The report had
    to ask it and there was no helper, so it read the field directly --
    exactly the growth ``test_no_carrier_grows_a_NEW_raw_read_of_an_actor_field``
    exists to catch, and the guard caught it.
    """
    if data is None:
        return False
    return data.get("holder") == host

def local_actor(data: Lease | None, host: str) -> bool:
    """Whether THIS host is the last actor on the local chain -- holding it, or
    having released it.

    The exact mirror of ``foreign_peer``, and it exists for the same reason that
    one does. ``release`` writes ``holder: None`` and ``released_by: <host>``, so
    a chain this host wrote and then released still belongs to this host; asking
    only ``holder == host`` said it belonged to nobody. Round 8 fixed that
    asymmetry on the PEER side, where an observed release stopped being invisible.
    The LOCAL side kept it, and the hole is symmetric: two never-met hosts each
    acquire, write and release epoch 1, then observe each other's released
    records, and both report UNHELD -- so ``acquire`` advances two unreconciled
    branches instead of surfacing DIVERGED (agent-review HIGH on hstack#1773).

    Both sides now read "held OR released" through one helper each, which is
    what ``test_both_chains_are_read_the_same_way`` pins by COUNT so the pair
    cannot drift apart again -- they already had, twice, in opposite directions.
    """
    if data is None:
        return False
    if _foreign_name(data.get("holder"), host) is not None:
        return False
    if data.get("holder") == host:
        return True
    return data.get("holder") is None and data.get("released_by") == host


def peer_minted_over_local_release(data: Lease | None, host: str) -> bool:
    """Whether the peer's CURRENT epoch was minted over THIS host's release.

    The one continuation a RELEASED local chain can have with a peer ahead of
    it, and the one nothing recorded here could show. ``_minted_knowing`` asks
    whether THIS host minted with the peer's state in hand; after a release it
    is the PEER that mints next, so the evidence lives in the peer's store --
    its ``peer_at_mint`` -- and only an observation can carry it across. Without
    it, ``release`` -> peer acquires -> observe read DIVERGED on a dataset
    nobody contested, and the release path could never recover except through
    ``force-take``, which stamps a divergence that never happened (agent-review
    HIGH on hstack#1773, round 37).

    The peer's CURRENT observation of this host would not do: a never-met peer
    that minted on its own and only LATER saw this release records the same
    ``peer_epoch``. What separates the two is when the release was seen
    relative to the mint, which is what the snapshot records. So this demands
    exactly that snapshot: the release BY THIS HOST at THIS record's epoch, and
    a peer now past it.
    """
    if data is None or not local_actor(data, host) or local_holds(data, host):
        return False
    over_epoch = data.get("peer_minted_over_epoch")
    if isinstance(over_epoch, bool) or not isinstance(over_epoch, int):
        return False
    released_here = data.get("peer_minted_over_released_by") == host
    over_this_epoch = over_epoch == as_int(data.get("epoch"), -1)
    peer_is_past_it = as_int(data.get("peer_epoch"), -1) > over_epoch
    return released_here and over_this_epoch and peer_is_past_it


def handoff_reminted(data: Lease | None, host: str) -> tuple[str, str] | None:
    """``(recipient, actor)`` when an epoch THIS host handed away was minted again.

    A handed-away record says "this host minted epoch E for the recipient". The
    only record at E in the peer's store that agrees with it names that
    recipient; one naming anybody else -- this host above all -- is a second,
    independent mint of E. Two hosts that each acquired and wrote epoch 1 and
    then each handed epoch 2 to the other read each other as REPLICA with exit
    0, because ``is_forked`` asked only about chains this host still holds or
    released (agent-review HIGH on hstack#1773, round 42). A nameless sighting
    at E says nothing about who minted it and stays out of this.
    """
    recipient = handed_away_to(data, host)
    if data is None or recipient is None or as_int(data.get("peer_epoch"), -1) != as_int(data.get("epoch"), -1):
        return None
    actor = peer_actor(data)
    if actor is None or actor == recipient:
        return None
    return recipient, actor


def handed_away_to(data: Lease | None, host: str) -> str | None:
    """The recipient, when this record is THIS host's handoff of its epoch; else None."""
    if data is None or data.get("handed_from") != host:
        return None
    return _foreign_name(data.get("holder"), host)


# LINEAGE (round 43): epoch -> the `mint_id` of the mint this chain descends
# from, stamped by `carry_forward` and transported by `observe --peer-lineage`.
# It is what every earlier round was approximating from epochs and actor
# names -- "did these two chains meet?" -- asked of the one fact that answers
# it: two stores that record DIFFERENT mints of any common epoch wrote
# independent branches (agent-review HIGH on hstack#1773, round 43: alpha
# handed epoch 2 to beta while a never-met beta, at epoch 2 of its own, handed
# epoch 3 to alpha, and both read healthy).
# The epoch half is derived from `EPOCH_DIGITS`, and `parse_lineage` still asks
# `is_epoch`: the encoding cannot accept an epoch the domain does not (round 46).
_EPOCH_KEY = rf"[1-9][0-9]{{0,{EPOCH_DIGITS - 1}}}"
_MINT_ID = r"[0-9a-f]{16}"
_LINEAGE_PAIR = rf"{_EPOCH_KEY}:{_MINT_ID}"
LINEAGE_RE = re.compile(rf"^{_LINEAGE_PAIR}(,{_LINEAGE_PAIR})*$")


def format_lineage(lineage: dict[str, str]) -> str:
    """The transport form, ``1:<mint>,2:<mint>``, in epoch order."""
    return ",".join(f"{epoch}:{lineage[epoch]}" for epoch in sorted(lineage, key=int))


def parse_lineage(text: str) -> dict[str, str] | None:
    """The inverse of ``format_lineage``, or None if ``text`` is not one."""
    if not LINEAGE_RE.fullmatch(text):
        return None
    pairs = [item.split(":", 1) for item in text.split(",")]
    parsed = {epoch: mint for epoch, mint in pairs}
    in_domain = all(is_epoch(int(epoch), 1) for epoch in parsed)
    return parsed if in_domain and len(parsed) == len(pairs) else None


def is_lineage(value: object) -> bool:
    """A stored lineage: a non-empty dict of epoch keys (1..EPOCH_MAX) to 16-hex mint ids.

    Checked field by field, BEFORE anything formats or sorts it: the old
    round-trip through ``format_lineage`` sorted the keys with ``int`` first, so
    a key like ``"oops"`` raised ValueError instead of the exit-3 refusal
    naming the file (agent-review MEDIUM on hstack#1773, round 48).
    """
    if not isinstance(value, dict) or not value:
        return False
    return all(
        isinstance(epoch, str) and re.fullmatch(_EPOCH_KEY, epoch) is not None and is_epoch(int(epoch), 1)
        and isinstance(mint, str) and re.fullmatch(_MINT_ID, mint) is not None
        for epoch, mint in value.items()
    )


def _require_lineage(data: Lease, path: Path) -> None:
    """Called by ``_require_lease_shape``: a lineage that cannot be compared is refused.

    ``lineage``, ``peer_lineage`` and ``mint_id`` decide whether two chains
    met, so one that is not a lineage would read as "nothing known" -- the
    fail-open reading -- and is refused instead.
    """
    for field in ("lineage", "peer_lineage"):
        value = data.get(field)
        if field in data and not is_lineage(value):
            die(f"{path} has {field}={str(value)[:60]!r}, which is not a lineage (epoch -> 16-hex "
                f"mint id). Repair or remove it deliberately.", EXIT_CONFLICT)
    mint = data.get("mint_id")
    if "mint_id" in data and not (isinstance(mint, str) and re.fullmatch(_MINT_ID, mint)):
        die(f"{path} has mint_id={mint!r}, which is not a 16-hex mint id. Repair or remove it.", EXIT_CONFLICT)
    fork = data.get("recorded_fork")
    if "recorded_fork" in data and not (
        isinstance(fork, dict) and set(fork) == {"epoch", "holders"} and is_epoch(fork["epoch"], 1)
        and isinstance(fork["holders"], list) and len(fork["holders"]) == 2
        and all(isinstance(name, str) and HOST_ID_RE.fullmatch(name) for name in fork["holders"])
    ):
        die(f"{path} has recorded_fork={str(fork)[:80]!r}, which is not a recorded fork (an epoch "
            f"and the two host ids seen holding it). Repair or remove it.", EXIT_CONFLICT)
    pinned = data.get("verified_continuation")
    if "verified_continuation" in data and not (
        isinstance(pinned, dict) and set(pinned) == {"released_epoch", "peer_epoch", "peer_mint"}
        and is_epoch(pinned["released_epoch"], 1) and is_epoch(pinned["peer_epoch"], 1)
        and pinned["peer_epoch"] > pinned["released_epoch"]
        and isinstance(pinned["peer_mint"], str) and re.fullmatch(_MINT_ID, pinned["peer_mint"])
    ):
        die(f"{path} has verified_continuation={str(pinned)[:80]!r}, which is not a recorded continuation "
            f"(released_epoch < peer_epoch, both epochs, and a 16-hex peer_mint). Repair or remove it.",
            EXIT_CONFLICT)


def continuation_verified(data: Lease | None, host: str) -> bool:
    """This RELEASED chain's recorded continuation is still an ancestor of the peer's chain.

    Bound three ways, so it proves nothing it was not recorded for: to this
    record's epoch (a later mint here moves past it), to the peer mint that
    took the release over (a never-met chain has another mint id there), and to
    a peer that is at or past that mint.
    """
    if data is None or not local_actor(data, host) or local_holds(data, host):
        return False
    pinned = data.get("verified_continuation")
    if not isinstance(pinned, dict):
        return False
    over_here = pinned.get("released_epoch") == as_int(data.get("epoch"), -1)
    mint_epoch = pinned.get("peer_epoch")
    descends = lineage_of(data, "peer_lineage").get(str(mint_epoch)) == pinned.get("peer_mint")
    return over_here and descends and as_int(data.get("peer_epoch"), -1) >= as_int(mint_epoch, -1)


def lineage_conflicts(data: Lease | None) -> list[int]:
    """EVERY epoch this store and the peer record different mints of, ascending."""
    own, peer = lineage_of(data, "lineage"), lineage_of(data, "peer_lineage")
    return sorted(int(epoch) for epoch in own.keys() & peer.keys() if own[epoch] != peer[epoch])


def handoff_unconfirmed(data: Lease | None, host: str) -> bool:
    """A peer AHEAD of an epoch this host handed away, with no lineage showing it took it.

    Being further on is not descending: a never-met peer is also ahead. The
    handoff is confirmed only by the peer's lineage recording THIS handoff's
    mint of the handed epoch; with that absent, the handoff back is not
    accepted as a continuation.
    """
    if data is None or handed_away_to(data, host) is None:
        return False
    epoch = as_int(data.get("epoch"), -1)
    if as_int(data.get("peer_epoch"), -1) <= epoch:
        return False
    mine = lineage_of(data, "lineage").get(str(epoch))
    return mine is None or lineage_of(data, "peer_lineage").get(str(epoch)) != mine


def chains_disagree(data: Lease | None, host: str) -> bool:
    """The lineage-level fork checks ``is_forked`` asks before any actor rule.

    A lineage clash that a recorded force-take accounts for is not reported
    again: `taken_from` and `taken_from_epoch` say this host displaced that
    chain deliberately, which is what `divergence_possible` already marks.
    """
    if recorded_fork(data) is not None:
        return True
    if handoff_reminted(data, host) is not None or handoff_unconfirmed(data, host):
        return True
    return unexplained_lineage_clash(data) is not None


def recorded_fork(data: Lease | None) -> tuple[int, list[str]] | None:
    """``(epoch, [holder, holder])`` when ``observe`` recorded two holders of one epoch.

    Asked FIRST and independently of every actor rule: the observation that
    follows can overwrite the peer fields, so this is the fork's only durable
    trace. Cleared by nothing but ``force-take`` (see ``_record_refused_observation``).
    """
    fork = (data or {}).get("recorded_fork")
    if not isinstance(fork, dict):
        return None
    return int(fork["epoch"]), [str(name) for name in fork["holders"]]


def unexplained_lineage_clash(data: Lease | None) -> int | None:
    """The lowest conflicting epoch a recorded force-take does NOT account for, or None.

    Filtered epoch by epoch. Asking only whether the LOWEST clash was covered
    let one force-take through epoch 1 excuse independent mints of epochs 2 and
    3 made long after it -- alpha force-took beta's epoch 1, handed epoch 3 to
    beta, and a beta that had independently reached epoch 3 read as healthy
    (agent-review HIGH on hstack#1773, round 44). A force-take accepts the
    divergence it displaced, not every divergence that follows it.
    """
    if data is None:
        return None
    taken_through = as_int(data.get("taken_from_epoch"), -1) if "taken_from" in data else 0
    unexplained = [epoch for epoch in lineage_conflicts(data) if epoch > taken_through]
    return unexplained[0] if unexplained else None


def release_minted_over(data: Lease | None) -> tuple[int, str] | None:
    """The peer RELEASE this record's current epoch was minted over, or None.

    Read from ``peer_at_mint``, which ``carry_forward`` stamps on every mint,
    and only when that snapshot is a release: nobody holding, a named releaser.
    A mint over a peer still HOLDING was a force-take, which is evidence of the
    opposite of a continuation, and a mint with no observation proves nothing.
    This is what a host FORWARDS to its peer's ``observe
    --peer-minted-over-epoch/--peer-minted-over-released-by``.

    NEVER FROM A STORE CARRYING A FORCED-TAKE MARKER. The snapshot's SHAPE
    cannot tell a continuation from an accepted divergence: a never-met host
    that observes the other's release, reads DIVERGED and then force-takes
    stamps the same release-shaped snapshot an ordinary acquire does -- and
    forwarding it cleared the fork on the displaced host, which read REPLICA
    exit 0 over its unreplicated writes (agent-review HIGH on hstack#1773,
    round 38). `taken_from` (written by every displacing force-take, even with
    no name) and `divergence_possible` are carried across every later mint, so
    this stays silent for as long as the divergence is unreconciled.
    """
    if data is None or "taken_from" in data or data.get("divergence_possible") is True:
        return None
    snapshot = data.get("peer_at_mint")
    if not isinstance(snapshot, dict) or snapshot["peer_holder"] is not None:
        return None
    releaser, epoch = snapshot["peer_released_by"], snapshot["peer_epoch"]
    if not isinstance(releaser, str) or isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        return None
    return epoch, releaser
