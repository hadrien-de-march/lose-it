"""The git half of the conflict notifier: which files conflict, and since when. No checkout ever changes.

Ported from a consumer's reference implementation (programme loseit-reference-2026-12, row b4a). It runs in the merge
janitor's standalone clone: PR heads AND their bases are fetched into ``refs/conflict-notify/*`` (never a branch), so a
conflict a sweep merge just caused is read against the base GitHub graded. The merge is computed in memory by the
sibling auto-resolver's reader (``conflict_autoresolve_git.read_merge``), never a second ``merge-tree`` parser.

Since when: the head conflicts from the later of (a) its own commit time and (b) the first commit that reached the base
after the merge base, touches a conflicting file, and conflicts with the head on its own. When no such commit is found
the head's commit time stands and the basis says so; past :data:`MAX_CANDIDATES` commits no age is claimed (raises). A
pair git merges cleanly while GitHub reports a conflict raises: never a guess.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from conflict_autoresolve_git import GitUnreadableError, git, read_merge

REF_PREFIX: Final = "refs/conflict-notify"
#: A bound on the per-PR walk: the conflicting files' history since a merge base is short.
MAX_CANDIDATES: Final = 40
_NO_AUTO: Final = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")

__all__ = ["Conflict", "GitUnreadableError", "conflict", "conflicted_files", "fetch"]


@dataclass(frozen=True)
class Conflict:
    files: tuple[str, ...]
    since: str
    basis: str


def head_ref(pr: int) -> str:
    return f"{REF_PREFIX}/pr-{pr}"


def base_ref(base: str) -> str:
    return f"{REF_PREFIX}/base/{base}"


def fetch(checkout: Path, prs: list[int], bases: set[str]) -> None:
    """One fetch of every conflicting head and every base, into the notifier's own refs."""
    specs = [f"+refs/pull/{n}/head:{head_ref(n)}" for n in prs]
    specs += [f"+refs/heads/{b}:{base_ref(b)}" for b in sorted(bases)]
    if specs:
        git(checkout, *_NO_AUTO, "fetch", "--no-tags", "--no-write-fetch-head", "--quiet", "origin", *specs)


def conflicted_files(checkout: Path, base: str, head: str) -> tuple[str, ...]:
    """Files the merge of ``head`` into ``base`` leaves conflicted; empty when the merge is clean."""
    return tuple(c.path for c in read_merge(checkout, head, base).conflicts)


def _commit_time(checkout: Path, rev: str) -> str:
    stamp = git(checkout, "show", "-s", "--format=%cI", rev).strip()
    return datetime.fromisoformat(stamp).astimezone(UTC).isoformat()


def _first_conflicting(checkout: Path, base: str, head: str, files: tuple[str, ...], pr: int) -> str | None:
    merge_base = git(checkout, "merge-base", base, head).strip()
    revs = git(checkout, "rev-list", "--reverse", "--first-parent", f"{merge_base}..{base}", "--", *files).split()
    for rev in revs[:MAX_CANDIDATES]:
        if conflicted_files(checkout, rev, head):
            return rev
    if len(revs) > MAX_CANDIDATES:  # the onset lies past the bound: the head's age would be a guess
        raise GitUnreadableError(f"PR #{pr}: none of the first {MAX_CANDIDATES} of {len(revs)} `{base}` commits "
                                 f"touching {list(files)} conflicts with head {head[:8]}; the conflict's onset is "
                                 "past the candidate limit, so no age is claimed")
    return None


def _since(checkout: Path, pr: int, base: str, head_sha: str, files: tuple[str, ...]) -> Conflict:
    head_time = _commit_time(checkout, head_sha)
    rev = _first_conflicting(checkout, base_ref(base), head_sha, files, pr)
    if rev is None:
        return Conflict(files, head_time, "head commit time; no single base commit found to conflict")
    landed = _commit_time(checkout, rev)
    if landed >= head_time:
        subject = git(checkout, "show", "-s", "--format=%s", rev).strip()[:80]
        return Conflict(files, landed, f"`{base}` gained `{rev[:8]}` {subject}")
    return Conflict(files, head_time, f"head `{head_sha[:8]}` was pushed onto a conflicting `{base}`")


def conflict(checkout: Path, pr: int, base: str, head_sha: str, known: tuple[str, str] | None = None) -> Conflict:
    """The conflict of PR ``pr`` at ``head_sha`` with ``base``; raises if the fetched head moved.

    ``known``: the (since, basis) an earlier run found for this same head; only the files are re-read then, so a
    steady conflict costs one merge-tree per run instead of the walk.
    """
    fetched = git(checkout, "rev-parse", head_ref(pr)).strip()
    if fetched != head_sha:
        raise GitUnreadableError(f"PR #{pr}: fetched head {fetched[:8]} is not the listed head {head_sha[:8]}; "
                                 "it moved mid-run")
    files = conflicted_files(checkout, base_ref(base), head_sha)
    if not files:
        raise GitUnreadableError(f"PR #{pr}: GitHub reports a conflict, but head {head_sha[:8]} merges cleanly with "
                                 f"the fetched `{base}` ({base_ref(base)}); refetch, or GitHub's mergeability is stale")
    return Conflict(files, *known) if known is not None else _since(checkout, pr, base, head_sha, files)
