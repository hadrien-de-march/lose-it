#!/usr/bin/env python3
"""Is this pickup claim DEAD? — the one question, and the three ways to ask it.

Split out of ``deferral_claim.py`` when that file passed the fleet's 400-line
cap (round-7 review of hstack#1693). The seam is the one the recent rounds drew:
everything here decides whether a claim has stopped being held -- by its own
timestamp, by the file's mtime, or by whether its publisher is still running --
while the module that loads this one owns the claim PATH, the publish and the
takeover.

``ClaimStoreError`` and ``process_start`` are injected by that loader rather
than imported here: this file is loaded by path beside it, and re-loading the
file layer from here would give the two modules different exception classes,
so a raise from one would not be caught by the other.
"""

from __future__ import annotations

import math
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any

CLAIM_TTL_S = 6 * 60 * 60
# Well above any platform's pid_max, and small enough that ``os.kill`` cannot
# raise OverflowError on it. The point is the BOUND, not the exact number.
_PID_MAX = 2 ** 31 - 1

# Injected by ``deferral_claim`` immediately after loading this module.
ClaimStoreError: Any = None
process_start: Any = None
heartbeat_expired: Any = None

def _owner_is_confirmed_dead(path: Path, holder: dict[str, object]) -> bool:
    """Whether an explicitly-named OWNER process is proven dead.

    Distinct from :func:`_holder_is_gone`, which answers whether the
    ACQUIRING process is gone -- the wrong question for a claim taken by a
    short-lived CLI wrapper on behalf of a long-lived session (e.g. a shell's
    ``$$``): the wrapper exits within milliseconds of acquiring, so treating
    ITS liveness as the claim's liveness would read every such claim as
    abandoned the instant it is next examined. A caller that names a distinct
    ``owner_pid`` (:func:`deferral_claim.acquire`'s keyword) is tracked and
    reclaimable on THAT process's liveness instead, independent of the
    claim's age -- so a crashed session's claim is reclaimable at once rather
    than after the full TTL.

    Returns False -- never raises -- for a claim that never opted in
    (``"owner_pid" not in holder``): the overwhelming majority of claims, and
    exactly the ones this check must leave byte-for-byte as they were before
    ``owner_pid`` existed. Once opted in, failure modes mirror
    :func:`_holder_is_gone`: a foreign host or an unreadable identity cannot
    be probed and is answered False (stands), a live process with a
    mismatched start time is a REUSED pid and answered True (gone), and an
    unexpected probe failure raises rather than silently authorising a
    takeover.
    """
    if "owner_pid" not in holder:
        return False
    if _probeable_host(path, holder) != socket.gethostname():
        return False
    owner_pid = _probeable_pid(path, holder, key="owner_pid")
    recorded_start = holder.get("owner_pid_start")
    verifiable = isinstance(recorded_start, str) and bool(recorded_start)
    try:
        os.kill(owner_pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Alive, and owned by another user: the same answer `_holder_is_gone`
        # gives for the primary pid in this situation.
        return False
    except OSError as exc:
        raise ClaimStoreError(
            f"could not probe whether owner pid {owner_pid} still holds this pickup: {exc}"
        ) from exc
    if not verifiable:
        return False
    observed = process_start(owner_pid)
    if not observed:
        return False
    return observed != recorded_start


def _is_expired(path: Path, holder: dict[str, object] | None) -> bool:
    """Whether a claim is genuinely dead.

    ``holder`` is None only when the claim FILE is gone -- an unparseable one
    now raises out of :func:`read_claim` rather than arriving here disguised as
    a publisher. The mtime branch below is therefore the vanished-file case,
    kept because the file can disappear between the read and this call.

    A holder whose ``claimed_at`` is missing or not a number falls through to
    that same mtime branch. It used to return False -- "not expired" -- which
    made such a claim IMMORTAL: ``{}`` is valid JSON and a valid object, so it
    passes :func:`read_claim`, and no elapsed time could ever retire it. Every
    deferral filing for that pickup would have been blocked forever by a file
    nothing could age out (agent-review MEDIUM on hstack#1693).

    The file's mtime is the right fallback rather than "expired at once": it is
    the same clock the vanished-file case uses, it is written by the same
    ``os.link`` that publishes the claim, and it keeps a LIVE holder with a
    malformed payload from being taken over the instant it is read.

    **A claim naming a definitely-dead OWNER is expired regardless of age**
    (:func:`_owner_is_confirmed_dead`) -- checked first, and only relevant for
    the claims that opted into an ``owner_pid``. Every other claim's behaviour
    here is unchanged from before that parameter existed.

    **A claim carrying an owner token digest is live exactly while its heartbeat
    is** (hstack#6745, ``deferral_claim_owner.heartbeat_expired``): no pid of
    it is probed, because the pid of a per-command shell says nothing about
    the agent that ran it.
    """
    if holder is not None and "owner_token_sha256" in holder:
        return bool(heartbeat_expired(path, holder))
    if holder is not None and _owner_is_confirmed_dead(path, holder):
        return True
    age = _claim_age(path, holder)
    if age is None:
        return True
    if age < 0:
        # NEITHER timestamp can age this claim. Falling through from a future
        # ``claimed_at`` to the mtime was the round-4 fix and it does not hold:
        # a host whose clock was fast when the claim was published stamped BOTH
        # the payload and the staging inode, so after the clock is corrected
        # both ages are negative and every producer stays blocked until that
        # future moment arrives -- years, for a far-future value (round-5
        # review of hstack#1693).
        #
        # Time is the wrong question here, so ask the one that still has an
        # answer: is the holder still running? That is observable on this host
        # and nowhere else, which is exactly the scope this mutex claims.
        #
        # ``_holder_is_gone`` answers that for the PRIMARY (acquiring) pid --
        # the wrong identity once ``owner_pid`` names who actually holds the
        # claim. A short-lived CLI wrapper's own pid is routinely dead by the
        # time this is even asked, which would read a claim whose named owner
        # is confirmed alive (already checked above, or this line is
        # unreached) as gone anyway. The eager check above is authoritative
        # for a LOCAL owner_pid regardless of ``claimed_at``, so a claim that
        # reaches this line carrying one on THIS host has already been
        # answered "not dead" and stands; only a foreign-host or
        # never-opted-in claim still needs the primary-pid answer.
        if holder is not None and "owner_pid" in holder and holder.get("host") == socket.gethostname():
            return False
        return _holder_is_gone(path, holder)
    return age > CLAIM_TTL_S


def _claim_age(path: Path, holder: dict[str, object] | None) -> float | None:
    """Seconds since the claim was made, by the best clock available.

    ``None`` when the file is gone, which is the vanished-claim case. A holder
    whose ``claimed_at`` is missing or not a number falls through to the mtime,
    written by the ``os.link`` that publishes the claim — and SAYS SO on
    stderr: the fallback is correct, but taking it silently meant a malformed
    claim could be aged out and replaced with no diagnostic naming the file,
    the invalid value, or the clock actually used (agent-review MEDIUM on
    hstack#1693).
    """
    raw = holder.get("claimed_at") if holder is not None else None
    if holder is not None:
        claimed_at = _usable_timestamp(raw)
        if claimed_at is not None:
            return time.time() - claimed_at
    try:
        mtime = path.stat().st_mtime
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ClaimStoreError(f"could not stat claim {path}: {exc}") from exc
    if holder is not None:
        print(
            f"deferral-claim: claim {path} by pid {holder.get('pid')!r} carries no "
            f"usable claimed_at (raw value: {raw!r}); ageing it by the file's "
            f"mtime instead ({mtime})",
            file=sys.stderr,
        )
    return time.time() - mtime


def _probeable_pid(path: Path, holder: dict[str, object], *, key: str = "pid") -> int:
    """The claim's ``pid`` (or, for ``key="owner_pid"``, its named owner),
    BOUNDED so ``os.kill`` can be handed it, or refuse.

    The payload is arbitrary JSON, and an integer larger than the platform's
    pid type raises ``OverflowError`` from inside the liveness probe -- which
    is neither ProcessLookupError nor OSError, so it escaped this module
    entirely and crashed the daemon's deferral path (round-7 review of
    hstack#1693). The round-7 bound answered "gone", which converted a pid the
    store cannot PARSE into a licence to replace the claim with no liveness
    probe at all. "I cannot read who holds this" is not "nobody holds this": a
    malformed pid fails CLOSED, and the claim stands until an operator looks
    (agent-review HIGH on hstack#1693).
    """
    pid = holder.get(key)
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= _PID_MAX:
        raise ClaimStoreError(
            f"claim {path} records {key} {pid!r}, which is not a positive integer "
            f"within the OS pid range (1..{_PID_MAX}), so whether its holder is "
            "alive cannot be probed. The claim stands until an operator inspects "
            "it: inspect the file, then delete it if its holder is gone."
        )
    return pid


def _probeable_host(path: Path, holder: dict[str, object]) -> str:
    """The claim's ``host``, or refuse when that identity cannot be read.

    ``_holder_is_gone`` reports a claim made on a DIFFERENT machine as gone on
    purpose -- a pid means nothing across hosts and this is a local-host mutex
    by construction. Deriving that from ``str(holder.get("host") or "")`` also
    handed the same answer to every claim whose host is MISSING or malformed,
    because ``""`` never equals a real hostname. So a corrupt payload written
    by a still-live LOCAL producer was reported gone before ``_probeable_pid``
    could fail closed, ``acquire`` unlinked it, and a second producer entered
    the filing section (agent-review HIGH on hstack#1693).

    A host that cannot be read is not a host that differs. It fails CLOSED,
    exactly as an unparseable pid does in ``_probeable_pid``.

    Reached only for a payload that CLAIMS an identity -- one carrying a
    ``pid`` or a ``host`` key. A payload carrying neither is the pre-identity
    shape, which its caller ages out instead; demanding a readable host there
    would resurrect the immortal-claim deadlock rather than close a takeover.
    """
    host = holder.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ClaimStoreError(
            f"claim {path} records host {host!r}, which is not a non-empty "
            "string, so whether its holder runs on THIS machine cannot be "
            "decided. The claim stands until an operator inspects it: inspect "
            "the file, then delete it if its holder is gone."
        )
    return host


def _holder_is_gone(path: Path, holder: dict[str, object] | None) -> bool:
    """Whether the process that made this claim is definitely no longer running.

    Used ONLY when the clock cannot answer. A claim records the ``pid`` and the
    ``host`` that made it; a pid means nothing on a different machine, and this
    mutex is a local-host mutex by construction, so a foreign host is reported
    gone rather than allowed to block forever. That is the safe direction: the
    cost of being wrong is one duplicate filing, which the GitHub-side title
    search still catches, while the cost of the other answer is a deadlock with
    no expiry at all.

    That licence covers a host that is READABLE and differs -- nothing more.
    An absent or malformed host is refused by ``_probeable_host`` instead, so
    a corrupt local claim is never mistaken for a foreign one.
    """
    if holder is None:
        return True
    if "pid" not in holder and "host" not in holder:
        # A PRE-IDENTITY payload: it records neither who published the claim
        # nor where, so there is no identity to read and nothing a refusal
        # could protect. Refusing here would make a far-future legacy claim
        # immortal -- the deadlock rounds 4-6 already rejected. The round-5
        # answer stands for this shape and this shape only.
        return True
    if _probeable_host(path, holder) != socket.gethostname():
        return True
    pid = _probeable_pid(path, holder)
    # A claim written before this field existed carries no start time. Refusing
    # to age those out would deadlock exactly the case round 6 fixed -- a
    # future-stamped claim whose publisher is gone -- so they keep the
    # round-6 answer: the bare liveness probe, which is weaker and is all the
    # payload supports. A claim that HAS the field gets the strong check.
    recorded_start = holder.get("pid_start")
    verifiable = isinstance(recorded_start, str) and bool(recorded_start)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # Alive, and owned by another user. The start time cannot be compared
        # for a process this user may not inspect, and "alive" is the answer
        # that does not take a live claim.
        return False
    except OSError as exc:
        # Every OTHER failure is unexpected, and converting it into "gone"
        # authorises a takeover of a claim that may well be live -- the
        # duplicate this module exists to prevent (round-7 review).
        raise ClaimStoreError(
            f"could not probe whether pid {pid} still holds this pickup: {exc}"
        ) from exc
    # The number is live. Is it the same PROCESS? Only answerable when the
    # claim recorded who it was.
    if not verifiable:
        return False
    observed = process_start(pid)
    if not observed:
        # ``process_start`` returns "" when it could not read the table at all,
        # and "" is not a start time that differs -- it is NO ANSWER. Comparing
        # it made a repeated ``/bin/ps`` failure look like proof that the number
        # had been reused, so ``acquire`` would unlink a claim whose holder is
        # alive and a second producer would file concurrently: exactly the
        # duplicate this module exists to prevent (round-7 review of
        # hstack#1693). That module's own docstring already promised the
        # opposite -- "the caller treats an unverifiable identity as a holder
        # that STANDS" -- and this is the caller keeping it.
        return False
    return observed != recorded_start


def _usable_timestamp(value: object) -> float | None:
    """``value`` as a POSIX timestamp, or None when it cannot be one.

    ONE definition, because the two readers disagreeing is what produced the
    bug. ``_is_expired`` accepted anything numeric and ``_describe`` formatted
    it, so ``{"claimed_at": 1e999}`` -- valid JSON, which ``json.loads`` turns
    into ``inf`` -- read as a claim that is not expired (``now - inf`` is never
    greater than the TTL) and then raised ``OverflowError`` out of
    ``time.gmtime``. That raw exception escaped ``ClaimStoreError`` and
    terminated the daemon instead of producing the contextual fail-closed
    refusal (agent-review HIGH on #1693 round 3).

    Non-finite is therefore NOT a timestamp, and neither is a bool. Both fall
    back to the file's mtime, which is the path a claim with no ``claimed_at``
    already took -- so a corrupt one ages out rather than living forever.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    # FINITE is not REPRESENTABLE, which is the distinction round 3 missed:
    # ``1e308`` passes ``isfinite`` and ``time.gmtime`` still raises
    # ``OverflowError`` on it, so the raw exception escaped ``ClaimStoreError``
    # and killed the daemon exactly as ``inf`` had (agent-review HIGH on #1693
    # round 4). The only honest test of "can this be formatted as a time" is to
    # ASK the formatter -- a bound written here would be a second guess about
    # the platform's ``time_t`` and would drift from it.
    try:
        time.gmtime(number)
    except (OverflowError, ValueError, OSError):
        return None
    return number
