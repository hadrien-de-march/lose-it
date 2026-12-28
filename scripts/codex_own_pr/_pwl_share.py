"""Tell GitHub about a writer lease this machine takes, renews or gives back (``pr_writer_merge_claim.py``).

A merge made in the CI cannot read this machine's lease files, so the lease commands share them. Only where the
repository lets its CI merge (``MERGE_ON_VERDICT`` in the rendered ``scripts/merge_janitor_settings.py`` of the
checkout); everywhere else nothing runs.

* TAKING a lease that cannot be shared does not succeed: it is given back and :class:`LeaseNotShared` says why. So no
  session works under a lease the CI cannot see.
* RENEWING one goes on when it cannot be shared: a running push is not ended. It is named on stderr and tried again at
  every renewal. Should the shared record run out meanwhile, the CI still leaves the pull request to the merge janitor
  (``pr_writer_merge_claim.take``).
* GIVING BACK one that cannot be shared only delays a merge, and is named on stderr.

``HSTACK_SHARE_WRITER_LEASES=off`` turns it off for a process with a lease store of its own
(``HSTACK_PR_WRITER_LEASE_DIR``), as the tests have. In this machine's real store every lease is shared.
"""

from __future__ import annotations

import functools
import importlib
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from codex_own_pr import _pwl_shared_store
from codex_own_pr._pwl_config import (
    LeaseNotOwned,
    LeaseNotShared,
    PRWriterLease,
    _metadata_path,
    _read_lease_json,
)
from codex_own_pr._pwl_hold_refs import Holds
from codex_own_pr._pwl_store import _atomic_write_json, _lease_heartbeat_at, _lease_ttl, _read_json, lease_paths

SWITCH_ENV = "HSTACK_SHARE_WRITER_LEASES"
STORE_ENV = "HSTACK_PR_WRITER_LEASE_DIR"
#: Everything one lease command asks GitHub, together. Two to four git commands of 1 to 4 s each.
SECONDS = 60.0
#: The line of the rendered settings that says the CI merges.
ON = "MERGE_ON_VERDICT = True"
SETTINGS = "scripts/merge_janitor_settings.py"
#: Beside ``lease.json``: which beat of the lease GitHub has.
_RECORD = "shared.json"


def shares(repo_root: str) -> bool:
    """Whether the leases of this checkout's repository are shared."""
    if os.environ.get(STORE_ENV, "").strip() and os.environ.get(SWITCH_ENV, "").strip().lower() == "off":
        return False
    settings = Path(repo_root) / SETTINGS
    return settings.is_file() and ON in settings.read_text(encoding="utf-8").splitlines()


def _why_not(repo_root: str, pr_number: int) -> str | None:
    """Make GitHub say what this machine's store says of one pull request; why that failed, or None."""
    try:
        other = _pwl_shared_store.share(Holds(Path(repo_root), seconds=SECONDS), pr_number)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return " ".join(f"{type(exc).__name__}: {exc}".split()).rstrip(".")
    return None if other is None else f"another machine has a lease of this pull request: {other.text(_now())}"


def _now() -> float:
    return float(importlib.import_module("codex_own_pr.pr_writer_lease")._now())


def _warn(text: str) -> None:
    try:
        print(f"hstack/pr-writer-lease: WARNING - {text}", file=sys.stderr, flush=True)
    except OSError:  # why: a closed stderr costs the message, never the lease
        return


def _own_folder(repo_root: str, pr_number: int, token: str) -> str | None:
    for path in lease_paths(repo_root, pr_number):
        lease = _read_lease_json(_metadata_path(path))
        if lease is not None and lease.get("token") == token:
            return path
    return None


def _note(folder: str, lease: dict[str, Any]) -> None:
    """Record that GitHub has this beat, unless the lease was given back meanwhile. Without it a renewal asks again."""
    record = os.path.join(folder, _RECORD)
    try:
        if os.path.isdir(folder):
            _atomic_write_json(record, {"since": lease.get("acquired_at"), "beat": _lease_heartbeat_at(lease)})
    except OSError as exc:
        _warn(f"GitHub has the lease, but {record} could not be written ({exc}); the next renewal shares it once more")


