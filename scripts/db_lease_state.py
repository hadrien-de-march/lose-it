"""The lease FILE: what it holds, who may read it, and what its fields mean.

Split from ``db-lease.py`` so the state model can be read without the CLI around
it — and because the two answer different questions. This module knows what a
lease IS; the command module knows what an operator is allowed to do to one.

Both files are synced together into consumer repos, and this one is imported as a
sibling, so they must stay in the same directory.

THE ONE FIELD THAT IS NOT OBVIOUS is ``peer_epoch``. The lease file is LOCAL to
each host: there is no shared store, deliberately, because anything shared would
need the very link this model exists to work without. A host therefore cannot
discover on its own that the dataset moved on while it slept. It learns that from
an ``observe`` the first moment the two are in contact, and from then on its own
lease reads as stale. Without that comparison the epoch would be decoration —
faithfully recorded on every transfer and never once consulted.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
from pathlib import Path
from typing import NoReturn
from urllib.parse import quote, unquote

from db_lease_refusal import refuse

EXIT_CONFLICT = 3
EXIT_NOT_ACTIVE = 4
EXIT_BAD_TOKEN = 5
EXIT_NO_HOST_ID = 7
# This host's lease is behind the peer's: it was primary once and the dataset moved
# on. Distinct from EXIT_CONFLICT so a caller can tell "someone else holds it" from
# "you are a replica that has not noticed yet" — the second needs a re-sync, not a
# retry.
EXIT_STALE_EPOCH = 8
# Expired but still not free. Its own code because this is the refusal operators
# will meet most often, and the one they must not read as a corrupt lease file.
EXIT_NEEDS_FORCE = 9

DEFAULT_TTL_SECONDS = 15 * 60
LOCK_TIMEOUT_SECONDS = 10
LEASE_VERSION = 1

HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
DATASET_RE = re.compile(r"^[a-z0-9][a-z0-9_/-]{0,127}$")
# One path COMPONENT, not one path: 255 bytes is the limit on APFS, ext4, XFS and
# every filesystem this tool is run on. `lease_path` enforces it against the
# PERCENT-ENCODED name, which is the string that actually reaches the filesystem.
NAME_MAX_BYTES = 255
# Every file written BESIDE a lease file, as a suffix of its name. `lease_path`
# measures the longest, so the names it accepts fit with all of them.
SIDECAR_SUFFIXES = (".lock", ".tmp")

HOST_ID_FILE_ENV = "HSTACK_HOST_ID_FILE"
DEFAULT_HOST_ID_FILE = "~/.hstack/host-id"
LEASE_DIR_ENV = "HSTACK_DB_LEASE_DIR"
DEFAULT_LEASE_DIR = "~/.hstack/db-leases"

Lease = dict[str, object]

# THE EPOCH DOMAIN, ONE DEFINITION: 0..EPOCH_MAX, 0 meaning "never minted", asked
# via `is_epoch` by `observe`, the mint funnel, the validators and the lineage
# encoding. Mint accepted what the lineage refused, so an epoch past nine digits
# was written and then unreadable (agent-review HIGH on hstack#1773, round 46).
EPOCH_MAX = 999_999_999
EPOCH_DIGITS = len(str(EPOCH_MAX))


def is_epoch(value: object, minimum: int = 0) -> bool:
    """Whether ``value`` is an epoch in ``minimum..EPOCH_MAX`` (bool is not an int here)."""
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= EPOCH_MAX


def die(message: str, code: int) -> NoReturn:
    refuse(message, code)  # prints unless this THREAD quieted it; see db_lease_refusal (#1774)


def as_int(value: object, default: int = 0) -> int:
    """A lease field read from JSON is ``object``; coerce without pretending."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_float(value: object, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def read_host_id(env: dict[str, str] | None = None) -> str:
    """This machine's declared identity — never its hostname.

    Mirrors ``hstack.host_duty.read_host_id`` rather than importing it: this script
    is synced into consumer repos that do not install the hstack package. The rules
    are duplicated, not the code, and they are three lines.
    """

    environ = os.environ if env is None else env
    raw = environ.get(HOST_ID_FILE_ENV)
    if raw is not None and not raw.strip():
        die(f"{HOST_ID_FILE_ENV} is set but empty; point it at a file or unset it.", EXIT_NO_HOST_ID)
    path = Path(raw or DEFAULT_HOST_ID_FILE).expanduser()
    try:
        host_id = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        die(f"cannot read this host's id from {path} ({exc}); write it there first.", EXIT_NO_HOST_ID)
    if not HOST_ID_RE.fullmatch(host_id):
        die(f"{path} does not hold a usable host id (read {host_id!r}).", EXIT_NO_HOST_ID)
    return host_id


