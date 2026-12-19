"""The ``--apply`` half of ``conflict_autoresolve``: owner checks, the merge commit, and the leased push by sha.

Ported from lose-it ``scripts/conflict_autoresolve.py`` (its apply path), where the resolver pushed the
merge of three PRs that sat DIRTY on 2026-12-07 only because both sides appended to the same append-only file.

The caller has already planned the PR TWICE, once exactly as ``--dry-run`` does and once in its own checkout, and
refused unless both plans are equal. This module then refuses while a live writer lease holds the PR or its owner
was active within the last hour (``pr_ownership_cli.py --idle-takeover-check``, the take-over clock), merges main
into the PR head in a THROWAWAY worktree (a merge commit: never a rebase, never a force push), writes the planned
files, re-checks them (and, when the base opts in, that the merge commit's alembic chain keeps one head: plan row
b3c), and pushes that commit BY SHA under ``pr-writer-lease.py run --owner conflict-autoresolve``
through ``conflict_autoresolve_push.py``. Every helper runs from THIS resolver's own scripts directory
(:data:`TRUSTED_SCRIPTS`) with the resolver's checkout as its working directory and ``--repo-root``: the merged
worktree, whose files the PR author controls, is only where git writes the merge, and nothing in it is executed.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Final

from conflict_autoresolve_alembic import alembic_refusal
from conflict_autoresolve_git import GitUnreadableError, git
from conflict_autoresolve_plan import Plan

LEASE_OWNER: Final = "conflict-autoresolve"
#: The resolver's own scripts directory: the lease, ownership and push helpers run from HERE, never the PR's.
TRUSTED_SCRIPTS: Final = Path(__file__).resolve().parent
NO_LEASE_MARKER: Final = "no active pr writer lease"
#: No hook runs in the throwaway worktree: a relative ``core.hooksPath`` would resolve INSIDE the PR's tree, so
#: EVERY git call there (checkout, merge, diff, add, commit, reads) goes through :func:`wgit` or carries this.
NO_HOOKS: Final = ("-c", "core.hooksPath=/dev/null")
#: ``conflict_autoresolve_push.py``'s exit code when it refused BEFORE pushing (the branch moved, a foreign parent).
PUSH_REFUSED: Final = 3

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


class ApplyRefusedError(Exception):
    """Nothing was pushed and the PR is its owner's (exit 3): the leased push helper refused before pushing, or the
    merge commit leaves the alembic chain with more than one head. The message names the PR and why."""


def wgit(worktree: Path, *args: str) -> str:
    """A git call in the throwaway worktree, with every hook off."""
    return git(worktree, *NO_HOOKS, *args)


def run_merge(worktree: Path, main: str) -> subprocess.CompletedProcess[str]:
    """``git merge --no-commit`` of ``main``: exit 1 with conflicts is the expected outcome, so it is not checked."""
    return subprocess.run(["git", "-C", str(worktree), *NO_HOOKS, "-c", "rerere.enabled=false", "merge", "--no-ff",
                           "--no-commit", main], capture_output=True, text=True, check=False)


def helper(name: str) -> str:
    """The absolute path of a resolver helper in :data:`TRUSTED_SCRIPTS`."""
    return str(TRUSTED_SCRIPTS / name)


def owner_refusal(repo: Path, pr: int, runner: Runner) -> str | None:
    """A live writer lease, or an owner active within the 1 h clock, keeps the resolver's hands off the PR."""
    lease = runner([sys.executable, helper("pr-writer-lease.py"), "status", "--repo-root", str(repo), str(pr)], repo)
    if lease.returncode == 0:
        return f"PR #{pr} has a LIVE writer lease; its holder owns the merge: {lease.stdout.strip()[:300]}"
    if lease.returncode != 1 or NO_LEASE_MARKER not in lease.stdout.lower():
        return (f"PR #{pr}: the writer lease is unreadable (pr-writer-lease.py status exit {lease.returncode}): "
                f"{(lease.stdout + lease.stderr).strip()[:300]}")
    idle = runner([sys.executable, helper("pr_ownership_cli.py"), str(pr), "--idle-takeover-check"], repo)
    if idle.returncode != 0:
        return (f"PR #{pr}'s owner is not provably idle past 1 h (pr_ownership_cli.py exit {idle.returncode}): "
                f"{(idle.stdout + idle.stderr).strip()[-400:]}")
    sys.stdout.write(idle.stdout)  # an allowed takeover keeps its diagnostics (an UNKNOWN attribution)
    sys.stderr.write(idle.stderr)
    return None


