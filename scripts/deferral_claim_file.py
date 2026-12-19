#!/usr/bin/env python3
"""The claim FILE: how one is written whole, read whole, and locked.

Split out of ``deferral_claim`` when a second round of review fixes put that
module over the fleet's 400-line cap for a new file (agent-review on #1693).
The first time, the answer was to compress prose; the second time made it clear
the file was over because it holds two SUBJECTS, not because it explains itself
too well.

The seam is the one the module already had. Everything here is about a single
file on disk -- publishing one atomically, reading one without ever observing a
partial, and serialising a takeover. What stays in ``deferral_claim`` is the
MUTEX PROTOCOL built on top: which key a pickup maps to, when a claim is a
corpse, and who may release one.

``ClaimStoreError`` lives here because it is THIS layer's failure, and
``deferral_claim`` re-exports it so every existing importer is unaffected.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path


class ClaimStoreError(RuntimeError):
    """The claim store could not be read or written. Never a contention signal."""




@contextlib.contextmanager
def _claim_lock(path: Path) -> Iterator[None]:
    """Serialise a read-then-write on one claim.

    NOT re-entrant: ``flock`` on a second descriptor for the same file blocks a
    process against itself, so a caller already inside this block must use the
    unlocked primitives directly.
    """
    with open(path.with_suffix(".takeover.lock"), "w", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def file_identity(path: Path) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` for a claim, or None when it is gone.

    The identity a TAKEOVER needs. A token cannot serve: a corpse whose payload
    carries no ``token`` -- ``{}`` is a claim this store must still be able to
    age out -- would match nothing and could never be reclaimed, which a
    token-keyed guard did (round-6 review of hstack#1693). Every file has an
    inode, including that one.
    """
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ClaimStoreError(f"could not stat claim {path}: {exc}") from exc
    return (stat.st_dev, stat.st_ino)


def _unlink_if_same_file(path: Path, identity: tuple[int, int] | None) -> None:
    """Unlink a claim only while it is still the FILE the caller judged.

    A publish that lands between the caller's read and this call replaces the
    inode, so the new claim is left alone and the caller loses the race it
    should lose.
    """
    if identity is None:
        return
    if file_identity(path) == identity:
        path.unlink(missing_ok=True)


def _unlink_if_ours(path: Path, token: str) -> None:
    """Unlink a claim file only while it still carries OUR token."""
    holder = read_claim(path)
    if holder is not None and holder.get("token") == token:
        path.unlink(missing_ok=True)


def _report_bare_pid_identity(pid: int, reason: str) -> None:
    """Say on stderr why ``pid``'s start time is missing, and what that costs.

    All three ways :func:`process_start` reaches its degraded answer have the
    SAME consequence for the claim, so they share one report rather than three
    near-copies of it -- which is also how the third one came to be the silent
    one for a round (agent-review MEDIUM on hstack#1693). ``reason`` is the
    only part that differs: it names the branch in ``/bin/ps``'s own terms.
    """
    print(
        f"deferral-claim: {reason} for pid {pid}; the claim is published "
        "without a start time, so its identity is a bare PID and a reused "
        "number cannot be told from the original",
        file=sys.stderr,
    )


