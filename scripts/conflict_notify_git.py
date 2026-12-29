"""The git half of the conflict notifier: which files conflict, and since when. No checkout ever changes.

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row b4a). It runs in the merge
janitor's standalone clone: PR heads AND their bases are fetched into ``refs/conflict-notify/*`` (never a branch), so a
conflict a sweep merge just caused is read against the base GitHub graded. The merge is computed in memory by the
sibling auto-resolver's reader (``conflict_autoresolve_git.read_merge``), never a second ``merge-tree`` parser.

Since when: the head conflicts from the later of (a) its own commit time and (b) the first commit that reached the base
after the merge base, touches a conflicting file, and conflicts with the head on its own. When no such commit is found
the head's commit time stands and the basis says so; past :data:`MAX_CANDIDATES` commits no age is claimed (raises).

Only GitHub sees the conflict: git merges the pair cleanly because it follows a file the base moved, and GitHub, which
may not, reports a conflict in it for as long as nobody merges the base into the branch (hstack#8624, 27 December 2026).
The pair is then read again without following moves: a file that one side edited and the other took away is notified
like any other conflict, and its basis says that the merge needs no edits by hand. It is read from the two diffs, since
git 2.43 ignores ``merge.renames=false`` in ``merge-tree``. A pair that is clean both ways raises: never a guess.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from conflict_autoresolve_git import GitUnreadableError, git, read_merge

REF_PREFIX: Final = "refs/conflict-notify"
#: Ends the basis of a conflict that only GitHub sees.
MOVED: Final = "; git follows the moved files, GitHub does not: this merge needs no edits by hand"
#: A bound on the per-PR walk: the conflicting files' history since a merge base is short.
MAX_CANDIDATES: Final = 40
_NO_AUTO: Final = ("-c", "maintenance.auto=false", "-c", "gc.auto=0")

#: (checkout, base, head) -> the files in conflict.
Reader = Callable[[Path, str, str], tuple[str, ...]]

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


def _changes(checkout: Path, fork: str, side: str) -> tuple[set[str], set[str]]:
    """(files gone, files edited) on ``side`` since ``fork``; a moved file is gone from its old path."""
    fields = git(checkout, "diff", "--no-renames", "--name-status", "-z", fork, side).split("\0")
    kinds = list(zip(fields[::2], fields[1::2], strict=False))  # the last field is the empty text after the last NUL
    return {path for kind, path in kinds if kind == "D"}, {path for kind, path in kinds if kind in ("M", "T")}


def _taken_away(checkout: Path, base: str, head: str) -> tuple[str, ...]:
    """Files one side edited and the other moved or deleted, when nobody follows the move."""
    fork = git(checkout, "merge-base", base, head).strip()
    base_gone, base_edited = _changes(checkout, fork, base)
    head_gone, head_edited = _changes(checkout, fork, head)
    return tuple(sorted((base_gone & head_edited) | (head_gone & base_edited)))


def _commit_time(checkout: Path, rev: str) -> str:
    stamp = git(checkout, "show", "-s", "--format=%cI", rev).strip()
    return datetime.fromisoformat(stamp).astimezone(UTC).isoformat()


def _first_conflicting(checkout: Path, base: str, head: str, files: tuple[str, ...], pr: int,
                       read: Reader) -> str | None:
    merge_base = git(checkout, "merge-base", base, head).strip()
    revs = git(checkout, "rev-list", "--reverse", "--first-parent", f"{merge_base}..{base}", "--", *files).split()
    for rev in revs[:MAX_CANDIDATES]:
        if read(checkout, rev, head):
            return rev
    if len(revs) > MAX_CANDIDATES:  # the onset lies past the bound: the head's age would be a guess
        raise GitUnreadableError(f"PR #{pr}: none of the first {MAX_CANDIDATES} of {len(revs)} `{base}` commits "
                                 f"touching {list(files)} conflicts with head {head[:8]}; the conflict's onset is "
                                 "past the candidate limit, so no age is claimed")
    return None


def _reading(checkout: Path, base: str, head: str) -> tuple[tuple[str, ...], Reader]:
    """The files in conflict and the reader that saw them: git's own merge first, then the moved files."""
    files = conflicted_files(checkout, base, head)
    return (files, conflicted_files) if files else (_taken_away(checkout, base, head), _taken_away)


