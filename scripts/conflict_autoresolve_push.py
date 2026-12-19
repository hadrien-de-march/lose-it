#!/usr/bin/env python3
"""The leased push of ``conflict_autoresolve.py --apply``: push ONE merge commit BY SHA, never forced.

Ported from lose-it ``scripts/conflict_autoresolve_push.py``. ``conflict_autoresolve_apply.py`` runs this
as the child of ``pr-writer-lease.py run``, both from the resolver's own scripts directory, with the resolver's
checkout (``--repo``) as the working directory. The merge commit was built in a throwaway worktree of that
checkout, so the object is already in its database; nothing of the merged tree, whose files the PR author
controls, is read as code or executed here.

Before the push: the commit's first parent must be ``--expect`` (the PR head the plan read) and origin's branch
must still hold ``--expect``. The push itself is ``git push --porcelain origin <sha>:refs/heads/<branch>`` with no
force of any kind, so a branch that moved after that read rejects it as a non-fast-forward. After the push,
origin's branch must hold ``<sha>``; the push is then recorded by the canonical recorder
(``pr_push_cli.py record-push-result``, the one ``pr-push.sh`` calls), so the ownership clock reads it as this
resolver's. ``pr-push.sh`` itself is not used: its gates run the pushed checkout's own scripts.

Exit codes: 0 pushed (recorded, or a recorder WARNING exactly as ``pr-push.sh`` prints); 3 refused before any push
(origin's branch is not at ``--expect``, or the commit does not descend from it); git's own exit code when
``git push`` fails; 2 when origin cannot be read, or does not hold the sha after a push that exited 0.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Final

EXIT_UNPROVEN: Final = 2
EXIT_REFUSED: Final = 3
TRUSTED_SCRIPTS: Final = Path(__file__).resolve().parent
_SHA: Final = re.compile(r"[0-9a-f]{40}")
_BRANCH: Final = re.compile(r"[A-Za-z0-9._/-]+")


class PushRefusedError(Exception):
    """Nothing was pushed; the message names the branch and why."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)


def remote_sha(repo: Path, branch: str) -> str | None:
    """What origin's ``branch`` holds now, ``None`` when it does not exist. Raises ``OSError`` when unreadable."""
    proc = _git(repo, "ls-remote", "--heads", "origin", f"refs/heads/{branch}")
    if proc.returncode != 0:
        raise OSError(f"git ls-remote origin refs/heads/{branch} exited {proc.returncode}: {proc.stderr.strip()}")
    for line in proc.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/heads/{branch}":
            return sha
    return None


def check_expected(repo: Path, sha: str, branch: str, expect: str) -> None:
    """Refuse unless ``sha``'s first parent is ``expect`` and origin's ``branch`` still holds ``expect``."""
    parent = _git(repo, "rev-parse", "--verify", f"{sha}^1")
    if parent.returncode != 0:
        raise OSError(f"git rev-parse --verify {sha}^1 in {repo} exited {parent.returncode}: {parent.stderr.strip()}")
    first_parent = parent.stdout.strip()
    if first_parent != expect:
        raise PushRefusedError(f"{sha}'s first parent is {first_parent}, not the planned head "
                               f"{expect}; nothing is pushed to {branch}")
    held = remote_sha(repo, branch)
    if held != expect:
        raise PushRefusedError(f"origin's {branch} holds {held}, not the planned head {expect}: it moved after the "
                               "plan; nothing is pushed (re-plan)")


def refs_snapshot(repo: Path) -> str:
    """Every ref of ``repo`` and its HEAD BEFORE the push: the recorder's input (the source here is a raw sha)."""
    refs = _git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
    head = _git(repo, "rev-parse", "--verify", "HEAD")
    if refs.returncode != 0 or head.returncode != 0:
        raise OSError(f"cannot snapshot the refs of {repo} before the push (for-each-ref exit {refs.returncode}, "
                      f"rev-parse HEAD exit {head.returncode}): {refs.stderr}{head.stderr}")
    return f"{refs.stdout}{head.stdout.strip()} HEAD\n"


