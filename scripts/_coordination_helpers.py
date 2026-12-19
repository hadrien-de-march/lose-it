"""Helpers for ``coordination_fragments.py``.

Split out so the CLI module stays focused on argparse + dispatch. The
helpers fall into two groups:

* Local-fragment plumbing: repo-root discovery, fragment-name validation,
  body classification, and a small "first non-empty line" picker shared
  by ``--list`` and ``--list-remote``.
* Remote-fragment plumbing: ``gh_json_result`` resolves PR heads; shared
  Git-object readers verify every claim and publish reusable scan receipts.

The CLI script is invoked as ``python3 scripts/coordination_fragments.py``,
so its directory is on ``sys.path`` and ``from _coordination_helpers
import ...`` resolves to this sibling module.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from _coordination_git import RemoteListFailure as _RemoteListFailure
from _coordination_git import validate_url
from _coordination_remote import scan_remote_fragments

FRAGMENT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.md$")


def repo_root_default() -> Path:
    """Walk up from the script location to find the repo root.

    Falls back to ``Path.cwd()`` when the script is not inside a
    recognizable repo (e.g. running tests from a tmp dir).
    """
    here = Path(__file__).resolve()
    for candidate in (here.parent, *here.parents):
        if (candidate / ".git").exists() or (candidate / "coordination").is_dir():
            return candidate
    return Path.cwd()


def fragment_paths(fragments_dir: Path) -> list[Path]:
    """Return every regular file under fragments_dir except README.md."""
    if not fragments_dir.exists():
        raise SystemExit(
            f"coordination_fragments: fragments directory not found at {fragments_dir}"
        )
    if not fragments_dir.is_dir():
        raise SystemExit(
            f"coordination_fragments: fragments path is not a directory: {fragments_dir}"
        )
    paths: list[Path] = []
    for path in sorted(fragments_dir.iterdir()):
        if not path.is_file():
            raise SystemExit(
                "coordination_fragments: unexpected non-file entry under "
                f"{fragments_dir}: {path.name}"
            )
        if path.name.lower() == "readme.md":
            continue
        paths.append(path)
    return paths


def classify_fragment(path: Path) -> tuple[str, str] | tuple[None, str]:
    """Return ``(slug, body)`` for a valid fragment, or
    ``(None, reason)`` for a malformed one."""
    if not FRAGMENT_NAME_RE.match(path.name):
        return (
            None,
            "filename must match '<slug>.md' (kebab-case slug, only "
            "letters/digits/dash/underscore/dot allowed before the .md)",
        )
    body = path.read_text(encoding="utf-8").rstrip("\n")
    if not body.strip():
        return (None, "fragment body is empty")
    slug = path.name[: -len(".md")]
    return slug, body


def first_non_empty_line(body: str) -> str:
    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if stripped:
            return stripped
    return ""


def gh_json_result(args: list[str]) -> tuple[object | None, subprocess.CompletedProcess[str]]:
    """Run a gh command expected to produce JSON; return the parsed
    payload (or ``None``) alongside the raw completed process so the
    caller can distinguish 404 from auth/rate-limit/operator errors.
    """
    result = subprocess.run(["gh", *args], capture_output=True, text=True)
    if result.returncode != 0 or not result.stdout.strip():
        return None, result
    try:
        return json.loads(result.stdout), result
    except json.JSONDecodeError:
        return None, result


def list_remote_fragments(pr_limit: int) -> int:
    """Cross-branch view: enumerate open PRs via ``gh pr list`` and
    fetch each branch's ``coordination/current_actions.d/`` fragments
    from immutable Git objects fetched in bulk.

    Why this exists: per-branch fragments solve the merge-conflict
    cost of the old shared ``CURRENT_ACTIONS.md`` board, but a fragment
    on Agent A's open PR branch is invisible to Agent B's local
    ``--list`` until A's PR merges. The old shared file had the same
    limitation (claims only landed in main on merge), but the user
    wanted strictly better than parity. ``--list-remote`` provides
    the previously-missing live-claim view by reading from each open
    PR's branch directly.

    Skips fork-based ("isCrossRepository") PRs because the Git
    transport requires access to the head repo and we cannot assume
    local credentials can read the fork.
    """
    try:
        if pr_limit < 1:
            raise _RemoteListFailure("coordination_fragments: --remote-pr-limit must be positive.")
        repo_name = _resolve_repo_name()
        prs = _fetch_open_prs(repo_name, pr_limit)
        if not prs:
            print(f"coordination_fragments: no open PRs on {repo_name}.")
            return 0
        _warn_if_pr_list_truncated(len(prs), pr_limit)
        found_any, skipped_forks = _print_all_pr_fragments(repo_name, prs, pr_limit)
    except _RemoteListFailure as failure:
        print(failure.message, file=sys.stderr)
        if failure.stderr.strip():
            print(failure.stderr.strip(), file=sys.stderr)
        return 2
    if not found_any:
        print(
            f"coordination_fragments: no fragments found across {len(prs)} "
            f"open PR(s) on {repo_name}"
            + (f" (skipped {skipped_forks} fork PR(s))." if skipped_forks else ".")
        )
    return 0


def _resolve_repo_name() -> str:
    repo_full = subprocess.run(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        capture_output=True, text=True,
    )
    if repo_full.returncode != 0 or not repo_full.stdout.strip():
        raise _RemoteListFailure(
            "coordination_fragments: --list-remote requires `gh repo view` to "
            "succeed; ensure gh is installed, authenticated, and run from "
            "inside the consuming repo.",
            repo_full.stderr,
        )
    return repo_full.stdout.strip()


def _fetch_open_prs(repo_name: str, pr_limit: int) -> list[object]:
    prs, pr_list_result = gh_json_result([
        "pr", "list", "--state", "open", "--limit", str(pr_limit),
        "--json", "number,headRefName,headRefOid,isCrossRepository",
    ])
    if prs is None:
        raise _RemoteListFailure(
            "coordination_fragments: --list-remote: `gh pr list` failed "
            f"or produced no JSON for {repo_name}.",
            pr_list_result.stderr,
        )
    if not isinstance(prs, list):
        raise _RemoteListFailure(
            "coordination_fragments: --list-remote: unexpected gh pr list shape."
        )
    return prs


def _warn_if_pr_list_truncated(pr_count: int, pr_limit: int) -> None:
    # Detect that the gh pr list cap was hit and surface it loudly —
    # claims on PR #(limit+1) and beyond would otherwise silently
    # disappear from the cross-branch view, breaking the coordination
    # contract this tool exists to provide. Bumping the default doesn't
    # solve the class; an explicit warning when output may be truncated
    # is correct (operator can re-run with --remote-pr-limit larger).
    if pr_count >= pr_limit:
        print(
            f"coordination_fragments: --list-remote: gh pr list returned "
            f"exactly {pr_count} PRs, equal to the configured "
            f"--remote-pr-limit ({pr_limit}). Open-PR set may be "
            "truncated — claims on later PRs are missing from the view. "
            f"Re-run with --remote-pr-limit={pr_limit * 2} (or higher) "
            "to confirm complete coverage.",
            file=sys.stderr,
        )


def _print_all_pr_fragments(repo_name: str, prs: list[object], pr_limit: int = 100) -> tuple[bool, int]:
    payload, result = gh_json_result(["repo", "view", repo_name, "--json", "url"])
    if not isinstance(payload, dict):
        raise _RemoteListFailure(
            f"coordination_fragments: cannot resolve repository URL for {repo_name}.", result.stderr
        )
    remote = validate_url(repo_name, payload.get("url"))
    return scan_remote_fragments(repo_name, remote, prs, pr_limit)
