#!/usr/bin/env python3
"""Create a corrective revert PR for a merged pull request.

OPERATOR-INVOKED ONLY (no auto-reverts of merged work, operator directive
2026-07-14): a merge that slipped a procedural gate is re-verified IN PLACE
(rerun the real checks on the merged SHA) and any remaining genuine defect is
escalated with a ``USER DECISION REQUIRED:`` PR comment — it is NOT
auto-reverted. This script refuses to run unless ``--operator-requested`` is
passed, attesting the operator explicitly requested the revert or confirmed a
production breakage. The revert PR it opens goes through the normal CI +
review gates; nothing is pushed to ``main`` directly.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_REASON = "Operator-requested revert of a defective merge."
OPERATOR_FLAG = "--operator-requested"


def _usage() -> str:
    return (
        "Usage: python3 scripts/revert_bad_pr_merge.py --operator-requested "
        "<pr-number-or-url> [reason]\n\n"
        "Creates a corrective branch from origin/main, reverts the merged PR's merge\n"
        "commit, pushes the branch, and opens a revert PR through the normal gates.\n\n"
        "OPERATOR-INVOKED ONLY (no auto-reverts of merged work, operator directive\n"
        "2026-07-14): a merge that slipped a procedural gate is re-verified IN PLACE\n"
        "and any remaining genuine defect is escalated with a 'USER DECISION\n"
        "REQUIRED:' PR comment. Run this script only on the operator's explicit\n"
        "request or an operator-confirmed production breakage, and pass\n"
        "--operator-requested to attest that."
    )


def _require_command(name: str) -> None:
    if shutil.which(name) is None:
        raise SystemExit(f"Missing required command: {name}")


def _normalize_pr_ref(token: str) -> str:
    stripped = token.removeprefix("#")
    if stripped.isdigit():
        return stripped
    parsed = urlparse(token)
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme == "https"
        and parsed.netloc == "github.com"
        and len(parts) >= 4
        and parts[2] == "pull"
        and parts[3].isdigit()
    ):
        return parts[3]
    raise SystemExit(f"Unsupported PR reference: {token}")


def _run(*args: str, capture_output: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        check=True,
        capture_output=capture_output,
        text=True,
    )


def _parent_count(commit: str) -> int:
    line = _run("git", "rev-list", "--parents", "-n", "1", commit, capture_output=True).stdout
    return max(len(line.split()) - 1, 0)


def _called_process_detail(exc: subprocess.CalledProcessError) -> str:
    if exc.stderr:
        return exc.stderr.strip()
    if exc.stdout:
        return exc.stdout.strip()
    return str(exc)


def _cleanup_revert_worktree(worktree_dir: Path) -> None:
    cleanup_steps = (
        ("detach temporary revert worktree", ("git", "-C", str(worktree_dir), "switch", "--detach")),
        ("remove temporary revert worktree", ("git", "worktree", "remove", "--force", str(worktree_dir))),
    )
    for label, args in cleanup_steps:
        try:
            _run(*args, capture_output=True)
        except subprocess.CalledProcessError as exc:
            print(
                f"Cleanup of temporary revert worktree failed while trying to {label}: "
                f"{_called_process_detail(exc)}",
                file=sys.stderr,
            )
    if worktree_dir.exists():
        try:
            worktree_dir.rmdir()
        except OSError as exc:
            print(
                f"Temporary revert worktree remains at {worktree_dir}: {exc}",
                file=sys.stderr,
            )


def main(argv: list[str]) -> int:
    positional = _operator_positional_args(argv)
    if isinstance(positional, int):
        return positional

    for command in ("git", "gh", "python3"):
        _require_command(command)

    pr_number = _normalize_pr_ref(positional[0])
    reason = " ".join(positional[1:]) or DEFAULT_REASON

    pr_payload = json.loads(
        _run("gh", "pr", "view", pr_number, "--json", "state,title,url,mergeCommit,mergedAt,headRefOid",
             capture_output=True).stdout
    )
    pr_state = pr_payload.get("state") or ""
    merge_commit = ((pr_payload.get("mergeCommit") or {}).get("oid")) or ""
    if pr_state != "MERGED" or not merge_commit:
        print(
            f"PR #{pr_number} is not a merged PR with a revertible merge commit.",
            file=sys.stderr,
        )
        return 2
    _revert_through_pr(
        pr_number=pr_number,
        merge_commit=merge_commit,
        pr_title=pr_payload.get("title") or "",
        body=_revert_pr_body(merge_commit, pr_number, pr_payload.get("url") or "", reason),
    )
    return 0


def _revert_through_pr(*, pr_number: str, merge_commit: str, pr_title: str, body: str) -> None:
    """Push the revert from a throwaway ``origin/main`` worktree, open its PR, always clean the worktree up."""
    branch_name = f"revert/pr-{pr_number}-{merge_commit[:8]}"
    # Under the clone's host fetch lock, retrying only a lost ref-lock race (hstack#5742).
    _run(sys.executable, str(Path(__file__).resolve().parent / "git_fetch_locked.py"), "fetch", "origin", "main")
    worktree_dir = Path(tempfile.mkdtemp(prefix="revert-bad-pr-merge-"))
    try:
        _push_revert_branch(worktree_dir, merge_commit, branch_name)
        _open_revert_pr(pr_number=pr_number, branch_name=branch_name, pr_title=pr_title, body=body)
    finally:
        _cleanup_revert_worktree(worktree_dir)


def _operator_positional_args(argv: list[str]) -> list[str] | int:
    """The positional arguments of an operator-attested invocation, or the exit code to return."""
    if argv and argv[0] in {"-h", "--help"}:
        print(_usage())
        return 0
    if not argv:
        print(_usage(), file=sys.stderr)
        return 2
    if OPERATOR_FLAG not in argv:
        print(
            "REFUSED: revert PRs are operator-invoked only (no auto-reverts of merged "
            "work, operator directive 2026-07-14). A merge that slipped a procedural "
            "gate is re-verified IN PLACE (rerun the real checks on the merged SHA) "
            "and any remaining genuine defect is escalated with a 'USER DECISION "
            f"REQUIRED:' PR comment — not auto-reverted. Re-run with {OPERATOR_FLAG} "
            "only on the operator's explicit request or an operator-confirmed "
            "production breakage.",
            file=sys.stderr,
        )
        return 2
    positional = [token for token in argv if token != OPERATOR_FLAG]
    if not positional:
        print(_usage(), file=sys.stderr)
        return 2
    return positional


def _push_revert_branch(worktree_dir: Path, merge_commit: str, branch_name: str) -> None:
    """Revert ``merge_commit`` on a detached ``origin/main`` worktree and push it as ``branch_name``."""
    _run("git", "worktree", "add", "--detach", str(worktree_dir), "origin/main")
    revert_args = ["git", "-C", str(worktree_dir), "revert", "--no-edit"]
    if _parent_count(merge_commit) > 1:
        revert_args.extend(["-m", "1"])
    revert_args.append(merge_commit)
    _run(*revert_args)
    _run("git", "-C", str(worktree_dir), "push", "-u", "origin", f"HEAD:refs/heads/{branch_name}")


def _revert_pr_body(merge_commit: str, pr_number: str, pr_url: str, reason: str) -> str:
    return (
        f"Reverts merge commit `{merge_commit}` from PR #{pr_number}.\n\n"
        f"Original PR: {pr_url}\n"
        f"Reason: {reason}\n\n"
        "Per repo policy (no auto-reverts of merged work, operator directive "
        "2026-07-14), this revert was explicitly operator-requested and goes "
        "through the normal PR gates; the underlying work continues on a "
        "corrective PR until it lands correctly.\n"
    )


def _open_revert_pr(*, pr_number: str, branch_name: str, pr_title: str, body: str) -> None:
    """Open the revert PR through the normal gates; the body travels in a temp file removed afterwards."""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        body_file = Path(handle.name)
        handle.write(body)
    try:
        _run(
            "gh",
            "pr",
            "create",
            "--base",
            "main",
            "--head",
            branch_name,
            "--title",
            f"Revert bad merge of PR #{pr_number}: {pr_title}",
            "--body-file",
            str(body_file),
        )
    finally:
        body_file.unlink(missing_ok=True)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
