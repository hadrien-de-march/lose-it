"""Which repo a transcript line belongs to, from its ``cwd`` (first matching rule wins)."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path

from claude_usage_burn_model import BurnError

#: git's own words (LC_ALL=C) for the two answers that mean "no origin here", not a failure.
ABSENT_ORIGIN_MARKERS = ("not a git repository", "No such remote")
WORKTREE_RE = re.compile(r"/(?:Claude|Codex)Worktrees/([^/]+)/[^/]+")
MKTEMP_RE = re.compile(r"^tmp\.[A-Za-z0-9]+$")  # one bucket for every mktemp -d scratch dir
ACTIONS_RE = re.compile(r"/_work/([^/]+)/\1(?:/|$)")


def _repo_from_url(url: str) -> str:
    name = url.strip().rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    return name.removesuffix(".git").lower()


def git_origin_repo(cwd: str) -> str:
    """Basename of ``git remote get-url origin`` for a local checkout; "" when it is not one or has no origin.

    Only those two answers mean absence (read under ``LC_ALL=C``). Any other git failure, such as a permission
    error or a corrupt config, raises :class:`BurnError` naming the cwd and the cause, instead of quietly
    attributing the usage to ``other`` (#3373).
    """
    if not cwd or not Path(cwd).is_dir():
        return ""
    proc = subprocess.run(
        ["git", "-C", cwd, "remote", "get-url", "origin"], capture_output=True, text=True, check=False, timeout=10,
        env={**os.environ, "LC_ALL": "C"},
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return _repo_from_url(proc.stdout)
    if any(marker in proc.stderr for marker in ABSENT_ORIGIN_MARKERS):
        return ""
    raise BurnError(f"git remote get-url origin failed in {cwd} (exit {proc.returncode}): {proc.stderr.strip()[-300:]}")


def repo_of(cwd: str, pr_repo: str, rules: list[tuple[str, str]], local: bool) -> str:
    """Repo name: prRepository, worktree layout, Actions workspace, local git origin, config rules, else other."""
    if pr_repo:
        return pr_repo.rsplit("/", 1)[-1].lower()
    for pattern in (WORKTREE_RE, ACTIONS_RE):
        found = pattern.search(cwd)
        if found:
            return found.group(1).lower()
    origin = git_origin_repo(cwd) if local else ""
    if origin:
        return origin
    for glob, repo in rules:
        if fnmatch.fnmatch(cwd, glob):
            return repo.lower()
    last = cwd.rstrip("/").rsplit("/", 1)[-1] or "no cwd"
    return f"other ({'tmp' if MKTEMP_RE.match(last) else last})"
