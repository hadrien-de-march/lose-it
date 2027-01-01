"""The ``--apply`` half of ``conflict_autoresolve``: owner checks, the merge commit kept locally, and the push command.

Ported from lose-it ``scripts/conflict_autoresolve.py`` (its apply path).

The caller has already planned the PR TWICE, once exactly as ``--dry-run`` does and once in its own checkout, and
refused unless both plans are equal. This module then refuses while a live writer lease holds the PR or its owner
was active within the last hour (``pr_ownership_cli.py --idle-takeover-check``, the take-over clock), merges main
into the PR head in a THROWAWAY worktree (a merge commit: never a rebase), writes the planned files, re-checks them
(and, when the base opts in, that the merge commit's alembic chain keeps one head: plan row b3c), and keeps that
commit under :func:`kept_ref` in the caller's repository.

Nothing here pushes. :func:`take_command` is the one command that brings the kept commit to GitHub. The person or
session that owns the PR runs it in the PR's own worktree, so ``scripts/pr-push.sh`` and its checks judge that exact
commit as the checked-out HEAD; they are the scripts of that worktree, the ones each push through the wrapper runs.
The lease and ownership helpers run from THIS resolver's own scripts directory (:data:`TRUSTED_SCRIPTS`), and nothing
of the merged worktree, whose files the PR author controls, is executed here.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from conflict_autoresolve_alembic import alembic_refusal
from conflict_autoresolve_git import GitUnreadableError, git
from conflict_autoresolve_plan import Plan

#: The resolver's own scripts directory: the lease and ownership helpers run from HERE, never the PR's.
TRUSTED_SCRIPTS: Final = Path(__file__).resolve().parent
NO_LEASE_MARKER: Final = "no active pr writer lease"
#: No hook runs in the throwaway worktree: a relative ``core.hooksPath`` would resolve INSIDE the PR's tree, so
#: EVERY git call there (checkout, merge, diff, add, commit, reads) goes through :func:`wgit` or carries this.
NO_HOOKS: Final = ("-c", "core.hooksPath=/dev/null")
#: ``git update-ref``'s old value for a ref that must not exist yet.
NO_COMMIT: Final = "0" * 40
#: A step of :func:`take_command`: without a name the wrapper pushes and only then warns that it recorded nothing.
NAMED_SHELL: Final = (
    'import sys; sys.path.insert(0, "scripts"); from pr_push_identity import signer; sys.exit(None if signer() else '
    '"stopped, nothing was pushed: this shell has no name to record a push under; '
    'scripts/pr_push_identity.py says which variable gives it one")')

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


class ApplyRefusedError(Exception):
    """Nothing was kept and the PR is its owner's (exit 3): the merge commit leaves the alembic chain with more than
    one head. The message names the PR and why."""


@dataclass(frozen=True)
class Kept:
    """The merge commit :func:`kept_ref` holds, and what it held before this run (``sha`` itself: already there)."""

    sha: str
    previous: str | None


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
                                 f"(exit {proc.returncode}), the plan on {sorted(planned)}; nothing is kept. "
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
                                 f"[{plan.head}, {plan.main}]; nothing is kept")
    for file in plan.files:
        if wgit(worktree, "show", f"HEAD:{file.path}") != file.text:
            raise GitUnreadableError(f"PR #{pr}: {file.path}: the committed text is not the planned union; "
                                     "nothing is kept")
    return wgit(worktree, "rev-parse", "HEAD").strip()


def alembic_gate(repo: Path, pr: int, plan: Plan, sha: str) -> None:
    """With the base's opt-in, refuse a merge commit whose alembic chain is not ONE head, read from the resolver's
    checkout (the worktree shares its objects): nothing in the worktree runs."""
    if plan.alembic_versions_dir is None:
        return
    chain = alembic_refusal(repo, f"{sha}^{{tree}}", plan.alembic_versions_dir)
    if chain is not None:
        raise ApplyRefusedError(f"PR #{pr}: merge commit {sha} is not kept: {chain}")


def kept_ref(pr: int) -> str:
    """The local ref that holds the merge commit of one PR; every worktree of the repository sees it. It stays until
    an ``--apply`` of the same PR replaces it, or ``git update-ref -d`` deletes it."""
    return f"refs/conflict-autoresolve/pr-{pr}"


def kept_commit(repo: Path, pr: int) -> str | None:
    """What :func:`kept_ref` holds now, ``None`` when it does not exist."""
    return git(repo, "for-each-ref", "--format=%(objectname)", kept_ref(pr)).strip() or None


def _content(repo: Path, sha: str) -> list[str]:
    """A commit's parents and its whole tree."""
    return git(repo, "rev-parse", f"{sha}^@", f"{sha}^{{tree}}").split()