def _commit_message(branch: str, plan: Plan) -> str:
    rules = "\n".join(f"- {file.path}: {file.rule}" for file in plan.files)
    return (f"Merge main into {branch}: append-only union (conflict-autoresolve)\n\n"
            f"main {plan.main} merged into {plan.head}; every conflict was in a registered append-only file and\n"
            f"was resolved by its rule, then checked by the file's validator:\n{rules}\n")


def _merge_in(worktree: Path, pr: int, branch: str, plan: Plan) -> None:
    """``git merge`` main into the head; it must conflict on EXACTLY the planned paths, never more or fewer."""
    proc = run_merge(worktree, plan.main)
    unmerged = set(wgit(worktree, "diff", "--name-only", "--diff-filter=U", "-z").split("\0")) - {""}
    planned = {file.path for file in plan.files}
    if proc.returncode != 1 or unmerged != planned:
        raise GitUnreadableError(f"PR #{pr}: `git merge` in the throwaway worktree conflicted on {sorted(unmerged)} "
                                 f"(exit {proc.returncode}), the plan on {sorted(planned)}; nothing is pushed. "
                                 f"git said: {(proc.stderr + proc.stdout).strip()[-600:]}")
    for file in plan.files:
        (worktree / file.path).write_text(file.text, encoding="utf-8")
    wgit(worktree, "add", "--", *sorted(planned))
    wgit(worktree, "commit", "--quiet", "-m", _commit_message(branch, plan))


