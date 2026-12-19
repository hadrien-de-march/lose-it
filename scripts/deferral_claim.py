#!/usr/bin/env python3
"""A local mutex over "who is filing the tracker for this deferral".

Split out of ``check_deferral_duplicate`` when that module passed the 400-line
cap for new files (agent-review MEDIUM on #6059). The seam is real rather than
cosmetic: that module ASKS GITHUB a question, this one arbitrates a race on the
local filesystem, and the two share nothing but the arguments.

**Why a claim exists at all.** The GitHub query is a DETECTOR, not a mutex. Two
sessions that both read the tracker list before either files an issue both see
an empty list, both conclude "safe to file", and both file — which is the
#6007/#6009 incident the whole tool exists to prevent.

**Scope, stated plainly**: a LOCAL-HOST mutex. The observed incident was two
agent sessions on the same Mac, which this settles; two sessions on different
hosts still race, and the GitHub read remains the only defence there. Detector
plus local mutex is defence in depth, NOT a distributed lock.

**One claim path per (repo, parent PR, SHA), and nothing else** — pinned by
`test_a_pickup_has_exactly_one_claim_path_and_one_publish`. Canonicalizing the
slug moves where a claim lives, so a deploy-length window exists in which two
revisions key the same pickup differently; that is no worse than the
spelling-sensitive key it replaces, and a compatibility layer bridging the two
shapes was written and REMOVED because a cross-bucket sweep can unlink a LIVE
claim — a strictly worse failure than the one duplicate issue it saves.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import secrets
import time
from pathlib import Path
from types import ModuleType

CLAIM_ROOT = Path.home() / ".hstack" / "deferral-claims"

# A claim older than this is a corpse: a session died mid-pickup and must not
# block the work forever.
# UNVALIDATED: matches pr-writer-lease's 6h TTL so the two expire alike.

# No acquirer can genuinely be init, so a claim recording this PID can never
# have a live owner -- matching ``pr_writer_lease._INIT_PID``, whose docstring
# explains why the sentinel exists: an ``owner_pid`` argument that resolves to
# it (a bug in the caller, not a real ownership) must not be handed to
# ``os.kill`` and read as "alive" for the rest of time.
_INIT_PID = 1

# ``deferral_claim`` is loaded BY PATH (``spec_from_file_location``) rather than
# imported as part of a package -- in both the repo layout and the consumer one
# it is a sibling of the daemon package, not a member of it. So it cannot say
# ``from . import``, and it loads its own sibling the same explicit way, from
# THIS file's directory rather than from ``sys.path``: a caller's ``sys.path``
# is not something this module may depend on or mutate.
def _load_sibling(name: str) -> ModuleType:
    path = Path(__file__).resolve().parent / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"hstack_{name}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}, which holds the claim-file layer")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_file_layer = _load_sibling("deferral_claim_file")
ClaimStoreError = _file_layer.ClaimStoreError
_claim_lock = _file_layer._claim_lock
_payload = _file_layer._payload
_publish = _file_layer._publish
_unlink_if_ours = _file_layer._unlink_if_ours
_expiry = _load_sibling("deferral_claim_expiry")
# Injected, not imported: see that module's docstring -- two loads would
# give the two files different ClaimStoreError classes.
_expiry.ClaimStoreError = ClaimStoreError
_expiry.process_start = _file_layer.process_start
# hstack#6745: who owns a claim (ancestor-only owner pids, owner token + heartbeat).
_owner = _load_sibling("deferral_claim_owner")
_owner.ClaimStoreError = ClaimStoreError
_owner.process_start = _file_layer.process_start
_owner.usable_timestamp = _expiry._usable_timestamp
_expiry.heartbeat_expired = _owner.heartbeat_expired
CLAIM_TTL_S = _expiry.CLAIM_TTL_S
_is_expired = _expiry._is_expired
_usable_timestamp = _expiry._usable_timestamp
_holder_is_gone = _expiry._holder_is_gone
_unlink_if_same_file = _file_layer._unlink_if_same_file
file_identity = _file_layer.file_identity
read_claim = _file_layer.read_claim



class AmbiguousClaimKeyError(ClaimStoreError):
    """The key would not be the same for two spellings of one commit."""


def claim_path(repo: str, parent_pr: int, head_sha: str) -> Path:
    """The claim file for one (repo, parent PR, Source SHA).

    Requires the FULL 40-character SHA, because an abbreviation cannot produce a
    canonical key: `abc1234` and `abc1234def567...` are the same commit — the
    tracker matcher treats them as equal — but truncating each to 12 characters
    yields DIFFERENT filenames. Two sessions spelling the same Source SHA
    differently would then take different claims, both succeed, and both file
    the duplicate this mutex exists to prevent (agent-review HIGH on #6059).

    The deferral artifact CLAUDE.md specifies always carries the full SHA, so
    demanding it here costs the caller nothing and removes the ambiguity at the
    only place that can.
    """
    canonical = head_sha.strip().lower()
    if len(canonical) != 40:
        raise AmbiguousClaimKeyError(
            f"claim keys need the FULL 40-character SHA; got {head_sha!r} "
            f"({len(canonical)} chars). An abbreviation cannot key a claim: two "
            "spellings of one commit would take two different claims and both "
            "sessions would proceed."
        )
    return CLAIM_ROOT / _repo_digest(repo) / f"pr-{parent_pr}-{canonical[:12]}.claim"


def canonical_repo(repo: str) -> str:
    """One repository's canonical slug, however the caller SPELLS it.

    GitHub slugs are case-insensitive, so `owner/repo` and `Owner/Repo` name the
    same repository — but keying on the caller's spelling verbatim gave them two
    different claims. Two concurrent sessions would each take their own, each
    see an empty tracker list, and both file the duplicate this mutex exists to
    prevent (agent-review MEDIUM on #6059). Same treatment `claim_path` already
    gives the head SHA: canonicalize, then refuse what cannot be canonicalized.
    """
    canonical = repo.strip().casefold()
    owner, _, name = canonical.partition("/")
    if not owner or not name or "/" in name:
        raise AmbiguousClaimKeyError(
            f"claim keys need a full owner/name repository slug; got {repo!r}. "
            "A bare name or an empty side cannot identify a repository, and two "
            "callers spelling it differently would take two different claims."
        )
    return canonical


def _repo_digest(repo: str) -> str:
    """The claim-directory name for one repository."""
    return hashlib.sha256(canonical_repo(repo).encode()).hexdigest()[:16]
def _describe(holder: dict[str, object]) -> str:
    when = _usable_timestamp(holder.get("claimed_at"))
    stamp = (
        time.strftime("%H:%M:%SZ", time.gmtime(when))
        if when is not None
        else "an unreadable time"
    )
    # A claim taken with ``owner_pid`` names the session it protects, not the
    # short-lived CLI invocation that published it -- report that identity
    # when it is present, since it is the one an operator can actually check.
    pid = holder.get("owner_pid", holder.get("pid"))
    # Never the owner token: it is the credential a heartbeat is proven by (hstack#6745 review).
    who = f"a token owner (pid {pid})" if _owner.OWNER_DIGEST_FIELD in holder else f"pid {pid}"
    return f"{who} on {holder.get('host')} claimed this pickup at {stamp}"


def _validate_owner_pid(owner_pid: int) -> None:
    """Refuse an ``owner_pid`` that cannot be a real, probeable, long-lived
    process. Split out of :func:`acquire` to keep it under the fleet's
    30-executable-line cap (agent-review MEDIUM on hstack#1999)."""
    if owner_pid <= 0 or owner_pid > _expiry._PID_MAX:
        # The upper bound matters as much as the lower one: ``os.kill``
        # raises ``OverflowError`` -- not ``OSError`` -- for an integer past
        # the platform's pid type, so an unbounded value would escape past a
        # caller that only catches ``ClaimStoreError`` (agent-review HIGH
        # pattern from hstack#1693, applied here before it could recur).
        raise ClaimStoreError(
            f"owner_pid must be a positive integer within the OS pid "
            f"range (1..{_expiry._PID_MAX}); got {owner_pid}"
        )
    if owner_pid == _INIT_PID:
        raise ClaimStoreError(
            f"owner_pid must not be {_INIT_PID} (init/launchd): a claim "
            "recording it can never expire by liveness, because every "
            'probe reads init as alive. Pass the LIVE session\'s PID '
            '("$$" from the long-lived shell), not a literal.'
        )
    _probe_owner_alive(owner_pid)
    # Alive is not enough: an unrelated live process would hold the claim for
    # its whole lifetime (hstack#6745).
    _owner.require_owner_is_ancestor(owner_pid)


def _probe_owner_alive(owner_pid: int) -> None:
    """Refuse an ``owner_pid`` that is not provably alive."""
    try:
        os.kill(owner_pid, 0)
    except ProcessLookupError as exc:
        raise ClaimStoreError(f"owner_pid {owner_pid} is not provably alive: {exc}") from exc
    except PermissionError:
        pass  # the process exists; this user merely cannot signal it
    except OSError as exc:
        raise ClaimStoreError(f"could not probe owner_pid {owner_pid}: {exc}") from exc


def acquire(
    repo: str,
    parent_pr: int,
    head_sha: str,
    *,
    owner_pid: int | None = None,
    owner_token: str | None = None,
    heartbeat_ttl_s: int | None = None,
) -> tuple[bool, str]:
    """Take the pickup claim, returning (won, token-or-detail).

    On success the second element is an OWNERSHIP TOKEN the caller must present
    to :func:`release`. It is not decoration: without it a stalled session that
    lost its claim to a TTL takeover could later run ``--release`` and delete
    the SUCCESSOR's live claim, freeing the key while the successor is still
    filing (agent-review HIGH on #6059).

    ``owner_pid`` names a LONG-LIVED caller distinct from whatever process
    calls this function, for the same reason ``pr_writer_lease.acquire_lease``
    exposes the identical parameter: ``check_deferral_duplicate.py`` is a
    short one-shot CLI, and a claim it takes on its OWN pid would look
    abandoned the instant that pid exits -- racing the still-working shell
    session (``$$``) the claim exists to protect. Omit it and the claim
    behaves exactly as it did before this parameter existed; supply it and an
    early reclaim (:func:`deferral_claim_expiry._owner_is_confirmed_dead`)
    is gated on THAT process's liveness instead, independent of the claim's
    age.

    ``owner_token`` (hstack#6745) keys liveness on a HEARTBEAT instead: the
    claim stays live while its owner refreshes ``<claim>.heartbeat`` within
    ``heartbeat_ttl_s`` (default 30 min), and is free once it stops; any
    ``owner_pid`` is then recorded for diagnostics only.
    """
    if owner_pid is not None:
        _validate_owner_pid(owner_pid)
    owner_fields = _owner_fields(owner_token, heartbeat_ttl_s)

    path = claim_path(repo, parent_pr, head_sha)
    canonical = canonical_repo(repo)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ClaimStoreError(f"could not create claim directory {path.parent}: {exc}") from exc

    token = secrets.token_hex(16)
    if _publish(path, canonical, parent_pr, head_sha, token, owner_pid, owner_fields):
        return True, token

    holder = read_claim(path)
    if holder is not None and not _is_expired(path, holder):
        return False, _describe(holder)

    return _take_over_expired(path, canonical, parent_pr, head_sha, token, owner_pid, owner_fields)


def _owner_fields(owner_token: str | None, heartbeat_ttl_s: int | None) -> dict[str, object] | None:
    """The claim fields a token owner adds, validated; None for a pid-only or anonymous claim."""
    if owner_token is None:
        if heartbeat_ttl_s is not None:
            raise ClaimStoreError("heartbeat_ttl_s applies only to a claim taken with an owner_token")
        return None
    ttl = _owner.DEFAULT_HEARTBEAT_TTL_S if heartbeat_ttl_s is None else heartbeat_ttl_s
    return {
        _owner.OWNER_DIGEST_FIELD: _owner.owner_digest(_owner.validate_owner_token(owner_token)),
        "owner_heartbeat_ttl_s": _owner.validate_heartbeat_ttl(ttl, "acquire"),
    }


def _take_over_expired(
    path: Path, canonical: str, parent_pr: int, head_sha: str, token: str, owner_pid: int | None,
    owner_fields: dict[str, object] | None = None,
) -> tuple[bool, str]:
    """Replace an EXPIRED claim under the claim flock; ``(won, token-or-detail)`` as :func:`acquire`."""
    # EXPIRED. Takeover is serialised by a flock, because the obvious
    # rename-then-link dance is racy: session A renames the corpse aside and
    # publishes, then session B — which decided it was expired at the same
    # moment — renames A's LIVE replacement aside and publishes too, and both
    # file trackers (agent-review HIGH on #6059 round 3). The link cannot
    # arbitrate, because B's rename happens AFTER its link already failed.
    #
    # flock is held only across the short unlink+publish, so a process dying
    # cannot strand it, and the kernel releases it on exit either way.
    try:
        with _claim_lock(path):
            # Re-read INSIDE the lock: the winner may already have replaced it.
            holder = read_claim(path)
            identity = file_identity(path)
            if holder is not None and not _is_expired(path, holder):
                return False, _describe(holder)
            # Delete EXACTLY the corpse this run judged, identified by its
            # INODE, and nothing else.
            #
            # ``path.unlink(missing_ok=True)`` deleted whatever was there. The
            # fast-path publish above takes no lock -- it does not need one, it
            # is an ``os.link`` that fails if the path exists -- so another
            # session can put a LIVE claim here between this re-read and the
            # unlink. That happens on a reachable ordering: A loses the fast
            # path to C, C releases, A re-reads and sees nothing, B publishes on
            # the fast path, A unlinks B's live claim and publishes its own.
            # Both acquires then return success and both sessions file a
            # tracker, which is the duplicate this module exists to prevent
            # (round-6 review of hstack#1693).
            #
            # With no holder there is nothing to take over, so nothing is
            # unlinked and the publish below simply loses to whoever is there --
            # which is the correct answer, not a failure.
            # Keyed on the inode rather than on a token: a payload of ``{}``
            # is a claim this store must still be able to age out, and it
            # carries no token to match, so a token-keyed guard made that corpse
            # permanent (found by the module's own suite, not by review).
            if holder is not None:
                _unlink_if_same_file(path, identity)
            if _publish(path, canonical, parent_pr, head_sha, token, owner_pid, owner_fields):
                return True, token
            holder = read_claim(path)
            return False, _describe(holder) if holder else "claim contended"
    except OSError as exc:
        raise ClaimStoreError(f"could not take over expired claim {path}: {exc}") from exc


def live_holder(repo: str, parent_pr: int, head_sha: str) -> str | None:
    """Describe the session HOLDING this pickup's claim, or None when free.

    A read-only companion to :func:`acquire`, for the caller that must REPORT
    contention rather than take the mutex — the pickup check (``deferral_pickup``)
    asks "is anyone live on this deferral?" and must never answer it by
    acquiring: a pickup session outlives the 6h TTL and cannot present the
    ownership token later, so an acquire-and-forget here would block the next
    legitimate FILING for the whole TTL.

    Shares :func:`_is_expired` with ``acquire`` deliberately: a second liveness
    rule would drift, and the TTL comparison is exactly the case a
    re-implementation gets wrong.

    A corrupt claim RAISES out of :func:`read_claim` rather than being answered
    here. It used to be reported as "another session is publishing", which is
    the answer that made a broken store look like ordinary contention for six
    hours (agent-review MEDIUM on #1693).
    """
    path = claim_path(repo, parent_pr, head_sha)
    holder = read_claim(path)
    if holder is None:
        return None
    return None if _is_expired(path, holder) else _describe(holder)


def _claim_directory_is_absent(parent: Path) -> bool:
    """True only when the claim directory GENUINELY does not exist.

    ``Path.exists()`` answers False for EVERY stat failure, so an unreadable
    claim directory was indistinguishable from one never created: ``release``
    returned success while the live claim stayed on disk, blocking producers
    for the whole TTL (agent-review MEDIUM on #1693 round 2). Only
    ``FileNotFoundError`` is absence.
    """
    try:
        parent.stat()
    except FileNotFoundError:
        return True
    except OSError as exc:
        raise ClaimStoreError(f"could not stat the claim directory {parent}: {exc}") from exc
    return False


def release(repo: str, parent_pr: int, head_sha: str, token: str) -> bool:
    """Drop a claim this caller OWNS. False when it is held by someone else.

    Checked under the same flock the takeover uses, so the read-then-unlink
    cannot straddle a takeover: without that, A could confirm ownership, lose
    the claim to B's takeover, and then unlink B's replacement.

    The releasing call need not SPELL the repository the way the acquiring one
    did: both spellings resolve to the same key, which is the whole point of
    `canonical_repo`.
    """
    path = claim_path(repo, parent_pr, head_sha)
    if _claim_directory_is_absent(path.parent):
        # Nothing was ever claimed for this key, so there is nothing to release
        # and no lock directory to open. Creating one here just to discover
        # that would leave litter behind on every no-op release.
        return True
    try:
        with _claim_lock(path):
            holder = read_claim(path)
            if holder is None:
                # The file is GONE, which is a completed release. A corrupt one
                # no longer reaches here: it raises, rather than reporting a
                # success that leaves the store broken (agent-review MEDIUM on
                # #1693).
                return True  # releasing twice is not an error
            if holder.get("token") != token:
                return False
            _unlink_if_ours(path, token)
            _owner.heartbeat_path(path).unlink(missing_ok=True)
            return True
    except OSError as exc:
        raise ClaimStoreError(f"could not release claim {path}: {exc}") from exc