def _merge_verify_keep(repo: Path, worktree: Path, pr: int, branch: str, plan: Plan) -> Kept:
    previous = kept_commit(repo, pr)
    _merge_in(worktree, pr, branch, plan)
    sha = _verify_commit(worktree, pr, plan)
    alembic_gate(repo, pr, plan, sha)
    if previous is not None and _content(repo, previous) == _content(repo, sha):
        sha = previous
    # Only from the value read before, also when that commit stays: another run that kept one meanwhile makes this fail.
    git(repo, "update-ref", kept_ref(pr), sha, previous or NO_COMMIT)
    return Kept(sha, previous)


def quoted(text: str) -> str:
    """``text`` as one literal word of bash and zsh. ``shlex.quote`` leaves ``=name`` bare, which zsh replaces by the
    path of the program ``name``; a branch may be called that, so everything is quoted here."""
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _origin_step(branch: str, head: str) -> str:
    """The step of :func:`take_command` that asks origin, when it is run, whether ``branch`` still holds ``head``.
    A push would create a deleted branch again. A subshell, so no variable stays in the shell it is pasted in.
    ``ls-remote`` also lists a longer ref that ends in this one, so ``awk`` keeps the line of the exact name; its own
    failure says nothing about the branch, so it stops as an unread origin does."""
    ref, stopped = quoted(f"refs/heads/{branch}"), "stopped, nothing was pushed: "
    unread = quoted(f"{stopped}origin could not be read, so nobody knows what its branch {branch} holds")
    gone = quoted(f"{stopped}origin has no branch {branch} any more")
    moved = quoted(f"{stopped}origin's branch {branch} moved: expected the planned head {head}, found ")
    return (f'( held="$(git ls-remote origin {ref})" || {{ echo {unread} >&2; exit 1; }}; '
            f'held="$(printf "%s\\n" "$held" | awk -v ref={ref} \'$2 == ref {{ print $1 }}\')" || {{ echo {unread} >&2; exit 1; }}; '
            f'test -n "$held" || {{ echo {gone} >&2; exit 1; }}; '
            f'test "$held" = {head} || {{ echo {moved}"$held" >&2; exit 1; }} )')


def take_command(repo: Path, pr: int, branch: str, head: str, sha: str) -> str:
    """The command that brings ``sha`` to GitHub through ``scripts/pr-push.sh``, for the root of the PR's own worktree,
    in bash or zsh.

    It stops, and says why, on any other branch: ``sha`` also descends from main, so a checkout of main would
    fast-forward to it. It stops before it changes anything when origin's branch no longer holds ``head``, the PR head
    of the plan. The fetch lets a separate clone have the commit too. ``--ff-only`` also succeeds on a HEAD
    that already holds ``sha`` below newer commits, so the wrapper starts only when HEAD is ``sha``. It also stops in
    a shell that has no name to record a push under."""
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    wrong = quoted(f"stopped, nothing was pushed: this checkout is not on {branch}, the branch of PR #{pr}")
    now = "$(git rev-parse --verify HEAD)"
    other = f"stopped, nothing was pushed: expected HEAD to be the kept commit {sha}, found {now}"
    return " && ".join((
        f'{{ test "$(git branch --show-current)" = {quoted(branch)} || {{ echo {wrong} >&2; false; }}; }}',
        _origin_step(branch, head),
        f"git fetch --quiet --no-tags --no-write-fetch-head {quoted(common)} {kept_ref(pr)}",
        f"git merge --ff-only {sha}",
        f'{{ test "{now}" = {sha} || {{ echo "{other}" >&2; false; }}; }}',
        f"python3 -c {quoted(NAMED_SHELL)}",
        "bash scripts/pr-push.sh origin HEAD"))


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


def keep_merge(repo: Path, pr: int, branch: str, plan: Plan) -> Kept:
    """Merge, write, verify and keep from a throwaway worktree that is always removed (a failed removal is
    reported, beside the primary failure when there is one)."""
    worktree = _add_worktree(repo, plan)
    try:
        kept = _merge_verify_keep(repo, worktree, pr, branch, plan)
    except BaseException as primary:
        problem = _remove_worktree(repo, worktree)
        if problem is not None:
            primary.add_note(problem)
        raise
    problem = _remove_worktree(repo, worktree)
    if problem is not None:
        raise GitUnreadableError(f"PR #{pr}: merge commit {kept.sha} IS KEPT under {kept_ref(pr)}, but {problem}")
    return kept