def _verify_commit(worktree: Path, pr: int, plan: Plan) -> str:
    """The commit's parents are (PR head, main) and every planned file holds exactly the planned text."""
    parents = wgit(worktree, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if parents != [plan.head, plan.main]:
        raise GitUnreadableError(f"PR #{pr}: the merge commit's parents are {parents}, not the planned "
                                 f"[{plan.head}, {plan.main}]; nothing is pushed")
    for file in plan.files:
        if wgit(worktree, "show", f"HEAD:{file.path}") != file.text:
            raise GitUnreadableError(f"PR #{pr}: {file.path}: the committed text is not the planned union; "
                                     "nothing is pushed")
    return wgit(worktree, "rev-parse", "HEAD").strip()


def alembic_gate(repo: Path, pr: int, plan: Plan, sha: str) -> None:
    """With the base's opt-in, refuse a merge commit whose alembic chain is not ONE head, read from the resolver's
    checkout (the worktree shares its objects): nothing in the worktree runs."""
    if plan.alembic_versions_dir is None:
        return
    chain = alembic_refusal(repo, f"{sha}^{{tree}}", plan.alembic_versions_dir)
    if chain is not None:
        raise ApplyRefusedError(f"PR #{pr}: merge commit {sha} is not pushed: {chain}")


def leased_push_argv(repo: Path, pr: int, branch: str, plan: Plan, sha: str) -> list[str]:
    """The push of ``sha``: every path is the resolver's own (helpers and ``--repo-root``), never the worktree's."""
    return [sys.executable, helper("pr-writer-lease.py"), "run", "--repo-root", str(repo), "--owner", LEASE_OWNER,
            str(pr), "--", sys.executable, helper("conflict_autoresolve_push.py"), "--repo", str(repo),
            "--sha", sha, "--branch", branch, "--expect", plan.head]


def _merge_verify_push(repo: Path, worktree: Path, pr: int, branch: str, plan: Plan, runner: Runner) -> str:
    _merge_in(worktree, pr, branch, plan)
    sha = _verify_commit(worktree, pr, plan)
    alembic_gate(repo, pr, plan, sha)
    # Pushed by sha from the resolver's checkout: the worktree shares its object database, so the commit is there.
    push = runner(leased_push_argv(repo, pr, branch, plan, sha), repo)
    if push.returncode == PUSH_REFUSED:
        raise ApplyRefusedError(f"PR #{pr}: the leased push of {sha} to {branch} refused before pushing: "
                                f"{(push.stdout + push.stderr).strip()[-600:]}")
    if push.returncode != 0:
        raise GitUnreadableError(f"PR #{pr}: the leased push of {sha} to {branch} exited {push.returncode}: "
                                 f"{(push.stdout + push.stderr).strip()[-600:]}")
    sys.stdout.write(push.stdout)  # the push's own lines, a recorder WARNING included: never swallowed
    sys.stderr.write(push.stderr)
    return sha


def _remove_worktree(repo: Path, worktree: Path) -> str | None:
    """Why the throwaway worktree could not be removed, or ``None``. Its directory is deleted only once git has
    unregistered it."""
    try:
        git(repo, *NO_HOOKS, "worktree", "remove", "--force", str(worktree))
    except GitUnreadableError as exc:
        return f"git could not remove the throwaway worktree {worktree} (`git worktree prune` once it is gone): {exc}"
    try:
        shutil.rmtree(worktree.parent)
    except OSError as exc:
        return f"the scratch directory {worktree.parent} could not be removed: {exc}"
    return None


def _add_worktree(repo: Path, plan: Plan) -> Path:
    """Add the throwaway worktree in a fresh scratch directory. When ``git worktree add`` fails, the partly
    registered worktree is pruned and the scratch directory removed before the failure propagates."""
    worktree = Path(tempfile.mkdtemp(prefix="conflict-autoresolve-")) / "wt"
    try:
        git(repo, *NO_HOOKS, "worktree", "add", "--quiet", "--detach", str(worktree), plan.head)
    except BaseException as primary:
        for problem in _discard_failed_add(repo, worktree):
            primary.add_note(problem)
        raise
    return worktree


def _discard_failed_add(repo: Path, worktree: Path) -> list[str]:
    """What could not be cleaned after a failed add: the registration is force-removed when git holds it, else
    pruned once the directory is gone; the scratch directory is always deleted."""
    problems: list[str] = []
    removal_problem = _remove_worktree(repo, worktree)  # removes the directory too when it succeeds
    if removal_problem is not None:
        problems.append(removal_problem)
        try:
            if worktree.parent.exists():
                shutil.rmtree(worktree.parent)
        except OSError as exc:
            problems.append(f"the scratch directory {worktree.parent} could not be removed: {exc}")
        try:
            git(repo, *NO_HOOKS, "worktree", "prune")
        except GitUnreadableError as exc:
            problems.append(f"`git worktree prune` failed after a failed `git worktree add` of {worktree}: {exc}")
    return problems


def push_merge(repo: Path, pr: int, branch: str, plan: Plan, runner: Runner) -> str:
    """Merge, write, verify and push from a throwaway worktree that is always removed (a failed removal is
    reported, beside the primary failure when there is one). Returns the pushed merge commit's sha."""
    worktree = _add_worktree(repo, plan)
    try:
        sha = _merge_verify_push(repo, worktree, pr, branch, plan, runner)
    except BaseException as primary:
        problem = _remove_worktree(repo, worktree)
        if problem is not None:
            primary.add_note(problem)
        raise
    problem = _remove_worktree(repo, worktree)
    if problem is not None:
        raise GitUnreadableError(f"PR #{pr}: merge commit {sha} WAS PUSHED, but {problem}")
    return sha
