"""Where ``session_review.py`` runs: the checkout, its branch and head, main's files, and who owns the branch."""

from __future__ import annotations

import os
import posixpath
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from session_review_check_tests import tests_wait
from session_review_git import GitReadError, PinnedDiff, blob, merge_base, neutral_repo
from session_review_policy import RENDERED, Settings, UnknownKey, load_settings, with_rendered

SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
MAIN = "main"
CONFIG = ".hstack.yaml"
LINK = "120000"
_REMOTE = re.compile(r"github\.com[:/]+(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class Refused(RuntimeError):
    """The command does not apply here; the message says what to do."""


@dataclass(frozen=True)
class Here:
    """The checkout a command runs in. ``main_sha`` is the main read for rules and settings, ``base`` the merge base."""

    root: Path
    repo: str
    branch: str
    head: str
    main_sha: str
    base: str
    remote_head: str
    session_id: str


def _git(root: Path, *args: str) -> str:
    """git with the user's own configuration, for what needs a login or the checkout's state."""
    done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False, timeout=300)
    if done.returncode:
        raise GitReadError(f"git {' '.join(args[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout.strip()


def repo_name(root: Path) -> str:
    """``owner/name`` of the checkout's origin."""
    remote = _REMOTE.search(_git(root, "remote", "get-url", "origin"))
    if remote is None:
        raise Refused("origin is not a GitHub repository")
    return remote["repo"]


def checkout_root(start: Path | None = None) -> Path:
    """The top folder of the checkout a command runs in."""
    return Path(_git(start or Path.cwd(), "rev-parse", "--show-toplevel"))


def this_session() -> str:
    """The id of the Claude Code session that runs the command."""
    session = os.environ.get(SESSION_ENV, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,80}", session):
        raise Refused(f"${SESSION_ENV} names no session: run this from a Claude Code session")
    return session


def fetch_main(root: Path, *refs: str) -> str:
    """Main as GitHub has it now, with the objects of *refs*; its commit id."""
    _git(root, "fetch", "--quiet", "--no-tags", "origin", f"+refs/heads/{MAIN}:refs/remotes/origin/{MAIN}", *refs)
    return _git(root, "rev-parse", f"refs/remotes/origin/{MAIN}")


def remote_head(root: Path, branch: str) -> str:
    """The commit GitHub has on *branch*, empty when it has no such branch."""
    listed = _git(root, "ls-remote", "origin", f"refs/heads/{branch}").split()
    return listed[0] if listed else ""


def here_now(fetch: bool = True, start: Path | None = None) -> Here:
    """The checkout of the current folder; ``fetch=False`` reads local state only, for ``push-ready``."""
    root = checkout_root(start)
    repo, branch = repo_name(root), _git(root, "rev-parse", "--abbrev-ref", "HEAD")
    head = _git(root, "rev-parse", "HEAD")
    if not fetch:
        return Here(root, repo, branch, head, "", "", "", os.environ.get(SESSION_ENV, ""))
    if branch in (MAIN, "HEAD"):
        raise Refused(f"HEAD is on {branch}: check out the pull request's branch")
    if _git(root, "status", "--porcelain", "--untracked-files=no"):
        raise Refused("the checkout has uncommitted changes, and only a committed head is reviewed: commit first")
    session, main_sha = this_session(), fetch_main(root)
    return Here(root, repo, branch, head, main_sha, merge_base(root, main_sha, head), remote_head(root, branch),
                session)


def main_text(here: Here, path: str) -> str:
    """A file of main, following symbolic links inside the repository; one that is not there raises."""
    with neutral_repo(here.root) as repo:
        for _hop in range(5):
            listed = repo.git("ls-tree", here.main_sha, "--", path).split()
            content = blob(repo, here.main_sha, path)
            if not listed or content is None:
                raise GitReadError(f"main has no {path}")
            if listed[0].decode() != LINK:
                return content.decode("utf-8")
            path = posixpath.normpath(posixpath.join(posixpath.dirname(path), content.decode("utf-8")))
    raise GitReadError(f"main's {path} is a chain of links")


def settings_at(here: Here) -> Settings:
    """``review.session`` as main declares it. This code is the branch's: it may be older than a key of main."""
    try:
        settings = load_settings(main_text(here, CONFIG), f"main's {CONFIG}")
    except UnknownKey as error:
        if here.base == here.main_sha:
            raise
        raise Refused(f"this branch is older than main's setting: take main in (git merge origin/main), then run "
                      f"prepare again ({error})") from error
    with neutral_repo(here.root) as repo:
        listed = repo.git("ls-tree", here.main_sha, "--", RENDERED).strip()
    return with_rendered(settings, main_text(here, RENDERED)) if listed else settings


def tests_first(here: Here, diff: PinnedDiff, settings: Settings) -> bool:
    """Whether the review job will ask for the tests of this change before the merge, as main says now."""
    return tests_wait([change.path for change in diff.changes], main_text(here, CONFIG), settings)


def local_settings(root: Path) -> Settings:
    """The settings of main as this checkout last fetched it, for a command that follows every push:
    off when main has no such file. A main that cannot be read raises: it is no answer about the setting."""
    main = f"refs/remotes/origin/{MAIN}"
    if not _git(root, "ls-tree", main, "--", CONFIG):
        return Settings()
    return load_settings(_git(root, "show", f"{main}:{CONFIG}"), f"main's {CONFIG}")


def owner_problem(here: Here) -> str:
    """Why this session does not own the branch, empty when it does.

    A branch GitHub does not have yet is this checkout's own. For one that is there, the record of its last push must
    name this session, and that push must be part of this head.
    """
    if not here.remote_head:
        return ""
    from pr_push_evidence import repo_identity
    from pr_push_record import attribute

    if subprocess.run(["git", "-C", str(here.root), "merge-base", "--is-ancestor", here.remote_head, here.head],
                      capture_output=True, check=False, timeout=60).returncode:
        return f"the branch on GitHub is at {here.remote_head[:12]}, which is not in this head: merge it first"
    key = repo_identity(f"https://github.com/{here.repo}")  # a push is recorded under host/owner/name
    found = attribute(repo=key, branch=here.branch, head_sha=here.remote_head, start=here.root)
    if found.state != "OWN" and here.remote_head != here.head:
        return (f"the head on GitHub ({here.remote_head[:12]}) is not your commit ({here.head[:12]}) yet: if its push "
                "still waits, wait for it, then run this again. With no push on its way, this session does not own the "
                f"branch and the server reviews it: {found.reason}")
    if found.state != "OWN":
        return (f"this session does not own the branch, so the server reviews it: {found.reason} If the work is yours: "
                "make a new commit, push it with scripts/pr-push.sh from this session, and prepare again. Pushing the "
                "same commit again records nothing.")
    return ""
