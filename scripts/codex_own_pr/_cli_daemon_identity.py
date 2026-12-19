"""Extracted identity helpers for daemon lifecycle orchestration.

``cmd_daemon_start`` and ``cmd_daemon_stop`` are looked up through the
``cli`` module namespace for test patches (``monkeypatch.setattr(
cli_module, "_detect_repo_root", …)`` and similar) — keep the
indirection so existing test fixtures keep working unchanged.
"""

from __future__ import annotations

import subprocess
import sys
from typing import Any

from codex_own_pr._gh_cli import gh_executable


def _all_open_daemon_identity_mismatches_open_prs(repo_root: str) -> bool | None:
    """Return True iff an ``--all-open`` daemon's resolved identity
    does not match any visible open PR's branch-owner prefix. Returns
    None when the probe could not verify identity coverage (e.g. ``gh``
    auth/access/rate-limit failure), in which case the caller MUST
    fail-closed unless the operator passed ``--allow-idle-on-foreign``
    (hstack#442 MEDIUM follow-up — silent degrade-open re-enabled the
    silent-idle mode this PR is closing). Side effect: prints a loud
    stderr diagnostic naming the foreign PRs AND the actionable
    remediations (``--multi-agent`` or per-agent daemons).
    """
    return _warn_if_all_open_daemon_identity_mismatches_open_prs(repo_root)