def process_start(pid: int) -> str:
    """When ``pid`` started, as the OS reports it, or "" when it cannot be read.

    A PID alone is not an identity: numbers are reused, so a liveness probe on
    a bare PID proves only that SOMEBODY owns that number now. Paired with a
    start time it identifies one process (agent-review HIGH on hstack#1693).

    Empty on any failure. The caller treats an unverifiable identity as a
    holder that STANDS, so a missing answer costs a refusal, never a takeover.
    """
    try:
        result = subprocess.run(
            ["/bin/ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        # SAY SO. The empty answer is load-bearing -- the caller reads it as an
        # unverifiable identity and lets the holder stand -- but a launch or
        # timeout failure and a process that simply is not there produce the
        # same empty string, so a claim published with degraded PID identity
        # left no trace of WHY later liveness checks cannot tell a reused PID
        # from the original (agent-review MEDIUM on hstack#1693).
        _report_bare_pid_identity(pid, f"/bin/ps could not be run ({exc})")
        return ""
    if result.returncode != 0:
        complaint = result.stderr.strip()
        _report_bare_pid_identity(
            pid,
            f"/bin/ps exited {result.returncode}"
            + (f" ({complaint})" if complaint else ""),
        )
        return ""
    start = result.stdout.strip()
    if not start:
        # The THIRD way to get the degraded answer, and it was the only silent
        # one: a zero exit with nothing on stdout (rounds 11's two reports
        # covered the launch failure and the non-zero exit). Same cost, same
        # report (agent-review MEDIUM on hstack#1693).
        _report_bare_pid_identity(
            pid, "/bin/ps exited 0 but reported an EMPTY start time"
        )
    return start


def _payload(
    repo: str,
    parent_pr: int,
    head_sha: str,
    token: str,
    owner_pid: int | None = None,
    owner_fields: dict[str, object] | None = None,
) -> str:
    pid = os.getpid()
    payload: dict[str, object] = {
        "token": token, "pid": pid, "pid_start": process_start(pid),
        "host": socket.gethostname(),
        "claimed_at": time.time(), "repo": repo, "parent_pr": parent_pr,
        "head_sha": head_sha,
    }
    if owner_pid is not None:
        # A SEPARATE identity from ``pid`` above, not a replacement for it.
        # ``pid`` is always the process that called ``acquire`` -- useful for
        # a daemon that stays running for as long as it holds the claim -- but
        # a short-lived CLI wrapper exits within milliseconds of publishing,
        # so gating an early reclaim on ITS liveness would read every such
        # claim as abandoned the instant it is next examined. ``owner_pid``
        # names the actually-long-lived caller (e.g. the shell's ``$$``)
        # instead, and only a claim that opts in by supplying it is checked
        # against it (see ``deferral_claim_expiry._owner_is_confirmed_dead``).
        payload["owner_pid"] = owner_pid
        payload["owner_pid_start"] = process_start(owner_pid)
    # hstack#6745: an owner token and its heartbeat TTL, validated by the caller.
    payload.update(owner_fields or {})
    return json.dumps(payload)


def _publish(
    path: Path,
    repo: str,
    parent_pr: int,
    head_sha: str,
    token: str,
    owner_pid: int | None = None,
    owner_fields: dict[str, object] | None = None,
) -> bool:
    """Link a FULLY-WRITTEN claim into place. False if one already exists.

    By ``os.link`` rather than an ``O_EXCL`` create: the latter publishes a
    ZERO-BYTE file and fills it a moment later, and a reader inside that window
    called a LIVE claim corrupt and unlinked it (agent-review HIGH on #6059
    round 2).
    """
    staging = _stage_claim(path, _payload(repo, parent_pr, head_sha, token, owner_pid, owner_fields))
    try:
        try:
            os.link(staging, path)
        except FileExistsError:
            return False
        except OSError as exc:
            raise ClaimStoreError(f"could not publish claim {path}: {exc}") from exc
    finally:
        _discard_staging(staging)
    return True


def _stage_claim(path: Path, payload: str) -> Path:
    """Write the claim to a sibling temp file, or raise ClaimStoreError.

    These used to escape as RAW OSErrors: an existing but UNWRITABLE claim
    directory lets ``mkdir(exist_ok=True)`` succeed and ``mkstemp`` raise
    ``PermissionError``, which escaped ``orchestrate_defer`` -- it catches only
    ``ClaimStoreError`` -- killing the daemon loop (HIGH on #1693 r2).
    """
    try:
        handle, staging_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.tmp.")
    except OSError as exc:
        raise ClaimStoreError(f"could not stage a claim beside {path}: {exc}") from exc
    staging = Path(staging_name)
    try:
        with os.fdopen(handle, "w") as stream:
            stream.write(payload)
    except OSError as exc:
        _discard_staging(staging)
        raise ClaimStoreError(f"could not write the staged claim {staging}: {exc}") from exc
    return staging


def _discard_staging(staging: Path) -> None:
    """Remove the staging file, reporting -- never raising -- a failure to.

    Raising from the ``finally`` that calls this would replace the reason the
    claim failed with the reason its litter could not be swept, so the leftover
    is NAMED on stderr rather than swallowed.
    """
    try:
        staging.unlink(missing_ok=True)
    except OSError as exc:
        print(f"deferral-claim: could not remove the staging file {staging}: {exc}", file=sys.stderr)


def read_claim(path: Path) -> dict[str, object] | None:
    """The claim's contents, or None when there is no claim FILE at all.

    A read that FAILS for filesystem reasons raises: a permission error is not
    "no claim", and reporting it as contention hides a broken store behind a
    plausible message (agent-review MEDIUM on #6059).

    An unparseable claim raises for the same reason, and this is the ONE state
    that used to be silently rewritten into another. It returned None, which
    the callers read as "a claim is being published right now" -- so a
    persistently corrupt file was reported as a live publisher for the whole
    6-hour TTL, every filing behind it stalled, and ``release`` answered True
    without removing it. Nobody was ever told (agent-review MEDIUM on #1693).

    Raising on unparseable is safe because a partial claim is no longer
    observable: ``_publish`` links a FINISHED staging file into place, so the
    claim is whole the instant it is visible (the mid-publish window belonged
    to the retired ``O_EXCL``-create-then-fill scheme). Unparseable therefore
    means corrupt, which is an operator's problem to hear about.
    """
    raw = _read_claim_text(path)
    if raw is None:
        return None
    return _parse_claim_json(path, raw)


def _read_claim_text(path: Path) -> str | None:
    """The claim file's text, None when absent; any other read failure raises ``ClaimStoreError``."""
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ClaimStoreError(f"could not read claim {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        # A ``UnicodeDecodeError`` is a ``ValueError``, so neither arm above
        # catches it: a claim file that is not UTF-8 escaped this function raw,
        # past ``acquire`` (which catches ``ClaimStoreError``) and past
        # ``orchestrate_defer`` (which catches ``OrchestrateDeferError``), and
        # terminated the daemon path instead of producing the fail-closed
        # refusal this module promises (round-5 review of hstack#1693). Corrupt
        # BYTES and corrupt JSON are the same problem to an operator and get the
        # same message.
        raise ClaimStoreError(
            f"deferral claim {path} is not valid UTF-8 ({exc}). Claims are linked into place "
            f"already complete, so this is a corrupt store rather than a claim mid-write. "
            f"It blocks every deferral filing for this pickup until it is removed: inspect it, "
            f"then delete it."
        ) from exc


def _parse_claim_json(path: Path, raw: str) -> dict[str, object]:
    """Parse a claim's text into its JSON object; corrupt or non-object content raises ``ClaimStoreError``."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ClaimStoreError(
            f"deferral claim {path} is not valid JSON ({exc}). Claims are linked into place "
            f"already complete, so this is a corrupt store rather than a claim mid-write. "
            f"It blocks every deferral filing for this pickup until it is removed: inspect it, "
            f"then delete it. First 200 bytes: {raw[:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ClaimStoreError(
            f"deferral claim {path} parsed as {type(parsed).__name__}, not an object. "
            f"It blocks every deferral filing for this pickup until it is removed: inspect it, "
            f"then delete it. First 200 bytes: {raw[:200]!r}"
        )
    return parsed