def _due(folder: str, lease: dict[str, Any]) -> bool:
    record = _read_json(os.path.join(folder, _RECORD))
    if record is None or record.get("since") != lease.get("acquired_at"):
        return True
    unshared = _lease_heartbeat_at(lease) - float(record.get("beat") or 0)
    return unshared > _pwl_shared_store.RENEW_PART * _lease_ttl(lease)


def _give_back(lease: PRWriterLease) -> str:
    """Give the lease back on this machine; what is left of it, or "".

    GitHub is not asked a second time. Should it have got the lease all the same, it stops merges in the CI until this
    machine's next lease of the pull request, or the next pass of its merge janitor.
    """
    release = importlib.import_module("codex_own_pr.pr_writer_lease").release_lease.__wrapped__
    try:
        release(repo_root=lease.repo_root, pr_number=lease.pr_number, token=lease.token)
    except LeaseNotOwned:  # why: nothing of ours is left to give back, which is what the caller wants
        return ""
    except (OSError, TimeoutError) as exc:
        return f" It could NOT be given back ({exc}): delete {lease.path}."
    return ""


def shared_taking(take: Callable[..., PRWriterLease]) -> Callable[..., PRWriterLease]:
    """``take`` (it takes a lease and returns it), which now succeeds only when GitHub has the lease too."""
    @functools.wraps(take)
    def wrapped(**asked: Any) -> PRWriterLease:
        lease = take(**asked)
        try:
            why = _why_not(lease.repo_root, lease.pr_number) if shares(lease.repo_root) else ""
        except BaseException:  # an interrupt too: nobody was told of this lease
            _give_back(lease)
            raise
        if why:
            left = _give_back(lease)
            raise LeaseNotShared(
                f"PR #{lease.pr_number}: NO lease was taken, because it could not be written to GitHub: {why}. A merge "
                f"made in the CI looks for it there, so it was given back.{left} Run the same command again once "
                f"`git ls-remote origin` works in {lease.repo_root}")
        if why is None:
            _note(lease.path, lease.metadata)
        return lease
    return wrapped


def share_if_due(repo_root: str, pr_number: int, token: str) -> None:
    """Share the lease of ``token`` when GitHub does not have it yet, or a beat that is too old. Never raises for it."""
    try:
        if not shares(repo_root):
            return
        folder = _own_folder(repo_root, pr_number, token)
        lease = _read_lease_json(_metadata_path(folder)) if folder else None
        if folder is None or lease is None or not _due(folder, lease):
            return
        why = _why_not(repo_root, pr_number)
        if why is None:
            _note(folder, lease)
            return
    except (OSError, ValueError) as exc:
        why = f"{type(exc).__name__}: {exc}"
    _warn(f"the renewed lease of PR #{pr_number} is not on GitHub yet; the work goes on, and the next renewal tries "
          f"again. What GitHub had of it before stops a merge in the CI all the same. Cause: {why}")


def shared_beat(beat: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """``beat`` (it renews a lease and returns it), then :func:`share_if_due`."""
    @functools.wraps(beat)
    def wrapped(*, repo_root: str, pr_number: int, token: str) -> dict[str, Any]:
        lease = beat(repo_root=repo_root, pr_number=pr_number, token=token)
        share_if_due(repo_root, pr_number, token)
        return lease
    return wrapped


def shared_giving_back(give_back: Callable[..., bool]) -> Callable[..., bool]:
    """``give_back`` (it removes a lease), then the same on GitHub."""
    @functools.wraps(give_back)
    def wrapped(*, repo_root: str, pr_number: int, token: str) -> bool:
        removed = give_back(repo_root=repo_root, pr_number=pr_number, token=token)
        try:
            why = _why_not(repo_root, pr_number) if shares(repo_root) else None
        except (OSError, ValueError) as exc:
            why = f"{type(exc).__name__}: {exc}"
        if why is not None:
            _warn(f"PR #{pr_number}: the lease was given back here, and GitHub may still name it. A merge in the CI "
                  f"then leaves the pull request to the merge janitor, whose next pass here clears it. Cause: {why}")
        return removed
    return wrapped