def _attach_refs_with_ultramerge_labels(
    *, repo_root: str, refs: list[int], running_pid: int
) -> None:
    """Apply durable ultramerge labels before attaching refs to a live daemon.

    A running daemon's process env cannot be mutated in place. When an
    operator runs ``daemon start --ultramerge <pr>`` against an already-
    running daemon, the only durable signal the worker can reliably
    observe is the PR label itself. Refuse the attach if any label
    cannot be confirmed, otherwise the command would report success
    while the target PR still runs under normal HIGH-blocking rules.
    """
    from codex_own_pr._daemon_try_launch import _apply_ultramerge_label

    failed: list[int] = []
    for ref in refs:
        if not _apply_ultramerge_label(pr_number=ref, repo_root=repo_root):
            failed.append(ref)
    if failed:
        failed_text = ", ".join(str(ref) for ref in failed)
        print(
            "Daemon already running with PID "
            f"{running_pid}; could not guarantee the durable "
            f"'ultramerge' label on PR(s) {failed_text}. "
            "Those refs were NOT attached because a failed label add "
            "would silently run them under normal HIGH-blocking rules. "
            "Fix gh/label permissions or restart after resolving the "
            "label issue.",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _warn_if_all_open_daemon_identity_mismatches_open_prs(
    repo_root: str,
) -> bool | None:
    """Loud stderr warning when an ``--all-open`` daemon's resolved
    identity does not match any visible open PR's branch-owner prefix.

    Returns:
      * True  — confirmed mismatch (every visible PR is foreign).
      * False — confirmed match (at least one PR's branch-owner prefix
        equals the daemon's identity, or no open PRs at all so there
        is nothing to mismatch).
      * None  — probe failure, could not verify (gh CLI missing,
        timeout, auth/access/rate-limit failure, unparseable JSON).
        Callers MUST fail-closed on None unless the operator passed
        ``--allow-idle-on-foreign`` so a probe outage cannot silently
        re-enable the foreign-only silent-idle mode hstack#442 closes.

    Without this probe the daemon silently idles: its persisted
    ``watch_refs.json`` stays empty, the live enumeration finds open
    PRs but each one is skipped via the cross-agent boundary check,
    and the operator only discovers the mismatch by tailing the log
    for ``cross_agent_pr_skip`` lines or noticing nothing is being
    worked. hstack#391 — observed live in a hstack worktree where
    daemon identity resolved to ``shorten`` while every open PR's
    branch was ``codex/...`` or ``medium-followup-...``.
    """
    from codex_own_pr.state import (
        normalize_agent_identity,
        resolve_daemon_agent,
    )

    # Pass ``default=""`` so the resolver returns empty (instead of the
    # historical ``"codex"`` last-resort fallback) when no explicit
    # identity is configured. Without this, a fresh repo with no
    # ``.hstack.yaml`` agents and no ``OWN_PR_DAEMON_AGENT`` would get
    # ``my_agent == "codex"`` and the cross-agent boundary check would
    # falsely accept any open ``codex/...`` branch as a match — letting
    # ``--all-open`` daemon start without proving its identity matches
    # the actual daemon (round-1 review MEDIUM on hstack#482).
    my_agent = normalize_agent_identity(resolve_daemon_agent(repo_root, default="") or "")
    if not my_agent:
        # hstack#480: identity unresolvable → tri-state ``None`` so the
        # caller fails closed unless ``--allow-idle-on-foreign`` was
        # passed. Returning False here previously collapsed the tri-
        # state to bi-state ("verified compatible" AND "unresolvable"
        # both mapped to False) and let an ``--all-open`` daemon start
        # without proving its identity matched any open PR's branch-
        # owner prefix — violating the cross-agent boundary contract
        # introduced for hstack#320 / hstack#462 blocker 3.
        _print_unresolvable_identity(repo_root)
        return None
    prs = _open_pr_heads_or_none(my_agent)
    if prs is None:
        return None
    if not prs:
        return False  # No open PRs at all → no mismatch to flag
    visible = [(int(pr["number"]), pr.get("headRefName", "")) for pr in prs]
    foreign = _foreign_open_prs(repo_root, my_agent, visible)
    if foreign is None:
        return None
    if len(foreign) < len(visible):
        return False  # At least one PR matches; daemon will have work
    _print_all_foreign_warning(my_agent, visible, foreign)
    return True


def _print_unresolvable_identity(repo_root: str) -> None:
    print(
        f"hstack#480: --all-open identity-mismatch probe could not "
        f"verify: resolve_daemon_agent() returned empty for "
        f"repo_root={repo_root!r}. The cross-agent boundary cannot "
        f"be enforced upfront because the daemon's own identity is "
        f"unknown. Likely causes (any one is enough): no ``daemon`` "
        f"mapping in this repo's ``.hstack.yaml`` agents block, "
        f"ambiguous worktree path that does not match any agent "
        f"slug in the configured roster, or no agent slugs "
        f"configured at all. Caller will fail-closed unless "
        f"``--allow-idle-on-foreign`` was passed; populate the "
        f"``daemon`` agent in ``.hstack.yaml`` (or set "
        f"``OWN_PR_DAEMON_AGENT`` in the environment) to resolve.",
        file=sys.stderr,
    )


def _gh_open_pr_list(my_agent: str) -> subprocess.CompletedProcess[str] | None:
    """``gh pr list --state open --json number,headRefName``; ``None`` after a probe-failure diagnostic."""
    import subprocess as _subprocess

    try:
        return _subprocess.run(
            [
                gh_executable(), "pr", "list",
                "--state", "open",
                "--json", "number,headRefName",
                "--limit", "100",
            ],
            capture_output=True, text=True, timeout=15, check=True,
        )
    except (FileNotFoundError, _subprocess.TimeoutExpired, _subprocess.CalledProcessError) as exc:
        print(_gh_list_failure_message(exc, my_agent), file=sys.stderr)
        return None


def _gh_list_failure_message(exc: Exception, my_agent: str) -> str:
    if isinstance(exc, FileNotFoundError):
        return (
            f"hstack#391: --all-open identity-mismatch probe could not "
            f"verify: `gh` CLI not found on PATH ({exc!s}). Caller "
            f"will fail-closed unless ``--allow-idle-on-foreign`` was "
            f"passed; identity '{my_agent}' could not be verified "
            f"against open PRs upfront."
        )
    if isinstance(exc, subprocess.TimeoutExpired):
        return (
            f"hstack#391: --all-open identity-mismatch probe could not "
            f"verify: `gh pr list` timed out after {exc.timeout}s. "
            f"Network or GitHub-side latency prevented the upfront "
            f"identity-mismatch check. Caller will fail-closed unless "
            f"``--allow-idle-on-foreign`` was passed; identity "
            f"'{my_agent}' could not be verified upfront."
        )
    assert isinstance(exc, subprocess.CalledProcessError)
    return (
        f"hstack#391: --all-open identity-mismatch probe could not "
        f"verify: `gh pr list` exited rc={exc.returncode} "
        f"(stderr: {(exc.stderr or '').strip()[:200]!r}). Likely "
        f"causes: expired auth (`gh auth status`), missing repo "
        f"access, or rate limit. Caller will fail-closed unless "
        f"``--allow-idle-on-foreign`` was passed; identity "
        f"'{my_agent}' could not be verified against open PRs "
        f"upfront."
    )


def _open_pr_heads_or_none(my_agent: str) -> list[dict[str, Any]] | None:
    """``gh pr list`` open PRs (number, headRefName); ``None`` after a probe-failure diagnostic."""
    import json as _json

    result = _gh_open_pr_list(my_agent)
    if result is None:
        return None
    try:
        prs = _json.loads(result.stdout)
    except _json.JSONDecodeError as exc:
        print(
            f"hstack#391: --all-open identity-mismatch probe could not "
            f"verify: `gh pr list` returned unparseable JSON: {exc!s}. "
            f"Caller will fail-closed unless "
            f"``--allow-idle-on-foreign`` was passed; identity "
            f"'{my_agent}' could not be verified against open PRs "
            f"upfront.",
            file=sys.stderr,
        )
        return None
    return prs


def _foreign_open_prs(
    repo_root: str, my_agent: str, visible: list[tuple[int, str]]
) -> list[tuple[int, str]] | None:
    """The visible PRs whose branch owner is not ``my_agent``; ``None`` when an owner cannot be resolved."""
    from codex_own_pr.state import resolve_head_ref_owner_identity

    foreign: list[tuple[int, str]] = []
    for number, head_ref in visible:
        head_owner = resolve_head_ref_owner_identity(head_ref, repo_root=repo_root)
        if head_owner is None:
            # hstack#465 round-2 MEDIUM follow-up: branch-owner
            # resolution failure leaves identity coverage unverified
            # for this PR. Returning False here would falsely report a
            # confirmed-clean state and bypass the new fail-closed
            # path in cmd_daemon_start, re-enabling exactly the silent-
            # idle mode hstack#442 closes (a `medium-followup-from-407`
            # PR whose parent lookup times out would let the daemon
            # start and only fail at the cross-agent boundary later).
            # Return None instead so the caller fails closed unless
            # ``--allow-idle-on-foreign`` was explicitly passed.
            print(
                f"hstack#465: --all-open identity-mismatch probe could "
                f"not verify PR #{number} (head={head_ref!r}): "
                f"resolve_head_ref_owner_identity() returned None. "
                f"Caller will fail-closed unless "
                f"``--allow-idle-on-foreign`` was passed; identity "
                f"coverage for the open PR set is incomplete.",
                file=sys.stderr,
            )
            return None
        if head_owner != my_agent:
            foreign.append((number, head_ref))
    return foreign


def _print_all_foreign_warning(my_agent: str, visible: list[tuple[int, str]], foreign: list[tuple[int, str]]) -> None:
    print(
        f"⚠️ hstack#391: --all-open daemon identity '{my_agent}' "
        f"matches NONE of the {len(visible)} open PR(s) by branch-"
        f"owner prefix; the daemon will start but every open PR "
        f"will be skipped via the cross-agent boundary check. "
        f"Foreign branches:",
        file=sys.stderr,
    )
    for number, head_ref in foreign[:10]:
        print(f"    PR #{number}: head={head_ref}", file=sys.stderr)
    if len(foreign) > 10:
        print(f"    ... and {len(foreign) - 10} more", file=sys.stderr)
    print(
        "   To resolve: start the daemon from a worktree whose "
        "identity matches the branches you intend to own (e.g. "
        "``worktree-claim.sh claim <agent>`` with the right "
        "agent slug), or pass explicit PR refs instead of "
        "--all-open.",
        file=sys.stderr,
    )

