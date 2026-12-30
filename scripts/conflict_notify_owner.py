"""Who owns a conflicting PR, and which room member hears about it.

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row b4a). Order:
  1. the PR writer-lease holder: ``pr-writer-lease.py status`` names its worktree (``repo_root``);
  2. else the last pusher: the ONE worktree ``pr_ownership_cli.py --json`` finds holding the branch, with the pushing
     session ``last_push.session_id`` when the push record knows it;
  3. else the member whose session pushed the conflicting head, as this host recorded it: a landed or parked change
     gives its worktree back, and its author is still the one to tell (``pushed_by``, ``conflict_notify_cli``). The head
     is the one whose conflict was measured, never one read again here: nobody measured a push made since;
  4. else nobody provable: the notice says so and the fallback member hears it.
Both helpers are the ones the sibling auto-resolver asks (``conflict_autoresolve_apply``), run from this script's own
directory against the shared checkout. The worktree maps to a member through ``conflict_notify`` in `.hstack.yaml`
(``conflict_notify_config``): a path COMPONENT in ``worktree_roots`` first, then the directory name's longest
``worktree_prefixes`` entry. A helper that fails raises with its own output: never a guessed owner. One whose own gh
call the quota floor refused raises :class:`conflict_notify_gh.GhRefused`, as a direct call does.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from conflict_notify_gh import refusal

Runner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]
#: ``(owner/name, commit)`` -> the room member whose session pushed it to that repository; empty when it is not known.
PushedBy = Callable[[str, str], str]
NO_LEASE: Final = "no active pr writer lease"
HELPERS: Final = Path(__file__).resolve().parent


class OwnerError(RuntimeError):
    """A lease or ownership helper could not answer; the PR's owner is unprovable this run."""


@dataclass(frozen=True)
class Members:
    fallback: str
    prefixes: tuple[tuple[str, str], ...]
    roots: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Owner:
    text: str
    member: str


def member_for(worktree: str, members: Members) -> tuple[str, str]:
    """(member, how it was chosen) for a worktree path: its root component first, then its name prefix."""
    name, parts = Path(worktree).name, Path(worktree).parts
    for root, member in members.roots:
        if root in parts:
            return member, f"worktree `{name}` under root `{root}`"
    for prefix, member in members.prefixes:
        if name.startswith(prefix):
            return member, f"worktree `{name}`"
    return members.fallback, f"worktree `{name}` matches no member prefix; routed to `{members.fallback}`"


def _run_json(run: Runner, argv: list[str], cwd: Path, allowed: tuple[int, ...]) -> dict[str, object] | None:
    proc = run(argv, cwd)
    if NO_LEASE in f"{proc.stdout}\n{proc.stderr}".lower() and proc.returncode in (0, 1):
        return None  # pr-writer-lease.py status exits 1 with this line when nobody holds the PR
    if proc.returncode not in allowed:
        refused = refusal(Path(argv[1]).name, proc.stderr)
        if refused is not None:
            raise refused
        raise OwnerError(f"{' '.join(argv)} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip()[-300:]}")
    text = proc.stdout.strip()
    try:
        data: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise OwnerError(f"{' '.join(argv)} printed no JSON ({exc}): {text[:200]!r}") from exc
    if not isinstance(data, dict):
        raise OwnerError(f"{' '.join(argv)} printed {type(data).__name__}, not an object")
    return data


def lease_worktree(run: Runner, source: Path, pr: int) -> str | None:
    argv = [sys.executable, str(HELPERS / "pr-writer-lease.py"), "status", "--repo-root", str(source), str(pr)]
    lease = _run_json(run, argv, source, (0,))
    if lease is None:
        return None
    root = lease.get("repo_root")
    if not isinstance(root, str) or not root:
        raise OwnerError(f"PR #{pr}: the writer lease names no repo_root: {sorted(lease)}")
    return root


def _holders(run: Runner, source: Path, pr: int) -> tuple[list[str], str, str]:
    """(worktree paths holding the PR's branch, the last pusher's description, the repository of its head: a fork's for
    a fork's PR), from the ownership helper. It reads the PR anew: its last pusher is the one of the PR's head by now,
    which may be newer than the head whose conflict was measured."""
    argv = [sys.executable, str(HELPERS / "pr_ownership_cli.py"), str(pr), "--json"]
    data = _run_json(run, argv, source, (0, 2)) or {}
    listed = data.get("worktrees", [])
    if not isinstance(listed, list):
        raise OwnerError(f"pr_ownership_cli.py {pr} --json: worktrees is {type(listed).__name__}, not a list")
    trees = [str(w.get("path")) for w in listed if isinstance(w, dict) and w.get("path")]
    push = data.get("last_push")
    session = push.get("session_id") if isinstance(push, dict) else None
    pusher = f"last pusher session `{session}`" if session else "last pusher unrecorded"
    return trees, pusher, str(data.get("head_repo") or "")


def resolve(run: Runner, source: Path, pr: int, head: str, members: Members, pushed_by: PushedBy) -> Owner:
    """The owner of PR *pr*, whose head *head* conflicts with its base."""
    root = lease_worktree(run, source, pr)
    if root is not None:
        member, how = member_for(root, members)
        return Owner(f"writer-lease holder, {how}", member)
    trees, pusher, repo = _holders(run, source, pr)
    if len(trees) == 1:
        member, how = member_for(trees[0], members)
        return Owner(f"no writer lease; {pusher}, {how}", member)
    where = f"{len(trees)} worktrees hold the branch" if trees else "no worktree holds the branch"
    if repo and (member := pushed_by(repo, head)):
        return Owner(f"no writer lease; {where}; the conflicting head was pushed by `{member}`", member)
    return Owner(f"no writer lease; {pusher}; {where}: owner unprovable, routed to `{members.fallback}`",
                 members.fallback)