def lease_root(env: dict[str, str] | None = None) -> Path:
    environ = os.environ if env is None else env
    configured = environ.get(LEASE_DIR_ENV)
    # UNSET AND SET-TO-EMPTY ARE DIFFERENT ANSWERS. `environ.get(...) or DEFAULT`
    # collapsed them: a process handed an empty value fell back to the default
    # directory while a sibling handed the intended one locked a DIFFERENT file,
    # so both could hold the same dataset — the identical failure the relative-path
    # refusal below already exists to prevent (round 5 of hstack#1773). An empty
    # value is a misconfiguration, not a request for the default.
    if configured is not None and not configured.strip():
        die(
            f"{LEASE_DIR_ENV} is set to {configured!r}. An empty value is not a request for the "
            f"default directory: a process reading it would fall back to {DEFAULT_LEASE_DIR} "
            f"while one reading the intended directory locks a different file, and both would "
            f"hold the same dataset. Unset it to accept the default, or set it to an absolute path.",
            EXIT_CONFLICT,
        )
    root = Path(configured if configured is not None else DEFAULT_LEASE_DIR).expanduser()
    if not root.is_absolute():
        # A relative dir resolves against each caller's cwd, so a backend and a
        # sync agent launched from different directories would lock DIFFERENT
        # files and both "hold" one dataset (round 4 of hstack#1773).
        die(
            f"{LEASE_DIR_ENV}={environ.get(LEASE_DIR_ENV)!r} is a relative path, which every "
            f"process would resolve against its own working directory — two processes could then "
            f"hold two different lease files for one dataset. Set it to an absolute path.",
            EXIT_CONFLICT,
        )
    # A PATH THAT EXISTS AND IS NOT A DIRECTORY IS A MISCONFIGURATION, NOT AN
    # EMPTY STORE. `cmd_list` asked `root.is_dir()` and returned 0 on False,
    # which is the right answer for a root that does not exist yet -- nothing has
    # been leased -- and the WRONG one for a root pointing at a regular file:
    # `list` exited successfully with no output and no diagnostic while every
    # write path was about to fail, so the surface an operator checks FIRST
    # reported healthy (agent-review MEDIUM on hstack#1773). Refused here rather
    # than in `list`, because every caller resolves the root through this
    # function and a check in one command leaves the others reading a file as a
    # directory. Non-existence is deliberately still fine: `acquire` creates it.
    # `exists()` FOLLOWS the link, so a DANGLING symlink answers False and the
    # store read as "absent, and acquire will create it" -- `list` exited 0 on
    # an empty store while `acquire` went on to crash in `Lock` at
    # `self.path.parent.mkdir` with an uncaught traceback (agent-review MEDIUM
    # on hstack#1773). `is_symlink()` answers about the LINK, which is the thing
    # that is actually there.
    if (root.exists() or root.is_symlink()) and not root.is_dir():
        die(
            f"{LEASE_DIR_ENV} resolves to {root}, which exists but is not a directory "
            f"(it is a {'symlink to a non-directory' if root.is_symlink() else 'file'}). "
            f"Lease files live as {root}/<dataset>.json, so no dataset can be held or read "
            f"here. Point {LEASE_DIR_ENV} at a directory, or remove that path.",
            EXIT_CONFLICT,
        )
    return root


