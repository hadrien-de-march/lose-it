"""Owner-driven handoff of a PR writer lease (hstack#1684).

Liveness (a heartbeat inside the TTL, hstack#1681) settles the two cases the
store can decide on its own: a heartbeating owner keeps its lease, and a dead or
silent one loses it to the next ``acquire``. It cannot let a LIVE owner give the
PR to a peer that is waiting for it. Before this module the waiting peer could
only infer abandonment, which it must never act on while the owner heartbeats,
and the owner could only ``release``, which opens a window where any third
process's ``acquire`` wins the PR instead of the peer that asked.

The protocol has three steps, each taken under the lease mutex:

1. ``request`` (peer, no token) records a handoff request on the LIVE lease. It
   changes neither liveness nor ownership: asking never wrests.
2. ``handoff`` (owner, token) re-issues the lease to the requester in one write:
   a new token, the requester's pid/host, a fresh heartbeat, and
   ``reserved_for`` set to the request id. The old token stops matching at
   once, so the old owner's ``check``/``heartbeat``/``guard-push`` refuse and
   its ``heartbeat-loop`` exits 0 ("ownership moved on").
3. ``claim`` (requester, request id) collects the reserved lease's token and
   records the claiming shell's pid as the owner.

The reserved lease is an ordinary live lease owned by the requester's pid. If
the requester dies before claiming, the dead-owner rule frees it; if it never
claims, the TTL does. No reclaim predicate is added or loosened.
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
import time
import uuid
from collections.abc import Callable
from typing import Any

from codex_own_pr.pr_writer_lease import (
    _INIT_PID,
    HANDOFF_REQUEST_KEY,
    RESERVED_FOR_KEY,
    LeaseNotOwned,
    PRWriterLease,
    _acquire_mutexes,
    _atomic_write_json,
    _default_owner,
    _detect_repo_root,
    _hostname,
    _lease_is_live,
    _lease_owner_definitely_dead,
    _lease_ttl,
    _metadata_path,
    _now,
    _print_shell_exports,
    _read_lease_json,
    _release_mutexes,
    _require_owned_lease_path,
    format_holder,
    lease_paths,
    stale_lease_reason,
)

HANDOFF_COMMANDS = frozenset({"request", "handoff", "claim"})


class HandoffError(RuntimeError):
    """Base of every refusal the handoff protocol reports to the CLI (rc 1)."""


class NoLiveLease(HandoffError):
    """``request`` found no live lease: there is no owner to ask."""


class HandoffRequestPending(HandoffError):
    """Another peer's request is still pending on this lease."""


class NoHandoffRequest(HandoffError):
    """``handoff`` found no pending request to hand the lease to."""


def _iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _require_valid_owner_pid(pid: int, role: str) -> None:
    if pid <= 0 or pid == _INIT_PID:
        raise HandoffError(
            f"{role} pid must be a positive pid other than {_INIT_PID} (init/launchd); "
            f'got {pid!r}. Pass the long-lived shell\'s pid ("$$").'
        )


def _live_lease(paths: list[str], pr_number: int) -> tuple[str, dict[str, Any]]:
    for path in paths:
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is not None and _lease_is_live(metadata):
            return path, metadata
    raise NoLiveLease(
        f"PR #{pr_number} has no live writer lease, so there is no owner to ask: "
        f"take it with 'pr-writer-lease.py acquire {pr_number}' (a dead or silent "
        "owner's lease is reclaimed by acquire itself)"
    )