def _since_change(checkout: Path, base: str, head_sha: str, files: tuple[str, ...], read: Reader) -> Conflict:
    """The conflict, counted from the oldest base commit since which it has been of ``read``'s kind without a break.
    The caller has read the tip itself, so the walk begins at the commit before it."""
    fork = git(checkout, "merge-base", base_ref(base), head_sha).strip()
    revs = git(checkout, "rev-list", "--first-parent", f"--max-count={MAX_CANDIDATES}",
               f"{fork}..{base_ref(base)}").split()
    start = base_ref(base)
    for rev in revs[1:]:
        seen, kind = _reading(checkout, rev, head_sha)
        if not seen or kind is not read:
            return _dated(checkout, base, head_sha, files, start)
        start = rev
    found = _dated(checkout, base, head_sha, files, start)
    if len(revs) < MAX_CANDIDATES:
        return found
    return replace(found, basis=found.basis + " (or an earlier commit)")  # past the bound: it is at least this old


def _since(checkout: Path, pr: int, base: str, head_sha: str, files: tuple[str, ...], read: Reader) -> Conflict:
    rev = _first_conflicting(checkout, base_ref(base), head_sha, files, pr, read)
    if rev is None:
        return Conflict(files, _commit_time(checkout, head_sha),
                        "head commit time; no single base commit found to conflict")
    return _dated(checkout, base, head_sha, files, rev)


def _dated(checkout: Path, base: str, head_sha: str, files: tuple[str, ...], rev: str) -> Conflict:
    """The conflict that base commit ``rev`` made, or the head when it was pushed after ``rev``."""
    head_time, landed = _commit_time(checkout, head_sha), _commit_time(checkout, rev)
    if landed >= head_time:
        name, _, subject = git(checkout, "show", "-s", "--format=%H%n%s", rev).strip().partition("\n")
        return Conflict(files, landed, f"`{base}` gained `{name[:8]}` {subject[:80]}")
    return Conflict(files, head_time, f"head `{head_sha[:8]}` was pushed onto a conflicting `{base}`")


def conflict(checkout: Path, pr: int, base: str, head_sha: str, known: tuple[str, str] | None = None) -> Conflict:
    """The conflict of PR ``pr`` at ``head_sha`` with ``base``; raises if the fetched head moved.

    ``known``: the (since, basis) an earlier run found for this same head; only the files are re-read then, so a
    steady conflict costs one merge-tree per run instead of the walk. When the conflict changed its kind since (the base
    also edited a moved file, so the merge does need edits by hand, or took that edit back), it counts from the change.
    """
    fetched = git(checkout, "rev-parse", head_ref(pr)).strip()
    if fetched != head_sha:
        raise GitUnreadableError(f"PR #{pr}: fetched head {fetched[:8]} is not the listed head {head_sha[:8]}; "
                                 "it moved mid-run")
    files, read = _reading(checkout, base_ref(base), head_sha)
    if not files:
        raise GitUnreadableError(f"PR #{pr}: GitHub reports a conflict, but head {head_sha[:8]} merges cleanly with "
                                 f"the fetched `{base}` ({base_ref(base)}); refetch, or GitHub's mergeability is stale")
    if known is None:
        found = _since(checkout, pr, base, head_sha, files, read)
    elif known[1].endswith(MOVED) == (read is _taken_away):
        return Conflict(files, *known)
    else:
        found = _since_change(checkout, base, head_sha, files, read)
    return replace(found, basis=found.basis + MOVED) if read is _taken_away else found