def lease_path(dataset: str, env: dict[str, str] | None = None) -> Path:
    """One dataset, one file, and no two datasets sharing one.

    `dataset.replace('/', '__')` was NOT reversible: `a/b` and `a__b` are both
    valid names under `DATASET_RE` and both encoded to `a__b.json`, so either
    dataset could inspect, release or replace the other's lease — a single-writer
    guarantee silently applied to the wrong dataset (round 1 of hstack#1773).

    Percent-encoding is reversible by construction, so the collision cannot be
    reintroduced by choosing a different separator that some future name also
    contains. `safe=""` is deliberate: `/` MUST be encoded, since it is the one
    character in `DATASET_RE` that would otherwise create a directory.
    """
    if not DATASET_RE.fullmatch(dataset):
        die(f"dataset {dataset!r} must be lowercase letters, digits, '_', '-' and '/'.", EXIT_CONFLICT)
    name = f"{quote(dataset, safe='')}.json"
    # ACCEPTING A NAME THIS CANNOT REPRESENT IS THE SAME BUG ONE LEVEL DOWN.
    # `DATASET_RE` admits 128 characters, and percent-encoding expands `/` to
    # three bytes, so `a` followed by 63 `/b` pairs is a VALID dataset whose
    # encoded file name is 253 bytes. Without this check `acquire` reached the
    # filesystem and died with a bare ENAMETOOLONG naming a path the caller never
    # typed (round 5 of hstack#1773). The limit belongs where the encoding is.
    #
    # THE LONGEST NAME THIS DATASET PUTS ON DISK, not the lease file alone.
    # `Lock` and `write_lease` each add a sidecar to that name, so a dataset
    # whose `.json` fit with a byte to spare still crashed `acquire` with a
    # bare ENAMETOOLONG on its `.json.lock` (agent-review HIGH on hstack#1773,
    # round 39). The sidecars are named in ONE tuple and measured here, so a
    # new sidecar cannot reopen the gap.
    longest = len(name.encode("utf-8")) + max(len(s.encode("utf-8")) for s in SIDECAR_SUFFIXES)
    if longest > NAME_MAX_BYTES:
        die(
            f"dataset {dataset!r} needs a {longest}-byte file name (its lease file plus the "
            f"longest sidecar, {max(SIDECAR_SUFFIXES, key=len)!r}), past the {NAME_MAX_BYTES}-byte "
            f"limit one path component may occupy. Every '/' encodes to three bytes so that it "
            f"cannot create a directory; shorten the dataset name.",
            EXIT_CONFLICT,
        )
    return lease_root(env) / name


def sidecar(path: Path, suffix: str) -> Path:
    """The lock or temp file beside a lease -- only ever one `lease_path` measured."""
    if suffix not in SIDECAR_SUFFIXES:
        raise ValueError(f"{suffix!r} is not a sidecar lease_path measures ({SIDECAR_SUFFIXES})")
    return path.with_suffix(path.suffix + suffix)


def dataset_of_path(path: Path) -> str:
    """The inverse of `lease_path`, for `list`. Reversible because the encoding is."""
    return unquote(path.stem)


def write_lease(path: Path, data: Lease) -> None:
    """Atomic replace, so a concurrent reader never sees a half-written lease."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = sidecar(path, ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def is_usable_seconds(value: object) -> bool:
    """A finite, non-negative number of seconds that converts to a float.

    The ONE definition shared by the writer (`new_lease`) and the reader
    (`_require_timestamps`). `math.isfinite` raises OverflowError on an int
    past the float range rather than answering, so the conversion is asked
    here first and an unrepresentable value is simply not usable.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        as_seconds = float(value)
    except OverflowError:
        return False
    return math.isfinite(as_seconds) and as_seconds >= 0


def new_lease(dataset: str, host: str, epoch: int, ttl: int, now: float) -> Lease:
    # AT THE FUNNEL, with the code the READER would give the result.
    # `acquire --ttl-seconds -1` returned success and wrote `ttl_seconds=-1`,
    # which the next read rejected as malformed -- a command that reported
    # success left the dataset unusable until the file was removed by hand
    # (agent-review HIGH on hstack#1773). Five call sites mint leases and only
    # two come from the CLI, so the check sits where they all pass. Zero is
    # refused too: a lease expiring the instant it is written is unusable.
    # And through the SAME predicate the reader uses, so the two cannot disagree
    # again: an integer past the float range passed `ttl >= 1`, was written,
    # and then crashed every read with OverflowError (agent-review HIGH on
    # hstack#1773, round 40).
    if not isinstance(ttl, int) or not is_usable_seconds(ttl) or ttl < 1:
        die(
            f"a lease needs a TTL of at least one second; got {ttl!r}. Writing it would "
            f"produce a lease this tool refuses to read back, so the dataset would be "
            f"unusable until the file was removed by hand.",
            EXIT_CONFLICT,
        )
    # Every mint passes here BEFORE anything is written (round 46).
    if not is_epoch(epoch, 1):
        die(
            f"minting {dataset!r} would need epoch {epoch!r}, outside 1..{EPOCH_MAX}. Nothing was "
            f"written: a lease at that epoch could not be read back. The epoch sequence is "
            f"exhausted for this dataset; retire it and start a new dataset name.",
            EXIT_CONFLICT,
        )
    return {
        "version": LEASE_VERSION,
        "dataset": dataset,
        "holder": host,
        "epoch": epoch,
        "acquired_at": now,
        "last_heartbeat": now,
        "ttl_seconds": ttl,
        "token": secrets.token_hex(16),
        # PUBLIC, unlike the token: names THIS mint of this epoch in `lineage`.
        "mint_id": secrets.token_hex(8),
    }


