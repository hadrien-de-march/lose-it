#!/usr/bin/env python3
"""Prove from GitHub whether an ambiguous merge call landed. It reads only: it never merges and never retries a merge.

BEFORE: ``guarded-gh-pr-merge.sh`` read the pull request state back once after ``gh pr merge``. When the merge call
timed out or failed, one word (``MERGED``) decided, with no check of which head merged into which base; when that one
read failed, a merge that had landed was refused.

NOW an ambiguous answer (``gh pr merge`` failed, or the read-back is not a clean ``MERGED``) is settled here:

* **identity**: the pull request GitHub returns carries the number, base repository, base branch and head commit the
  gate verified. A contradiction is final: a later read never rehabilitates it;
* **landing**: GitHub reports it merged, with a merge commit and a merge time, and that commit is an ancestor of the
  base branch fetched NOW from ``origin`` into a private ref. The caller proves first that ``origin`` is the base
  repository (``assert_checkout_repo_matches_target``): a fork may hold the same commit. A local ``origin/<base>`` is never the proof: it may be stale;
* **bounded rounds**: one round, then one more after each wait of :data:`ROUND_WAITS` (GitHub may answer before its
  replicas agree). The read of the pull request already retries a throttle or a timeout (``gh_bounded_read``); when
  that gives up, no further round is spent on it. ``$HSTACK_GH_BACKOFF_SCHEDULE`` replaces the waits here too, and
  never adds a round.

Whether a commit pushed during the merge was lost is a separate check of the caller
(``verify_no_commit_lost_after_merge``, exit 14), run after every proven merge.

Prints one JSON line on stdout and one sentence for the reader on stderr.
Exit status: 0 ``landed``; 3 ``not_merged`` (every round answered, GitHub reports the
pull request not merged, and the caller's read-back did not say ``MERGED``); 4 ``unknown`` (nothing proves either side); 2 usage. ``unknown`` never reads as merged.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gh_backoff import schedule  # noqa: E402
from gh_bounded_read import bounded_read, read_failure  # noqa: E402
from git_fetch_locked import fetch_private_base  # noqa: E402

LANDED_EXIT = 0
NOT_MERGED_EXIT = 3
UNKNOWN_EXIT = 4
_EXITS = {"landed": LANDED_EXIT, "not_merged": NOT_MERGED_EXIT, "unknown": UNKNOWN_EXIT}
#: Seconds one local ``git`` call may take, and one fetch of the base: limits that fit a loaded host.
_CALL_SECONDS = 60
_FETCH_SECONDS = 120
#: The wait before each further round: three rounds in all.
ROUND_WAITS = (2.0, 4.0)
_SHA = re.compile(r"[0-9a-f]{40}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class Attempt:
    """The merge the gate verified and asked for."""

    repo: str
    pr: int
    head: str
    base: str


@dataclass(frozen=True)
class Landing:
    state: str
    reason: str
    merge_commit: str | None = None
    fresh_base: str | None = None


class Unproved(ValueError):
    """Evidence that could not be read or is incomplete; another round may read it."""

    #: The merge commit GitHub named, when the round got that far.
    merge_commit: str | None = None


class Final(Unproved):
    """An answer no further round can change: a contradictory identity, or a read whose retries are spent."""


def field(value: dict[str, object], name: str) -> dict[str, object]:
    found = value.get(name)
    if not isinstance(found, dict):
        raise Unproved(f"the pull request has no readable {name}")
    return found


def read_pull(attempt: Attempt) -> dict[str, object]:
    """The pull request as GitHub's REST API states it now."""
    path = f"repos/{attempt.repo}/pulls/{attempt.pr}"
    try:
        done = bounded_read(["gh", "api", path], f"gh api {path}")
    except OSError as exc:
        raise Final(f"gh api {path} could not run: {exc}") from exc
    if done.returncode != 0:
        spent = read_failure(done)
        why = spent or done.stderr.strip()[:500]
        raise (Final if spent else Unproved)(f"gh api {path} exited {done.returncode}: {why}")
    try:
        pull = json.loads(done.stdout)
    except ValueError as exc:
        raise Unproved(f"gh api {path}: malformed JSON ({exc})") from exc
    if not isinstance(pull, dict):
        raise Unproved(f"gh api {path}: a {type(pull).__name__}, not an object")
    return pull


