#!/usr/bin/env python3
"""Does another handler hold a pull request's writer lease? One rule for the merge janitor and the guarded merge.

    python3 scripts/merge_writer_lease.py <pr> <repo-root>

``guarded-gh-pr-merge.sh`` runs this right before the merge. The preflight and the janitor read the lease before that
script starts, and its gates can take minutes: hstack#7484 merged under a lease its owner had taken meanwhile.

A merge under a merge hold on GitHub (``HSTACK_MERGE_CLAIM``, ``pr_writer_merge_claim.py``) must still own it here:
a writer lease taken on another machine since the merge began has replaced it.

Exit: 0 nobody else holds the PR (no lease, an expired one, or the caller's own, proven by
``HSTACK_PR_WRITER_LEASE_TOKEN``); 6 another handler holds it, or the lease store gave no usable answer.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

FREE, HELD = 0, 6
#: ``pr-writer-lease.py status``'s one "nothing holds this PR" answer: exit 1 with this text and the PR number, alone
#: on STDOUT. Every other non-zero exit is a helper failure.
NO_LEASE_TEXT = "no active PR writer lease for PR #"
#: Not resolved through a symlink: the scripts beside THIS path are the checkout's own.
LEASE_CLI = Path(os.path.abspath(__file__)).with_name("pr-writer-lease.py")
TOKEN_ENV = "HSTACK_PR_WRITER_LEASE_TOKEN"
#: ``pr_writer_merge_claim.CLAIM_ENV``. That module ships only with the merge janitor: it is imported when this is set.
CLAIM_ENV = "HSTACK_MERGE_CLAIM"


class LeaseUnreadable(Exception):
    """The lease store gave no usable answer, so nobody can say that no other writer exists."""


def _number(value: object) -> float | None:
    """``value`` when it is jq's ``type == "number" and . > 0``, else ``None`` (a JSON boolean is no number)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


def _beat(lease: dict[str, object]) -> object:
    """jq's ``.heartbeat_at // .acquired_at``: the fallback applies only to an absent, null or false heartbeat."""
    beat = lease.get("heartbeat_at")
    return lease.get("acquired_at") if beat is None or beat is False else beat


def _parse(stdout: str) -> tuple[dict[str, object], float, float]:
    """The lease ``status`` printed on exit 0 with its TTL and heartbeat; raises naming what is malformed.

    The same four strict rules as ``pr-merge-preflight.sh`` Step 0 (hstack#835).
    """
    try:
        payload = json.loads(stdout) if stdout.strip() else None
    except json.JSONDecodeError as exc:
        raise LeaseUnreadable(f"non-parseable payload ({exc.msg}): {stdout.strip()[:120]!r}") from exc
    if payload is None:
        raise LeaseUnreadable("empty success stdout")
    if not isinstance(payload, dict) or not payload:
        raise LeaseUnreadable(f"not a non-empty object: {stdout.strip()[:120]!r}")
    lease: dict[str, object] = payload
    ttl, beat = _number(lease.get("ttl_seconds")), _number(_beat(lease))
    if ttl is None:
        raise LeaseUnreadable("missing or non-positive ttl_seconds")
    if beat is None:
        raise LeaseUnreadable("missing or non-positive heartbeat_at/acquired_at")
    return lease, ttl, beat


def live_lease(pr: int, status: subprocess.CompletedProcess[str], now: float) -> str | None:
    """Who holds ``pr`` by the answer of ``pr-writer-lease.py status``, or ``None``; raises when it is no answer.

    ``status`` prints an expired lease too: one is live while ``now - (heartbeat_at // acquired_at)`` is under its TTL.
    """
    if status.returncode != 0:
        if status.returncode == 1 and status.stdout in (f"{NO_LEASE_TEXT}{pr}", f"{NO_LEASE_TEXT}{pr}\n"):
            return None
        lines = [line.strip() for line in (status.stdout + status.stderr).splitlines() if line.strip()]
        raise LeaseUnreadable(f"status exited {status.returncode}: {(lines or ['(no output)'])[-1][:160]}")
    try:
        lease, ttl, beat = _parse(status.stdout)
    except LeaseUnreadable as exc:
        raise LeaseUnreadable(f"status is malformed ({exc})") from exc
    age = int(now - beat)
    if age >= ttl:
        return None
    holder = " ".join(f"{name}={lease.get(name, '?')}" for name in ("owner", "holder_kind", "engine", "pid", "host"))
    return f"{holder} (heartbeat {age}s ago, ttl {int(ttl)}s)"


def _ask(command: str, pr: int, root: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(LEASE_CLI), command, str(pr), "--repo-root", root],
                          capture_output=True, text=True, check=False)


def _lost_claim(pr: int, root: str) -> str | None:
    """Why the merge hold this merge runs under is no longer its own; None when it is, or when there is none."""
    claim = os.environ.get(CLAIM_ENV)
    if not claim:
        return None
    import pr_writer_merge_claim

    why: str | None = pr_writer_merge_claim.lost(claim, pr, pr_writer_merge_claim.Holds(Path(root)))
    return why


def main(argv: list[str]) -> int:
    pr, root = int(argv[0]), argv[1]
    lost = _lost_claim(pr, root)
    if lost is not None:
        print(f"REFUSED: PR #{pr} waits: {lost}", file=sys.stderr)
        return HELD
    try:
        holder = live_lease(pr, _ask("status", pr, root), time.time())
    except LeaseUnreadable as exc:
        print(f"REFUSED: PR #{pr}: its writer lease could not be read, so another writer cannot be ruled out: "
              f"pr-writer-lease.py {exc}", file=sys.stderr)
        return HELD
    if holder is None:
        return FREE
    why = "another handler holds its writer lease and is still working on it"
    token = os.environ.get(TOKEN_ENV)
    if token:
        check = _ask("check", pr, root)
        if check.returncode == 0:
            return FREE
        said = " ".join((check.stderr or check.stdout or "(no output)").split()).replace(token, "<redacted>")
        why = (f"the caller's {TOKEN_ENV} did not prove its writer lease is the caller's own "
               f"(pr-writer-lease.py check exited {check.returncode}: {said[-500:]})")
    print(f"REFUSED: PR #{pr} waits: {why}: {holder}", file=sys.stderr)
    return HELD


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
