#!/usr/bin/env python3
"""Low-level facts "is anyone WORKING PR #N?" is built from.

Three kinds of fact, each read from the place git or GitHub actually record
it rather than inferred or guessed:

* the PR's head branch, head SHA and head repository (``pr_head_ref``) — all
  three from ONE read of the PR, because the SHA is what lets a later reader
  ask "did THIS session push that exact commit" (see ``pr_push_record``);
* every local worktree that has the branch checked out (``worktrees``), and
  how stale each one is (``Age`` / ``_age``);
* the branch's last-commit age on GitHub (``committer_date_epoch``) — the
  authoritative signal CLAUDE.md's Rule 7 idle-takeover clock reads.

Split out of the donor's single ``pr-ownership.py`` (QTP, 1,377 lines) to
keep every module under the fleet's 400-line file cap. Nothing here decides
whether a takeover is allowed; that is ``pr_ownership_verdict``.
"""

from __future__ import annotations

import datetime
import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path


class OwnershipError(RuntimeError):
    """Raised when the answer cannot be established. Never a silent 'free'."""


def _run(args: list[str]) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise OwnershipError(
            f"`{' '.join(args)}` exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()}"
        )
    return proc.stdout


def gh(args: list[str]) -> str:
    """Run `gh` and fail LOUD. An unreadable PR is never an implicit 'free'."""
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise OwnershipError(
            f"`gh {' '.join(args)}` exited {proc.returncode}: "
            f"{proc.stderr.strip() or '(no stderr)'}. Refusing to guess at "
            "ownership from an unreadable PR."
        )
    return proc.stdout


def parse_iso(value: str) -> float:
    """UTC ISO-8601 to epoch seconds, raising with the offending text."""
    try:
        return (
            datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=datetime.UTC)
            .timestamp()
        )
    except ValueError as exc:
        raise OwnershipError(
            f"cannot read timestamp {value!r}: {exc}. A deadline or commit "
            "date that cannot be parsed must never read as 'already expired' "
            "or 'already old' — that is the unsafe direction."
        ) from exc


@dataclass(frozen=True)
class Head:
    """The PR's head branch, its head SHA, and the repo the head SHA lives in.

    All three come from ONE read of the PR. Asking "did THIS session push
    that exact commit" (``pr_push_record.attribute``) is the only question
    that distinguishes own activity from a peer's — author identity cannot,
    because every agent in this fleet commits as the same operator identity.
    """

    branch: str
    sha: str
    repo: str


def pr_head_ref(pr_number: int, repo: str = "") -> Head:
    """Branch + head SHA + the HEAD repository's owner/name, from the PR.

    ``head.repo.full_name``, never ``base.repo`` — a fork PR is pushed to the
    FORK, so a push record is keyed on the fork and a base-repo key could
    never match it. A head repo that reads back empty (a deleted fork) is a
    refusal, not a fallback to the base.
    """
    target = f"repos/{repo}/pulls/{pr_number}" if repo else f"repos/:owner/:repo/pulls/{pr_number}"
    raw = gh(["api", target, "--jq", ".head.ref, .head.sha, .head.repo.full_name"])
    fields = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(fields) != 3 or any(field in ("", "null") for field in fields):
        raise OwnershipError(
            f"reading PR #{pr_number} returned {fields!r} for the 3 fields "
            "(head.ref, head.sha, head.repo.full_name) this needs. A deleted "
            "head repository reads back null here; refusing to report "
            "ownership on a partial read, and refusing to substitute the base "
            "repository — that would key the record on the wrong repo."
        )
    return Head(branch=fields[0], sha=fields[1], repo=fields[2])


def head_repo_identity(full_name: str) -> str:
    """The push record's key for THIS PR's head repository: ``host/owner/name``.

    Host-qualified, because ``owner/name`` alone is not an identity: a local
    bare repository, or the same owner/name on another forge, would share the
    key and let a push to one claim the other's branch as OWN. The host is
    the one `gh` itself is talking to — ``GH_HOST`` when set, else
    github.com — so the reader and the writer name the same server.
    """
    host = os.environ.get("GH_HOST", "").strip().lower() or "github.com"
    return f"{host}/{full_name}"


def committer_date_epoch(head: Head) -> float:
    """The PR head commit's ``committer.date``, as epoch seconds.

    This is the authoritative signal CLAUDE.md's Rule 7 idle-takeover clock
    reads — the last commit's age, not the local worktree's, which is only
    ever a weaker second reading (it does not exist on a machine that never
    checked the branch out).

    Read by the exact head SHA in the HEAD repository, never by branch name
    in the base: a fork PR's commits live in the fork, and a same-named
    branch in the base repository is a different, possibly much older,
    commit whose age would sanction a takeover of fresh work.
    """
    target = f"repos/{head.repo}/commits/{head.sha}"
    raw = gh(["api", target, "--jq", ".commit.committer.date"]).strip()
    if not raw:
        raise OwnershipError(
            f"could not read the committer date of head {head.sha[:12]} in "
            f"{head.repo} (branch {head.branch!r}) — refusing to report an "
            "idle-takeover verdict on an unreadable commit."
        )
    return parse_iso(raw)


@dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str


def worktrees(porcelain: str) -> list[Worktree]:
    """Every worktree in the porcelain listing that has a branch checked out.

    A detached-HEAD worktree has no `branch` line and cannot collide on a
    branch name, so it is not an owner.
    """
    found: list[Worktree] = []
    path: Path | None = None
    for line in porcelain.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree ") :])
        elif line.startswith("branch ") and path is not None:
            ref = line[len("branch ") :].strip()
            found.append(Worktree(path=path, branch=ref.removeprefix("refs/heads/")))
            path = None
        elif not line.strip():
            path = None
    return found


def local_worktrees_for_branch(branch: str) -> list[Worktree]:
    """Every worktree in THIS clone that has ``branch`` checked out."""
    listing = _run(["git", "worktree", "list", "--porcelain"])
    return [w for w in worktrees(listing) if w.branch == branch]


@dataclass(frozen=True)
class Age:
    """How old a worktree is, or WHY that could not be established.

    ``except OSError: return None`` flattens three situations into one answer
    and two of them point in OPPOSITE directions for the question this tool
    exists to answer:

      ENOENT       git's registry names a path that no longer exists. The
                   worktree is GONE and the registry is STALE — this is a
                   FALSE owner, and `git worktree prune` is the fix.
      EPERM/EACCES the path exists and belongs to someone else's tree, so it
                   very much IS an owner; only its liveness is unknown.
      anything     unknown, and previously unrecoverable because the errno
                   was discarded at the point it was known.
    """

    seconds: float | None
    error: str | None = None
    #: The registry points at a path that is not there. Reported as its own
    #: state because "stale registry" and "cannot read mtime" call for
    #: different actions from whoever reads this.
    missing: bool = False


def age(path: Path, now: float) -> Age:
    try:
        return Age(seconds=max(0.0, now - path.stat().st_mtime))
    except FileNotFoundError as exc:
        return Age(seconds=None, error=str(exc), missing=True)
    except OSError as exc:
        return Age(seconds=None, error=str(exc))


def describe(worktree: Worktree, holder_age: Age, live_seconds: float) -> str:
    """One holder for the human report, from an ALREADY-MEASURED ``holder_age``.

    The caller measures with ``pr_ownership_walk.write_age`` (the bounded
    newest-write walk), not ``age``: a root-only stat reads an editor working
    on an existing nested file as idle.
    """
    if holder_age.missing:
        return (
            f"{worktree.path} (REGISTERED BUT GONE — git's worktree registry "
            f"still lists it: {holder_age.error}. Likely a stale entry; "
            f"`git worktree prune` clears it. Treat this as a FALSE owner "
            f"until pruned.)"
        )
    if holder_age.seconds is None:
        return f"{worktree.path} (mtime unreadable: {holder_age.error})"
    minutes = int(holder_age.seconds // 60)
    liveness = "TOUCHED RECENTLY" if holder_age.seconds <= live_seconds else "idle"
    return f"{worktree.path} ({liveness}, {minutes}m since last write)"


def json_worktree(worktree: Worktree, holder_age: Age) -> dict[str, object]:
    """One holder as machine-readable fields, from ONE measurement.

    ``holder_age`` comes from ``pr_ownership_walk.write_age`` — the same
    bounded newest-write walk as the takeover checks. A caller must be able to
    tell "not measured" from "measured as zero", and a stale registry entry
    from a live tree it merely cannot read — so the error and the gone-ness
    are fields, not something the text render alone knows.
    """
    return {
        "path": str(worktree.path),
        "age_seconds": holder_age.seconds,
        "age_error": holder_age.error,
        "registered_but_gone": holder_age.missing,
    }


def current_repo() -> tuple[str | None, str]:
    """This checkout's `owner/name`, plus WHY when it could not be resolved.

    The failure text is carried out rather than swallowed: "the repository
    could not be resolved" sends the operator to run diagnostics `gh` has
    already run, while "gh: not authenticated" is the answer.
    """
    try:
        name = json.loads(gh(["repo", "view", "--json", "nameWithOwner"])).get(
            "nameWithOwner", ""
        )
    except OwnershipError as exc:
        return None, str(exc)
    if not name:
        return None, "`gh repo view` returned no nameWithOwner"
    return name, ""