def pending_request(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """The lease's handoff request, or None once it lapsed or its requester died.

    A request lives no longer than one lease TTL: a peer that asked and went
    away must not block the next peer from asking.
    """
    request = metadata.get(HANDOFF_REQUEST_KEY)
    if not isinstance(request, dict) or _lease_owner_definitely_dead(request):
        return None
    if _now() > float(request.get("requested_at") or 0.0) + _lease_ttl(metadata):
        return None
    return request


def request_handoff(
    *, repo_root: str, pr_number: int, requester: str, requester_pid: int
) -> tuple[str, dict[str, Any]]:
    """Record a handoff request on the live lease; return its id and the lease asked."""
    _require_valid_owner_pid(requester_pid, "requester")
    paths = lease_paths(_detect_repo_root(repo_root), pr_number)
    mutexes = _acquire_mutexes(paths)
    try:
        path, metadata = _live_lease(paths, pr_number)
        prior = pending_request(metadata)
        if prior is not None:
            raise HandoffRequestPending(
                f"PR #{pr_number}: {prior.get('owner')} (pid={prior.get('pid')} host="
                f"{prior.get('host')}) already asked at {prior.get('requested_at_iso')}; "
                "one request at a time, retry after it is answered or lapses"
            )
        now = _now()
        request_id = uuid.uuid4().hex
        metadata[HANDOFF_REQUEST_KEY] = {
            "request_id": request_id,
            "owner": requester,
            "pid": requester_pid,
            "host": _hostname(),
            "requested_at": now,
            "requested_at_iso": _iso(now),
        }
        _atomic_write_json(_metadata_path(path), metadata)
        return request_id, metadata
    finally:
        _release_mutexes(mutexes)


def _reissued_to(metadata: dict[str, Any], request: dict[str, Any]) -> dict[str, Any]:
    now = _now()
    reissued = copy.deepcopy(metadata)
    reissued.pop(HANDOFF_REQUEST_KEY, None)
    reissued.update(
        token=uuid.uuid4().hex,
        owner=request.get("owner") or "unknown",
        pid=request.get("pid"),
        host=request.get("host"),
        holder_kind="handoff",
        acquired_at=now,
        acquired_at_iso=_iso(now),
        heartbeat_at=now,
        heartbeat_at_iso=_iso(now),
        handed_off_from={
            "owner": metadata.get("owner"),
            "pid": metadata.get("pid"),
            "host": metadata.get("host"),
            "at_iso": _iso(now),
        },
    )
    reissued[RESERVED_FOR_KEY] = request.get("request_id")
    return reissued


def handoff_lease(*, repo_root: str, pr_number: int, token: str) -> dict[str, Any]:
    """Owner side: re-issue the live lease to its pending requester in one write."""
    paths = lease_paths(_detect_repo_root(repo_root), pr_number)
    mutexes = _acquire_mutexes(paths)
    try:
        path, metadata = _require_owned_lease_path(paths, token)
        if not _lease_is_live(metadata):
            raise LeaseNotOwned(f"PR #{pr_number} writer lease is stale: {stale_lease_reason(metadata)}")
        request = pending_request(metadata)
        if request is None:
            raise NoHandoffRequest(
                f"PR #{pr_number}: no pending handoff request (none made, the requester "
                "died, or it lapsed); to simply give the PR up, use 'release'"
            )
        reissued = _reissued_to(metadata, request)
        _atomic_write_json(_metadata_path(path), reissued)
        return reissued
    finally:
        _release_mutexes(mutexes)


def _reserved_lease(paths: list[str], request_id: str, pr_number: int) -> tuple[str, dict[str, Any]]:
    for path in paths:
        metadata = _read_lease_json(_metadata_path(path))
        if metadata is not None and request_id and metadata.get(RESERVED_FOR_KEY) == request_id:
            return path, metadata
    raise LeaseNotOwned(
        f"PR #{pr_number}: no lease is reserved for this request id; the owner has not "
        "handed off yet, or the reservation was already claimed or reclaimed"
    )


def claim_handoff(*, repo_root: str, pr_number: int, request_id: str, owner_pid: int) -> PRWriterLease:
    """Requester side: collect the lease the owner re-issued to ``request_id``."""
    _require_valid_owner_pid(owner_pid, "owner")
    repo_root = _detect_repo_root(repo_root)
    paths = lease_paths(repo_root, pr_number)
    mutexes = _acquire_mutexes(paths)
    try:
        path, metadata = _reserved_lease(paths, request_id, pr_number)
        if not _lease_is_live(metadata):
            raise LeaseNotOwned(f"PR #{pr_number} reserved lease is stale: {stale_lease_reason(metadata)}")
        now = _now()
        metadata.pop(RESERVED_FOR_KEY, None)
        metadata.update(pid=owner_pid, host=_hostname(), heartbeat_at=now, heartbeat_at_iso=_iso(now))
        _atomic_write_json(_metadata_path(path), metadata)
        return PRWriterLease(
            pr_number=pr_number, repo_root=repo_root, path=path, token=str(metadata["token"]), metadata=metadata
        )
    finally:
        _release_mutexes(mutexes)


def pending_request_notice(metadata: dict[str, Any], pr_number: int) -> str:
    """One line telling the OWNER a peer is waiting, or "" when nobody is."""
    request = pending_request(metadata)
    if request is None:
        return ""
    return (
        f"hstack/pr-writer-lease: PR #{pr_number}: {request.get('owner')} (pid={request.get('pid')}) "
        f"asked for this lease at {request.get('requested_at_iso')}; when you reach a safe point, "
        f"hand it over with 'pr-writer-lease.py handoff {pr_number}' (or release it)"
    )


def add_handoff_parsers(
    sub: argparse._SubParsersAction[argparse.ArgumentParser],
    add_repo_arg: Callable[[argparse.ArgumentParser], None],
) -> None:
    request = sub.add_parser("request", help="Ask the LIVE owner to hand the lease over; never takes it")
    request.add_argument("pr", type=int)
    add_repo_arg(request)
    request.add_argument("--owner", default="")
    request.add_argument("--owner-pid", type=int, default=None)
    handoff = sub.add_parser("handoff", help="Owner: re-issue the lease to the pending requester")
    handoff.add_argument("pr", type=int)
    add_repo_arg(handoff)
    handoff.add_argument("--token", default="")
    claim = sub.add_parser("claim", help="Requester: collect a lease handed off to your request id")
    claim.add_argument("pr", type=int)
    add_repo_arg(claim)
    claim.add_argument("--request-id", required=True)
    claim.add_argument("--owner-pid", type=int, default=None)
    claim.add_argument("--format", choices=("shell", "json"), default="shell")


def dispatch_handoff(args: argparse.Namespace, repo_root: str, token: str, default_pid: int) -> int:
    owner_pid = args.owner_pid if getattr(args, "owner_pid", None) is not None else default_pid
    if args.command == "request":
        request_id, asked = request_handoff(
            repo_root=repo_root, pr_number=args.pr, requester=args.owner or _default_owner(), requester_pid=owner_pid
        )
        print(request_id)
        print(
            f"hstack/pr-writer-lease: PR #{args.pr}: asked {format_holder(asked)}. "
            f"Once it hands off, run 'pr-writer-lease.py claim {args.pr} --request-id {request_id}'",
            file=sys.stderr,
        )
        return 0
    if args.command == "handoff":
        reissued = handoff_lease(repo_root=repo_root, pr_number=args.pr, token=token)
        print(f"hstack/pr-writer-lease: PR #{args.pr}: handed off to {reissued.get('owner')}; your token is void")
        return 0
    lease = claim_handoff(repo_root=repo_root, pr_number=args.pr, request_id=args.request_id, owner_pid=owner_pid)
    if args.format == "json":
        print(json.dumps(lease.metadata, indent=2, sort_keys=True))
    else:
        _print_shell_exports(lease)
    return 0
