#!/usr/bin/env python3
"""READING a lease file, and refusing one whose shape cannot be trusted.

Split out of ``db_lease_state`` -- which had reached exactly 400 lines, and the
fleet standard is UNDER 400 for a new production file, so 400 already violates
it (agent-review MEDIUM on hstack#1773). The seam is the one the module already
had, and it is the same one ``db_lease_predicates`` was split along: that module
owns the QUESTIONS asked of a lease, ``db_lease_state`` owns WRITING one and the
vocabulary both share, and this owns the boundary where an untrusted file
becomes a ``Lease`` every other module may assume the shape of.

The dependency runs ONE WAY, which is what makes this seam clean: everything
here imports from ``db_lease_state`` and nothing there calls back. Splitting the
validators alone would not have had that property -- ``read_lease`` is their
only caller, so it comes with them.

Every refusal here is loud and names the file. A lease that cannot be trusted
must never be read as "there is no lease": that reading let ``acquire`` replace
an active lease with a fresh epoch-1 one, which is the failure ``read_lease``'s
own docstring records.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

# The consumer symlinks this next to its siblings, and a symlinked script has
# its LINK directory on sys.path -- not the directory the file really lives in.
# Resolve first, exactly as db-lease.py does, or the import below looks in the
# wrong place.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from db_lease_actors import _require_lineage  # noqa: E402
from db_lease_state import (  # noqa: E402
    EPOCH_MAX,
    EXIT_CONFLICT,
    HOST_ID_RE,
    PEER_OBSERVATION_FIELDS,
    Lease,
    die,
    is_epoch,
    is_usable_seconds,
)


def read_lease(path: Path) -> Lease | None:
    """The lease, or None only when there genuinely is not one.

    A catch-all `except OSError` treated a permission or I/O failure exactly like
    a missing file. If an active lease is unreadable while its directory stays
    writable, `acquire` then saw "no lease", replaced it with a fresh epoch-1
    lease, and handed this host a writer role the peer still believes it has
    (round 1 of hstack#1773). Absence is a fact; unreadability is an unanswered
    question, and this module's whole contract is that an unanswered question
    fails closed.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        die(
            f"{path} exists but could not be read ({exc}); refusing to treat an unreadable "
            f"lease as an absent one. Fix the permissions or remove the file deliberately.",
            EXIT_CONFLICT,
        )
    try:
        data = json.loads(raw)
    except ValueError as exc:
        # The cause, like the adjacent OSError path: the line and column are
        # what an operator repairs the file with.
        die(f"{path} is not valid JSON ({exc}); repair or remove it deliberately.", EXIT_CONFLICT)
    if not isinstance(data, dict):
        die(f"{path} does not contain a lease object.", EXIT_CONFLICT)
    _require_lease_shape(data, path)
    return data


def _require_epoch(data: Lease, path: Path) -> None:
    """CHECKED EVEN WHEN NOBODY HOLDS IT: a released lease still carries the
    sequence. Returning early for one accepted a missing `epoch`, read as 0, so
    the next `acquire` minted epoch 1 and reused a number the peer may already
    have used -- the fork the epoch exists to make detectable (round 2).
    """
    epoch = data.get("epoch")
    if not is_epoch(epoch):
        die(
            f"{path} has epoch={epoch!r}, which is not a whole number of generations (0..{EPOCH_MAX}). The epoch "
            f"is how a returning host discovers it was superseded, so a lease that has lost it "
            f"cannot be reasoned about. Repair or remove it deliberately.",
            EXIT_CONFLICT,
        )


def _require_observation_is_whole(data: Lease, path: Path) -> None:
    """An observation is ONE FACT in several fields, so it arrives whole or not
    at all.

    Split from ``_require_generation_counts`` at the fleet's 30-executable-line
    cap, along the seam that function already describes: everything above it
    checks ONE field's value, and this checks that the fields belong together.

    BOTH DIRECTIONS, and over the whole observation rather than one pair. The
    check ran one way only: `peer_holder` without `peer_epoch` died, while
    `peer_epoch` without `peer_holder` passed -- so deleting the NAME from a
    record that had seen a live peer left an epoch nobody was attached to,
    `known_holder` reported no holder, and `acquire` minted the next epoch
    beside a live writer (agent-review HIGH, round 10). `peer_released_by`
    belongs to the same fact and was checked by neither direction.

    Absent TOGETHER is "nothing was ever observed", and stays legal.
    """
    named = [f for f in ("peer_holder", "peer_released_by") if f in data]
    if named and "peer_epoch" not in data:
        die(
            f"{path} records {named[0]}={data.get(named[0])!r} with no peer_epoch. "
            f"An observation is ONE FACT in several fields, and reading a missing epoch as "
            f"0 puts it behind every real epoch -- which is how a live peer becomes an "
            f"expired one and a second writer is admitted. Repair or remove the lease "
            f"deliberately.",
            EXIT_CONFLICT,
        )
    if "peer_epoch" in data and not named:
        die(
            f"{path} records peer_epoch={data.get('peer_epoch')!r} with neither peer_holder "
            f"nor peer_released_by. That is an epoch attached to nobody: `known_holder` finds "
            f"no peer to report, so this host reads the dataset as unheld and mints the next "
            f"epoch beside whoever that observation was about. Repair or remove the lease "
            f"deliberately.",
            EXIT_CONFLICT,
        )


def _require_generation_counts(data: Lease, path: Path) -> None:
    """THE SAME RULE FOR EVERY FIELD A DECISION PREDICATE READS: these fed
    `as_int(..., 0)`, so a corrupt value became 0 and a detected divergence or
    force-take exemption failed OPEN (round 4).
    """
    for field in ("peer_epoch", "taken_from_epoch"):
        if field not in data:
            continue
        count = data.get(field)
        if not is_epoch(count):
            die(
                f"{path} has {field}={count!r}, which is not a whole number of generations (0..{EPOCH_MAX}). "
                f"Reading it as 0 is how a detected divergence fails open, so it is refused. "
                f"Repair or remove the lease deliberately.",
                EXIT_CONFLICT,
            )
    # ...and only AFTER the per-field checks. A malformed `taken_from_epoch`
    # on a record that also lacks `peer_epoch` is BOTH true, and the sharper
    # statement is the one that names the field it can see is wrong: asking
    # the pairing question first replaced a precise diagnosis with a vaguer
    # one, which an existing test caught.
    # The pairing rule moved WITH the code it explains, to
    # ``_require_observation_is_whole``, which ``_require_lease_shape`` calls
    # right after this.


def _require_observation_counts(data: Lease, path: Path) -> None:
    """The counters that REPLACED the two timestamps get the same rule.

    `observe_seq` and `observe_seq_at_mint` decide whether anything has been
    observed since a record was minted -- the question `revert` and
    `_minted_knowing` used to ask of two wall clocks. A field read through
    `as_int(..., 0)` turns a malformed value into 0, and 0 is exactly "nothing
    observed", so a corrupt count would hand out the same false answer the
    clocks did (agent-review on hstack#1773). Refused rather than defaulted, for
    the reason the block below refuses a bad timestamp.

    A count is a WHOLE number and never negative: it is incremented from zero by
    one command, so any other shape means the file was written by something that
    is not this tool.
    """
    for field in ("observe_seq", "observe_seq_at_mint"):
        if field not in data:
            continue
        count = data.get(field)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            die(
                f"{path} has {field}={count!r}, which is not a usable observation count. "
                f"Reading it as 0 is how an observed peer looks unobserved, which is the "
                f"answer that lets a second writer start. Repair or remove the lease "
                f"deliberately.",
                EXIT_CONFLICT,
            )


def _require_timestamps(data: Lease, path: Path) -> None:
    """THE TIMESTAMPS GET THE SAME RULE, and fail open exactly as `peer_epoch` did.

    `as_float(..., 0.0)` turns a malformed value into 0.0, and
    `_revert_evidence_refusal` compares `last_sync_at <= acquired_at` -- so an
    absent `acquired_at` made any real `last_sync_at` look like fresh contact
    and `revert` was allowed after the peer had accepted the handoff: two
    writers (round 5). `NaN` is refused explicitly because every comparison
    against it is False, which reads as "not stale" wherever it is asked.
    """
    for field in ("acquired_at", "last_heartbeat", "last_sync_at", "ttl_seconds"):
        if field not in data:
            continue
        stamp = data.get(field)
        # `is_usable_seconds`, shared with `new_lease`: an int past the float range
        # crashed `math.isfinite` here after `new_lease` wrote it (round 40).
        if not is_usable_seconds(stamp):
            shown = f"{stamp!r}"[:40] + ("..." if len(f"{stamp!r}") > 40 else "")
            die(
                f"{path} has {field}={shown}, which is not a usable number of seconds. Reading "
                f"it as 0 is how an unobserved peer looks like a contacted one, so it is refused. "
                f"Repair or remove the lease deliberately.",
                EXIT_CONFLICT,
            )


def _require_host_fields(data: Lease, path: Path) -> None:
    """Host ids are compared against holders and echoed to shell callers."""
    # `released_by` and `peer_released_by` join the list for the reason the list
    # exists: `is_forked` compares `peer_released_by` against this host id, so a
    # hand-edited value decides whether writes are refused. Both are host ids and
    # both are read by a decision path, so both are validated here rather than at
    # each reader (agent-review HIGH on hstack#1773).
    #
    # AND `holder` -- the field this list is NAMED after -- was the one host id
    # it never checked. Every OTHER actor field was validated, so a hand-edited
    # `holder: "bad name"` read back clean, and `force-take` copied it into
    # `taken_from` and exited 0 with a fresh DB_LEASE_TOKEN; the very next
    # `status`/`heartbeat`/`acquire` then died on `taken_from`, which IS
    # validated, and the dataset stayed unusable until a human deleted the file.
    # Succeeding on a record the next read refuses is the same shape already
    # blocked for `ttl_seconds < 1` (agent-review HIGH, round 30). `None` is
    # still skipped, so a RELEASED lease is untouched.
    for field in (
        "holder",
        "peer_holder",
        "handed_from",
        "taken_from",
        "released_by",
        "peer_released_by",
    ):
        name = data.get(field)
        if name is not None and (not isinstance(name, str) or not HOST_ID_RE.fullmatch(name)):
            die(
                f"{path} records {field}={name!r}, which is not a usable host id. It is compared "
                f"against holders and reported to callers that evaluate this tool's shell "
                f"output, so it is refused rather than passed on.",
                EXIT_CONFLICT,
            )


# Absent, each is READ AS A DEFAULT by a predicate that then answers from a
# value the file never carried: `acquired_at` -> 0.0 makes any `last_sync_at`
# look like contact SINCE the handoff and `revert` mints a second writer;
# `last_heartbeat` -> 0.0 reports a live holder as expired; `ttl_seconds` ->
# the default expires the lease on a schedule nobody chose. The last two were
# rejected only when MALFORMED, so the fabricated answer was reachable by
# DELETING a field (agent-review MEDIUM on hstack#1773).
_HOLDER_REQUIRED_NUMBERS = ("acquired_at", "last_heartbeat", "ttl_seconds")


def _require_named_holders_have_a_real_epoch(data: Lease, path: Path) -> None:
    """Epochs start at 1, so nobody can hold 0.

    `next_epoch` of an empty store is 1 and every mint goes through it, so a
    record naming a holder at epoch 0 was hand-written or corrupted. It is
    refused rather than reasoned about: read as a live writer it refused this
    host's own `acquire` and blocked its heartbeat, and the surface that acted
    on it could not tell "unminted" from "held" (agent-review HIGH on
    hstack#1773). The input path refuses it too; this is the half that answers
    for a record already on disk.
    """
    for name_field, epoch_field in (("holder", "epoch"), ("peer_holder", "peer_epoch"),
                                    ("released_by", "epoch"), ("peer_released_by", "peer_epoch")):
        name = data.get(name_field)
        if not isinstance(name, str) or not name:
            continue
        epoch = data.get(epoch_field)
        if is_epoch(epoch, 1):
            continue
        die(
            f"{path} names {name_field} {name!r} at {epoch_field} {epoch!r}. Epochs start at 1 "
            f"and every mint goes through `next_epoch`, so no writer produces this record. "
            f"Read as an actor on that epoch it refuses this host's own acquire and stops its "
            f"heartbeat. Repair or remove the lease deliberately.",
            EXIT_CONFLICT,
        )


def _require_holder_fields(data: Lease, path: Path) -> None:
    """What a lease must carry once it names somebody as the writer."""
    if data.get("holder") is None:
        # CONSISTENTLY unheld: every writer sets `holder` and `token` together
        # and clears both, so no holder plus a live token means the record was
        # EDITED, not released. Returning early on `holder` alone let one
        # deleted field turn a held lease into an apparently free one -- the
        # token stopped being enforced and a second host could acquire beside a
        # holder still running (HIGH, round 7).
        if data.get("token") is not None:
            die(f"{path} has no holder but still carries a token, which no release writes: a released lease clears both. This record was edited rather than released, and reading it as free would let a second writer in beside a holder that may still be running. Repair or remove it deliberately.", EXIT_CONFLICT)
        return
    for field in _HOLDER_REQUIRED_NUMBERS:
        if field not in data:
            die(
                f"{path} names a holder but carries no {field!r}. It is read as a default when "
                f"absent, which makes every decision that reads it answer from a number this "
                f"lease never recorded. Repair or remove the lease deliberately.",
                EXIT_CONFLICT,
            )
    for field, kind in (("holder", str), ("epoch", int), ("token", str)):
        value = data.get(field)
        if not isinstance(value, kind) or isinstance(value, bool) or (kind is str and not value):
            die(
                f"{path} names a holder but its {field!r} field is {value!r}, which cannot be "
                f"enforced. Repair or remove the lease deliberately rather than writing through "
                f"a lease this host cannot check.",
                EXIT_CONFLICT,
            )


def _require_mint_snapshot(data: Lease, path: Path) -> None:
    """The peer observation a record was minted with, if it carries one.

    `_minted_knowing` compares each field of this snapshot to the record's
    LIVE peer observation, so a value of the wrong type compares unequal and
    silently withdraws the continuation exemption -- the record then reads as
    contested and every write path refuses a lease nobody contested, which is
    the defect this snapshot was added to FIX. A mint that cannot be compared
    is refused rather than guessed at.

    Absent is fine: records minted before this rule do not carry it, and
    `_minted_knowing` fails closed on them by design.
    """
    if "peer_at_mint" not in data:
        return
    snapshot = data.get("peer_at_mint")
    if not isinstance(snapshot, dict) or set(snapshot) != set(PEER_OBSERVATION_FIELDS):
        die(
            f"{path} has peer_at_mint={snapshot!r}, which is not the peer observation this "
            f"record was minted with. It must be an object carrying exactly "
            f"{list(PEER_OBSERVATION_FIELDS)}, because each field is compared to the live "
            f"observation to decide whether anything has been observed since the mint.",
            EXIT_CONFLICT,
        )
    # The snapshot mirrors the LIVE fields, so it carries their types: the
    # holder and releaser are names, `peer_epoch` is a number. `bool` is
    # excluded because it is an int subclass and would compare equal to 0 or 1.
    for field, value in snapshot.items():
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            die(
                f"{path} has peer_at_mint[{field!r}]={value!r}, which is neither a name, a "
                f"number, nor null. A value that cannot compare equal to the live field "
                f"silently withdraws the continuation exemption and makes an uncontested "
                f"lease read as contested.",
                EXIT_CONFLICT,
            )


def _require_peer_mint_evidence(data: Lease, path: Path) -> None:
    """What decides the continuation exemption: this store's divergence marker, and the peer's mint snapshot."""
    marker = data.get("divergence_possible")
    if marker is not None and not isinstance(marker, bool):
        die(f"{path} has divergence_possible={marker!r}, not true/false; it decides whether this store forwards "
            f"continuation evidence, so it is refused rather than guessed. Repair or remove it.", EXIT_CONFLICT)
    present = [field for field in ("peer_minted_over_epoch", "peer_minted_over_released_by") if field in data]
    if not present:
        return
    over, releaser = data.get("peer_minted_over_epoch"), data.get("peer_minted_over_released_by")
    peer_epoch = data.get("peer_epoch")
    ceiling = peer_epoch if is_epoch(peer_epoch) else 0
    if len(present) != 2 or isinstance(over, bool) or not isinstance(over, int) or not 1 <= over < ceiling:
        die(f"{path} has peer_minted_over_epoch={over!r} for peer_epoch={peer_epoch!r}; a mint snapshot "
            f"is an epoch at or above 1 and below the observed peer epoch. Repair or remove it.", EXIT_CONFLICT)
    if not isinstance(releaser, str) or not HOST_ID_RE.fullmatch(releaser):
        die(f"{path} has peer_minted_over_released_by={releaser!r}, not a usable host id.", EXIT_CONFLICT)


def _require_lease_shape(data: Lease, path: Path) -> None:
    """A lease naming a holder must carry what makes it enforceable.

    Every JSON object was accepted, so a lease whose `token` was missing made
    `_require_holder` skip token enforcement -- the hole the token exists to
    close, reachable by editing one field out (round 2). Order is deliberate:
    the rules EVERY lease must pass come first, so a released lease is
    validated as fully as a held one.
    """
    _require_epoch(data, path)
    _require_generation_counts(data, path)
    _require_observation_is_whole(data, path)
    _require_timestamps(data, path)
    _require_observation_counts(data, path)
    _require_mint_snapshot(data, path)
    _require_peer_mint_evidence(data, path)
    _require_lineage(data, path)
    _require_host_fields(data, path)
    _require_named_holders_have_a_real_epoch(data, path)
    _require_holder_fields(data, path)