def record(repo: Path, porcelain: str, before: str) -> None:
    """Record through the canonical recorder; like ``pr-push.sh``, its WARNING never fails a push that landed."""
    with tempfile.TemporaryDirectory(prefix="conflict-autoresolve-push-") as scratch:
        porcelain_file, before_file = Path(scratch) / "porcelain", Path(scratch) / "refs-before"
        porcelain_file.write_text(porcelain, encoding="utf-8")
        before_file.write_text(before, encoding="utf-8")
        proc = subprocess.run([sys.executable, str(TRUSTED_SCRIPTS / "pr_push_cli.py"), "record-push-result",
                               "--repo-root", str(repo), "--porcelain-file", str(porcelain_file),
                               "--refs-before-file", str(before_file)],
                              cwd=repo, capture_output=True, text=True, check=False)
    sys.stdout.write(proc.stdout)
    sys.stderr.write(proc.stderr)
    if proc.returncode != 0:
        print(f"conflict-autoresolve-push: WARNING - the push landed but the recorder exited {proc.returncode}; "
              "it reads as UNKNOWN", file=sys.stderr)


def push_and_record(repo: Path, sha: str, branch: str, expect: str) -> int:
    try:
        check_expected(repo, sha, branch, expect)
        before = refs_snapshot(repo)
    except PushRefusedError as exc:
        print(f"conflict-autoresolve-push: REFUSED - {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except OSError as exc:
        print(f"conflict-autoresolve-push: UNREADABLE - {exc}; nothing is pushed to {branch}", file=sys.stderr)
        return EXIT_UNPROVEN
    push = _git(repo, "push", "--porcelain", "origin", f"{sha}:refs/heads/{branch}")
    sys.stdout.write(push.stdout)
    sys.stderr.write(push.stderr)
    if push.returncode != 0:
        print(f"conflict-autoresolve-push: FAILED - git push of {sha} to {branch} exited {push.returncode}; "
              "nothing was recorded", file=sys.stderr)
        return push.returncode
    return _prove_and_record(repo, sha, branch, push.stdout, before)


def _prove_and_record(repo: Path, sha: str, branch: str, porcelain: str, before: str) -> int:
    try:
        held = remote_sha(repo, branch)
    except OSError as exc:
        held = f"unreadable ({exc})"
    if held != sha:
        print(f"conflict-autoresolve-push: FAILED - git push exited 0 but origin's {branch} holds {held}, not "
              f"{sha}; read the branch before retrying", file=sys.stderr)
        return EXIT_UNPROVEN
    try:
        record(repo, porcelain, before)
    except OSError as exc:  # like pr-push.sh: a record failure never fails a push that landed
        print(f"conflict-autoresolve-push: WARNING - the push landed but recording it failed ({exc}); "
              "it reads as UNKNOWN", file=sys.stderr)
    print(f"conflict-autoresolve-push: pushed {sha} to {branch}")
    return 0


def _valid(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    bad_sha = [value for value in (args.sha, args.expect) if _SHA.fullmatch(value) is None]
    bad_branch = _BRANCH.fullmatch(args.branch) is None or ".." in args.branch or args.branch.startswith("-")
    if bad_sha or bad_branch:
        parser.error(f"--sha and --expect must be 40 lowercase hex and --branch a plain branch name; got "
                     f"{args.sha!r}, {args.expect!r}, {args.branch!r}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--repo", type=Path, required=True, help="the resolver's checkout holding the merge commit")
    parser.add_argument("--sha", required=True, help="the full 40-hex merge commit to push")
    parser.add_argument("--branch", required=True, help="the PR branch, without refs/heads/")
    parser.add_argument("--expect", required=True, help="the full 40-hex PR head the plan read")
    args = parser.parse_args(argv)
    _valid(parser, args)
    return push_and_record(args.repo.resolve(), args.sha, args.branch, args.expect)


if __name__ == "__main__":
    raise SystemExit(main())
