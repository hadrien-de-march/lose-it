#!/usr/bin/env python3
"""Resolve a PR's conflicts with ``main`` when they are ONLY in registered append-only files, and keep the
merge commit locally for its owner to push.

Ported from lose-it ``scripts/conflict_autoresolve.py`` (origin/main d793aac), where three PRs sat DIRTY
for hours on 2026-12-07, each because both sides appended a block to the same append-only file. The registry of
those files is declared in the base's `.hstack.yaml` (``conflict_autoresolve_registry``).

``--dry-run <pr>`` prints the plan and changes nothing: it plans in a scratch BARE repository that borrows this
checkout's objects (git alternates) and fetches ``main`` and the PR branch itself, so this checkout's refs,
``FETCH_HEAD`` and object database stay as they were, and no branch is ever touched. A PR is resolvable only when
every conflicted path is in the registry and its rule merges it (a keyed union, re-checked, then the file's own
validator); every other case is REFUSED with the file and the reason.

``--apply <pr>`` first runs that exact dry-run plan, then plans again in this checkout (its throwaway worktree needs
the objects) and refuses unless both plans are EQUAL (same heads, files, rules and texts). It then refuses while a
live writer lease holds the PR or its owner was active within the last hour, and otherwise keeps ONE merge commit
under ``refs/conflict-autoresolve/pr-<pr>``: see ``conflict_autoresolve_apply.py``. When the base sets
``conflict_autoresolve.alembic_check: true``, both modes also refuse a merge that leaves the chain of
``alembic.versions_dir`` with more than one head, and ``--apply`` re-reads the merge commit before it is kept (b3c).

This tool never pushes. ``--apply`` prints one command for the PR's own worktree: it stops unless origin's branch still
holds the planned head, fast-forwards the PR's branch to the kept commit, stops when HEAD is then any other commit, and
pushes with ``scripts/pr-push.sh``, whose checks then judge that exact commit.

Exit codes: 0 kept, nothing to do, or a resolvable dry run; 3 refused (left to the owner, reasons printed); 2
unreadable (a git, gh, lease or registry read failed: unknown, never clean).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

sys.path.insert(0, str(Path(__file__).resolve().parent))

from conflict_autoresolve_apply import ApplyRefusedError, keep_merge, kept_ref, owner_refusal, take_command
from conflict_autoresolve_git import GitUnreadableError, git
from conflict_autoresolve_plan import Plan, build_plan, render_plan
from conflict_autoresolve_registry import RegistryError

EXIT_OK: Final = 0
EXIT_UNREADABLE: Final = 2
EXIT_REFUSED: Final = 3

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]
Status = Literal["clean", "planned", "kept", "refused"]


def run_command(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, check=False)


@dataclass(frozen=True)
class PrFacts:
    number: int
    branch: str
    head: str


@dataclass(frozen=True)
class Outcome:
    pr: int
    status: Status
    reasons: tuple[str, ...]
    plan: Plan | None = None
    merge_sha: str | None = None
    #: What the PR's kept ref held before this run: ``merge_sha`` itself when it was already there.
    previous: str | None = None
    #: The one command that brings ``merge_sha`` to GitHub, for the PR's own worktree.
    command: str | None = None


def pr_facts(pr: int, repo: Path, runner: Runner) -> PrFacts | str:
    """The PR's branch and head, or why the resolver may not plan it at all."""
    proc = runner(["gh", "pr", "view", str(pr), "--json",
                   "state,headRefName,headRefOid,isCrossRepository,baseRefName"], repo)
    if proc.returncode != 0:
        raise GitUnreadableError(f"gh pr view {pr} exited {proc.returncode}: {proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise GitUnreadableError(f"gh pr view {pr} printed no JSON object ({exc}): {proc.stdout[:200]!r}") from exc
    if data.get("state") != "OPEN":
        return f"PR #{pr} is {data.get('state')}, not OPEN"
    if data.get("isCrossRepository") or data.get("baseRefName") != "main":
        return f"PR #{pr} is from a fork or does not target main; the resolver handles only this repo's PR branches"
    return PrFacts(pr, str(data["headRefName"]), str(data["headRefOid"]))


def _delete_refs(repo: Path, refs: Sequence[str]) -> str | None:
    for ref in refs:
        try:
            git(repo, "update-ref", "-d", ref)
        except GitUnreadableError as exc:
            return f"the scratch ref {ref} in {repo} could not be deleted: {exc}"
    return None


class HeadMovedError(GitUnreadableError):
    """The fetched PR branch differs from the head `gh` reported: a refusal (exit 3) under ``--apply``."""


def fetch_shas(repo: Path, facts: PrFacts) -> str:
    """Fetch main and the PR branch into refs of THIS process, never ``FETCH_HEAD``; return main's sha. A PR head
    that moved since `gh` read it is unreadable (retry), never planned against the wrong head."""
    space = f"refs/conflict-autoresolve/{os.getpid()}"
    refs = (f"{space}/main", f"{space}/pr")
    try:
        git(repo, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin",
            f"+refs/heads/main:{refs[0]}", f"+refs/heads/{facts.branch}:{refs[1]}")
        main = git(repo, "rev-parse", refs[0]).strip()
        fetched = git(repo, "rev-parse", refs[1]).strip()
    except BaseException as primary:
        problem = _delete_refs(repo, refs)
        if problem is not None:
            primary.add_note(problem)
        raise
    problem = _delete_refs(repo, refs)
    if problem is not None:
        raise GitUnreadableError(problem)
    if fetched != facts.head:
        raise HeadMovedError(
            f"PR #{facts.number}'s branch moved while it was read ({facts.head} -> {fetched}); retry")
    return main


def _origin_url(repo: Path) -> str:
    origin = git(repo, "remote", "get-url", "origin").strip()
    if ":" not in origin and not Path(origin).is_absolute():
        origin = str((repo / origin).resolve())  # A relative local remote is relative to the caller's checkout.
    return origin


@contextmanager
def scratch_bare_repo(repo: Path) -> Iterator[Path]:
    """A throwaway BARE repository that borrows ``repo``'s objects (alternates) and fetches origin itself: the
    fetch and ``merge-tree --write-tree`` write there, never into the caller. Removed on exit."""
    common = Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    origin = _origin_url(repo)
    with tempfile.TemporaryDirectory(prefix="conflict-autoresolve-plan-") as scratch:
        plan_repo = Path(scratch)
        git(plan_repo, "init", "--quiet", "--bare")
        (plan_repo / "objects" / "info" / "alternates").write_text(f"{common / 'objects'}\n", encoding="utf-8")
        git(plan_repo, "remote", "add", "origin", origin)
        yield plan_repo


def plan_differences(dry: Plan, applied: Plan) -> list[str]:
    """What the apply plan changed against the dry-run plan; empty when they are equal."""
    if dry == applied:
        return []
    found = [f"{name} {old[:12]} -> {new[:12]}" for name, old, new in
             (("PR head", dry.head, applied.head), ("main", dry.main, applied.main)) if old != new]
    if dry.files != applied.files:
        found.append(f"files {[(f.path, f.rule) for f in dry.files]} -> {[(f.path, f.rule) for f in applied.files]}"
                     " or their merged texts")
    if dry.refusals != applied.refusals:
        found.append(f"refusals {list(dry.refusals)} -> {list(applied.refusals)}")
    return found


def apply_plan(pr: int, repo: Path, facts: PrFacts, dry: Plan, runner: Runner) -> Outcome:
    """Re-plan in ``repo``; keep the merge only when that plan EQUALS the dry run's and the owner is provably away."""
    try:
        main = fetch_shas(repo, facts)
    except HeadMovedError as exc:  # only the moved head refuses; any other unreadable git read stays exit 2
        return Outcome(pr, "refused", (str(exc),), dry)
    applied = build_plan(repo, facts.head, main)
    differences = plan_differences(dry, applied)
    if differences:
        return Outcome(pr, "refused", (f"PR #{pr}: the apply plan differs from the dry-run plan ("
                                       f"{'; '.join(differences)}); nothing is kept, re-run",), dry)
    refusal = owner_refusal(repo, pr, runner)
    if refusal is not None:
        return Outcome(pr, "refused", (refusal,), dry)
    try:
        kept = keep_merge(repo, pr, facts.branch, dry)
    except ApplyRefusedError as exc:  # two alembic heads: the owner's, exit 3, with any cleanup note
        return Outcome(pr, "refused", (str(exc), *getattr(exc, "__notes__", ())), dry)
    command = take_command(repo, pr, facts.branch, dry.head, kept.sha)
    return Outcome(pr, "kept", (), dry, kept.sha, kept.previous, command)


def autoresolve(pr: int, *, repo: Path, apply: bool = False, runner: Runner = run_command) -> Outcome:
    """Plan one PR in a scratch bare repository; with ``apply``, keep the planned merge. Raises
    :class:`GitUnreadableError` or ``RegistryError``."""
    repo = repo.resolve()  # the helpers run with cwd=repo and get it again as an argument: one absolute path
    facts = pr_facts(pr, repo, runner)
    if isinstance(facts, str):
        return Outcome(pr, "refused", (facts,))
    with scratch_bare_repo(repo) as plan_repo:
        plan = build_plan(plan_repo, facts.head, fetch_shas(plan_repo, facts))
    if plan.clean:
        return Outcome(pr, "clean", (), plan)
    if not plan.resolvable:
        return Outcome(pr, "refused", plan.refusals, plan)
    return apply_plan(pr, repo, facts, plan, runner) if apply else Outcome(pr, "planned", (), plan)


def render_kept(outcome: Outcome) -> str:
    """What ``--apply`` kept, that nothing was pushed, and the command that brings it to GitHub."""
    if outcome.previous == outcome.merge_sha:
        state = "ALREADY THERE"
    else:
        state = "KEPT" if outcome.previous is None else f"KEPT (instead of {outcome.previous})"
    return (f"  {state}: merge commit {outcome.merge_sha} under {kept_ref(outcome.pr)}; nothing was pushed\n"
            f"  To push it, run this at the root of the PR's own worktree:\n{outcome.command}")


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", type=int, metavar="PR", help="print the plan; change nothing")
    mode.add_argument("--apply", type=int, metavar="PR",
                      help="re-check the plan, then keep one merge commit locally; never pushes")
    parser.add_argument("--repo", type=Path, default=None, help="repository root (default: this checkout)")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse(argv)
    pr = args.apply if args.apply is not None else args.dry_run
    try:
        repo = args.repo or Path(git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
        outcome = autoresolve(pr, repo=repo, apply=args.apply is not None, runner=run_command)
    except (GitUnreadableError, RegistryError, OSError) as exc:  # OSError: `gh` or `git` missing, scratch I/O
        print(f"conflict-autoresolve: PR #{pr} UNREADABLE: {exc}", file=sys.stderr)
        for note in getattr(exc, "__notes__", ()):  # a cleanup that also failed (a scratch ref)
            print(f"conflict-autoresolve: PR #{pr}: {note}", file=sys.stderr)
        return EXIT_UNREADABLE
    if outcome.plan is not None:
        print(render_plan(pr, outcome.plan))
    shown = outcome.plan.refusals if outcome.plan is not None else ()
    for reason in outcome.reasons:
        if args.apply is not None:  # a failed apply names its cause on stderr, where callers collect failures
            print(f"conflict-autoresolve: PR #{pr}: REFUSED {reason}", file=sys.stderr)
        elif reason not in shown:
            print(f"  REFUSED {reason}")
    if outcome.status == "kept":
        print(render_kept(outcome))
    return EXIT_REFUSED if outcome.status == "refused" else EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
