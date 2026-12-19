#!/usr/bin/env python3
"""The owner options of ``check_deferral_duplicate.py``: who holds a FILING claim (hstack#6745).

Split out of that CLI, which sits at the 400-line cap. It owns the three owner
flags, their validation (part of the CLI's ONE validation block, before any
network read) and the ``--heartbeat`` refresh. The claim store itself is
``deferral_claim``; the owner rules are ``deferral_claim_owner``.

* ``--owner-token <id>`` names the owner; it defaults to the agent session id
  in the environment (``deferral_claim_owner.OWNER_TOKEN_ENVS``). A token claim
  is live while its owner refreshes it with ``--heartbeat`` inside the TTL the
  base ``.hstack.yaml`` sets (``review.deferral_claim_heartbeat_ttl_minutes``,
  default 30), and free once it stops.
* ``--owner-pid <pid>`` with no token keeps the pid liveness of before, and the
  pid must now be the claimant or one of its ancestors.

Every function takes the claim store (``claims``, the ``deferral_claim`` module)
from its caller rather than importing it: a test file re-registers that module
under its name, and a store resolved here would be some other file's copy.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType

sys.path.insert(0, str(Path(__file__).resolve().parent))

from deferral_tracker_match import DuplicateCheckError  # noqa: E402

#: (flag, argparse keyword arguments), appended to the CLI's own options.
OWNER_OPTIONS: tuple[tuple[str, dict[str, object]], ...] = (
    ("--owner-pid", {
        "type": int, "default": None,
        "help": "PID of the long-lived caller that owns a newly acquired filing claim; it must be this command "
        "or one of its ancestors. Under an agent runtime, whose shell dies with each command, rely on the "
        "owner token instead",
    }),
    ("--owner-token", {
        "default": "",
        "help": "owner of a newly acquired filing claim (default: the agent session id from the environment); "
        "the claim stays live while --heartbeat refreshes it within the base heartbeat TTL",
    }),
    ("--heartbeat", {
        "action": "store_true",
        "help": "refresh the heartbeat of the filing claim held at --pr/--head, proven by --claim-token or "
        "by the owner token",
    }),
)


def validate_owner_arguments(
    args: argparse.Namespace, claims: ModuleType, environ: Mapping[str, str] = os.environ
) -> None:
    """The owner-flag shape checks, before any I/O."""
    if args.owner_pid is not None and args.owner_pid <= 0:
        raise DuplicateCheckError(f"--owner-pid expects a positive integer; got {args.owner_pid}")
    if args.owner_pid is not None and (args.resolving or args.release or args.heartbeat):
        raise DuplicateCheckError(
            "--owner-pid applies only when taking a new FILING claim; pickup, release and heartbeat modes "
            "do not acquire one"
        )
    if args.owner_token and (args.resolving or args.release):
        raise DuplicateCheckError("--owner-token names the owner of a FILING claim; pickup and release take none")
    if args.heartbeat and (args.resolving or args.release):
        raise DuplicateCheckError("--heartbeat refreshes a FILING claim; it takes neither --resolving nor --release")
    if args.owner_token:
        claims._owner.validate_owner_token(args.owner_token)
    if args.heartbeat and not (args.claim_token or _owner_token(args, claims, environ)):
        raise DuplicateCheckError(
            "--heartbeat needs --claim-token, --owner-token or an agent session id in the environment "
            f"({', '.join(claims._owner.OWNER_TOKEN_ENVS)}), to prove the claim is yours"
        )


def filing_owner(
    args: argparse.Namespace, claims: ModuleType, environ: Mapping[str, str] = os.environ
) -> dict[str, object]:
    """``deferral_claim.acquire`` owner keywords for a FILING claim."""
    owner: dict[str, object] = {}
    if args.owner_pid is not None:
        owner["owner_pid"] = args.owner_pid
    token = _owner_token(args, claims, environ)
    if token:
        owner["owner_token"] = token
        owner["heartbeat_ttl_s"] = claims._owner.read_base_heartbeat_ttl()
    return owner


def _owner_token(args: argparse.Namespace, claims: ModuleType, environ: Mapping[str, str]) -> str:
    """The explicit ``--owner-token``, else the environment default, else ``""``."""
    return str(args.owner_token or claims._owner.owner_token_from_env(environ))


def acquire_filing_claim(
    claims: ModuleType, repo: str, parent_pr: int, head: str, owner: Mapping[str, object]
) -> tuple[bool, str]:
    """Take the filing claim; with an owner token, say how to keep it alive."""
    claimed, detail = claims.acquire(repo, parent_pr, head, **owner)
    if claimed and "owner_token" in owner:
        minutes = int(str(owner["heartbeat_ttl_s"])) // 60
        print(
            f"check_deferral_duplicate: the claim is held by this owner token while its heartbeat "
            f"is younger than {minutes} min; refresh it with --repo {repo} --pr {parent_pr} --head {head} "
            f"--heartbeat --claim-token {detail}",
            file=sys.stderr,
        )
    return claimed, detail


def refresh_heartbeat(
    claims: ModuleType, repo: str, parent_pr: int, head: str, *, claim_token: str, owner_token: str
) -> str:
    """Stamp a beat on the LIVE claim this caller owns; return "" or why not."""
    path = claims.claim_path(repo, parent_pr, head)
    if claims._claim_directory_is_absent(path.parent):
        return "no live claim is held there (no claim was ever taken for this repository)"
    with claims._claim_lock(path):
        holder = claims.read_claim(path)
        if holder is None or claims._is_expired(path, holder):
            return "no live claim is held there (released, expired, or another --head)"
        digest = holder.get(claims._owner.OWNER_DIGEST_FIELD)
        if digest is None:
            return "that claim was taken without an owner token, so it has no heartbeat"
        mine = (claim_token and holder.get("token") == claim_token) or (
            owner_token and claims._owner.owner_digest(owner_token) == digest
        )
        if not mine:
            # Name nothing of the holder: its token is the credential (hstack#6745 review).
            return "the live claim belongs to another owner"
        claims._owner.write_heartbeat(path, str(holder.get("token")))
        return ""


def run_heartbeat(
    claims: ModuleType, repo: str, args: argparse.Namespace, head: str, environ: Mapping[str, str] = os.environ
) -> int:
    """``--heartbeat``: exit 0 refreshed, 2 not refreshable by this caller."""
    owner_token = _owner_token(args, claims, environ)
    why = refresh_heartbeat(claims, repo, args.pr, head, claim_token=args.claim_token, owner_token=owner_token)
    if why:
        print(f"check_deferral_duplicate: HEARTBEAT REFUSED on #{args.pr} at {head}: {why}", file=sys.stderr)
        return 2
    print(f"check_deferral_duplicate: heartbeat refreshed on #{args.pr} at {head}")
    return 0