def check_identity(pull: dict[str, object], attempt: Attempt) -> None:
    """Refuse a pull request that is not the one the gate verified, naming every difference."""
    base = field(pull, "base")
    repo = field(base, "repo").get("full_name")
    seen = {"number": pull.get("number"), "base repository": str(repo).lower(), "base branch": base.get("ref"),
            "head": field(pull, "head").get("sha")}
    wanted = {"number": attempt.pr, "base repository": attempt.repo.lower(), "base branch": attempt.base,
              "head": attempt.head}
    wrong = [f"{key} is {seen[key]!r}, verified {wanted[key]!r}" for key in wanted if seen[key] != wanted[key]]
    if wrong:
        raise Final("GitHub's pull request is not the verified one: " + "; ".join(wrong))


def dated(stamp: object) -> bool:
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00")) if isinstance(stamp, str) else None
    except ValueError:
        return False
    return moment is not None and moment.tzinfo is not None


def merged_commit(pull: dict[str, object]) -> str | None:
    """The merge commit of a merged pull request, ``None`` when GitHub says it is not merged."""
    if pull.get("merged") is False and pull.get("state") in ("open", "closed"):
        return None
    commit = pull.get("merge_commit_sha")
    if (pull.get("merged") is not True or pull.get("state") != "closed" or not dated(pull.get("merged_at"))
            or not isinstance(commit, str) or _SHA.fullmatch(commit) is None):
        seen = ", ".join(f"{name}={pull.get(name)!r}" for name in ("merged", "state", "merged_at", "merge_commit_sha"))
        raise Unproved(f"the merged state, merge commit or merge time is incomplete: {seen}")
    return commit


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, check=False, timeout=_CALL_SECONDS)