# THE PEER OBSERVATION IS ONE FACT IN SEVERAL FIELDS, and this tuple is the one
# place that says which. Every round of this PR that added a field to it added a
# way to lose it: round 4 dropped `taken_from` on a mint, and round 8 added
# `peer_released_by` without adding it HERE, so every mint since has silently
# erased the identity that separates a released epoch from one this store never
# minted (agent-review HIGH, round 10 -- confirmed by driving `acquire`,
# `handoff`, `observe`, `revert` and reading the file back: the field was set and
# then gone). Adding a field to the observation without adding it here is the
# recurring defect, so the group is named and the readers below take it from
# here rather than each spelling their own list.
PEER_OBSERVATION_FIELDS = ("peer_holder", "peer_epoch", "peer_released_by")

# WHAT THE PEER'S CURRENT EPOCH WAS MINTED OVER: the release of THIS host's chain
# its own `peer_at_mint` recorded. A qualifier of the observation, not a member
# (so `_minted_knowing` does not compare it): it tells a peer that took over this
# host's release from one that never saw it (agent-review HIGH, round 37).
PEER_MINT_FIELDS = ("peer_minted_over_epoch", "peer_minted_over_released_by")


def observe_seq(data: Lease | None) -> int:
    """How many observations this store has recorded, ever.

    Monotonic by construction and written by nothing but `observe`, which is
    what makes it usable as proof that contact happened AFTER some earlier
    point. Two wall clocks cannot answer that: a clock can move backwards, and
    an operator can move it.

    Absent reads as 0, the safe direction -- a record with no count has observed
    nothing as far as any check is concerned.
    """

    value = (data or {}).get("observe_seq")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value

# What a NEW lease record must never erase: the peer observation above (the
# monotonic floor `observation_refusal` enforces) and an unreconciled forced-take
# marker. `new_lease` starts from a fresh dict, so anything absent here is lost
# on every acquire, handoff, force-take and revert.
#
# `handed_from` is still deliberately NOT carried: it authorises exactly one
# revert of exactly one handoff and must die with that record.
CARRIED_FIELDS = (
    *PEER_OBSERVATION_FIELDS,
    *PEER_MINT_FIELDS,
    "peer_lineage",
    "last_sync_at",
    "observe_seq",
    "taken_from",
    "taken_from_epoch",
    "taken_from_last_heartbeat",
    "divergence_possible",
)


def carry_forward(old: Lease | None, new: Lease) -> Lease:
    """Copy what this host already knew into a freshly minted lease record.

    And STAMP THE MINT with the observation count it was minted at. "Has
    anything been observed since this record was minted?" was asked of two wall
    clocks (`last_sync_at > acquired_at`), and a clock that moves BACKWARD
    between a pre-handoff observation and the handoff makes the stale timestamp
    look newer -- so `revert` could mint a second writer with no post-handoff
    evidence at all (agent-review HIGH on hstack#1773).

    Here rather than in `new_lease` because only this function sees the record
    being replaced, and the count belongs to the STORE rather than to any one
    record: a mint that reset it would make every earlier observation look new
    again.
    """

    for field in CARRIED_FIELDS:
        if old is not None and field in old and field not in new:
            new[field] = old[field]
    new["observe_seq_at_mint"] = observe_seq(old)
    # AND THE OBSERVATION ITSELF, not only how many there had been. The count
    # answers "has anything happened since?", which is the question `revert`
    # needs. It is the WRONG question for the continuation exemption, because a
    # later observe that repeats what this record already knew still increments
    # it -- so after "observe a peer release, then acquire", the next ordinary
    # observe of that same release made the record look contested and every
    # write path refused a lease nobody was contesting (agent-review HIGH on
    # hstack#1773). Identity is what that question is really about, so identity
    # is what is stamped.
    new["peer_at_mint"] = {field: old.get(field) if old else None
                           for field in PEER_OBSERVATION_FIELDS}
    # WHICH MINT OF EVERY EPOCH THIS CHAIN DESCENDS FROM (round 43): the peer's
    # transported lineage, this store's own on top of it, then this mint. Two
    # stores that disagree about any common epoch wrote independent branches,
    # whatever their epochs or actors now look like.
    new["lineage"] = {**lineage_of(old, "peer_lineage"), **lineage_of(old, "lineage"),
                      str(new["epoch"]): new["mint_id"]}
    return new


def lineage_of(data: Lease | None, field: str) -> dict[str, str]:
    """``lineage`` or ``peer_lineage`` as epoch -> mint id; absent reads as nothing known."""
    value = (data or {}).get(field)
    return {str(k): str(v) for k, v in value.items()} if isinstance(value, dict) else {}