def base_holding(commit: str, base: str) -> str:
    """The tip of *base* fetched now, once *commit* is proven to be in it."""
    try:
        ref = fetch_private_base(".", base, f"hstack-merge-landing-{os.getpid()}", timeout=_FETCH_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = (getattr(exc, "stderr", None) or "").strip()
        raise Unproved(f"origin/{base} could not be fetched: {detail or exc}") from exc
    try:
        tip = git("rev-parse", "--verify", f"{ref}^{{commit}}")
        held = git("merge-base", "--is-ancestor", commit, ref)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unproved(f"origin/{base} could not be read: {exc}") from exc
    finally:
        forget(ref)
    if tip.returncode != 0 or held.returncode != 0:
        detail = (tip.stderr + held.stderr).strip() or "it is not an ancestor"
        raise Unproved(f"merge commit {commit} is not proven to be in the fetched origin/{base}: {detail}")
    return tip.stdout.strip()


def forget(ref: str) -> None:
    """Delete the private ref; a failure is named and never changes the proof."""
    try:
        done = git("update-ref", "-d", ref)
        detail = done.stderr.strip() if done.returncode else ""
    except (OSError, subprocess.TimeoutExpired) as exc:
        detail = str(exc)
    if detail:
        print(f"merge_landing_state: could not delete {ref}: {detail}", file=sys.stderr)


def reported_commit(pull: dict[str, object]) -> str | None:
    """The merge commit of a pull request GitHub calls merged; an open one names only its test merge."""
    commit = pull.get("merge_commit_sha")
    named = pull.get("merged") is True and isinstance(commit, str) and _SHA.fullmatch(commit)
    return str(commit) if named else None


def prove(attempt: Attempt) -> Landing:
    """One round: ``landed`` or ``not_merged``; :class:`Unproved`, with the merge commit GitHub named, otherwise."""
    pull = read_pull(attempt)
    try:
        return judged(pull, attempt)
    except Unproved as exc:
        exc.merge_commit = reported_commit(pull)
        raise


def judged(pull: dict[str, object], attempt: Attempt) -> Landing:
    check_identity(pull, attempt)
    commit = merged_commit(pull)
    if commit is None:
        return Landing("not_merged", f"GitHub reports the pull request {pull.get('state')} and not merged")
    try:
        tip = base_holding(commit, attempt.base)
    except Unproved as exc:
        raise Unproved(f"GitHub reports it merged as {commit}, but {exc}") from exc
    return Landing("landed", f"merged as {commit}, which is in the fetched origin/{attempt.base}", commit, tip)


def rounds(notes: list[str]) -> str:
    return "; ".join(f"round {number}: {note}" for number, note in enumerate(notes, 1))


def reconcile(attempt: Attempt) -> Landing:
    """The landing, after at most one round per wait and one more; the reasons of every round are kept, a landing
    proven after failed rounds included, and an unknown one names the last merge commit GitHub reported."""
    notes: list[str] = []
    unproved = False
    reported: str | None = None
    for wait in (*schedule(ROUND_WAITS)[:len(ROUND_WAITS)], None):
        try:
            landing = prove(attempt)
        except Unproved as exc:
            unproved = True
            reported = exc.merge_commit or reported
            notes.append(str(exc))
            if isinstance(exc, Final):
                break
        else:
            notes.append(landing.reason)
            if landing.state == "landed":
                return replace(landing, reason=rounds(notes))
        if wait is not None:
            time.sleep(wait)
    return Landing("unknown" if unproved else "not_merged", rounds(notes), reported)


def weighed(landing: Landing, read_back: str) -> Landing:
    """*landing* against the caller's read-back: rounds that all deny a merge the read-back reported are GitHub
    contradicting itself, so nothing is proven and nobody is told to merge again."""
    if landing.state != "not_merged" or read_back != "MERGED":
        return landing
    return replace(landing, state="unknown", reason=f"the read-back said MERGED, but {landing.reason}")


def sentence(landing: Landing, pr: int, merge_exit: int, read_back: str) -> str:
    """What the landing means for whoever ran the merge."""
    if landing.state == "landed":
        call = f"although gh pr merge exited {merge_exit}" if merge_exit else "(gh pr merge exited 0)"
        return (f"guarded-gh-pr-merge: PR #{pr} is MERGED {call} (read-back "
                f"state={read_back}): the merge commit is in the base fetched now. A failed step after the merge, such "
                "as branch deletion, does not undo it.")
    if landing.state == "not_merged":
        return (f"REFUSED: PR #{pr} is NOT merged after gh pr merge (state={read_back}, gh pr merge exit="
                f"{merge_exit}). Every gate passed; the merge call itself did not merge. Fix the gh "
                f"invocation and re-run: bash scripts/guarded-gh-pr-merge.sh {pr} --squash (hstack#1766)")
    return (f"REFUSED: gh pr merge exited {merge_exit} (read-back state={read_back}) and the landing could not be "
            f"proven, for the reasons above. Whether PR #{pr} merged is UNKNOWN: read it on GitHub before any new "
            "merge attempt.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repo", required=True, help="owner/name of the base repository")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True, help="the head commit the gate verified")
    parser.add_argument("--base", required=True, help="the base branch the gate verified")
    parser.add_argument("--merge-exit", required=True, type=int, help="the exit status of gh pr merge")
    parser.add_argument("--read-back", required=True, help="the state read back after it, or 'unread'")
    args = parser.parse_args(argv)
    if _REPO.fullmatch(args.repo) is None or args.pr < 1 or _SHA.fullmatch(args.head) is None or not args.base:
        parser.error(f"not a verified merge: --repo {args.repo!r} --pr {args.pr} --head {args.head!r} "
                     f"--base {args.base!r}")
    os.environ.setdefault("GIT_TERMINAL_PROMPT", "0")
    landing = weighed(reconcile(Attempt(args.repo, args.pr, args.head, args.base)), args.read_back)
    print(json.dumps(asdict(landing)), flush=True)
    print(sentence(landing, args.pr, args.merge_exit, args.read_back), file=sys.stderr)
    return _EXITS[landing.state]


if __name__ == "__main__":
    raise SystemExit(main())
