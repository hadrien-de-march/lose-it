#!/usr/bin/env python3
"""Give a CI job's checkout its history from the mirror on the server instead of from GitHub.

Run it right after ``actions/checkout`` with ``fetch-depth: 1``, from any repository::

    python3 scripts/ci_checkout_history.py --repository acme/demo --sha "$SHA" --mirror /opt/demo-mirror

It ends with ``origin/<base>``, the release tags and the tested commit in the checkout, each with its full history:

* **A usable mirror** (``--mirror``, a checkout or bare repository that holds the release tags): its packs are copied
  into the checkout, then ONLY the base branch, the tags and the tested commit are fetched: what the mirror does not
  have yet. The other branches are not fetched.
* **No mirror, one that is not trusted, or a broken one**: every branch and tag is fetched with full history, as
  ``fetch-depth: 0`` does. One line of the log says which of the two happened and why.

WHY A COPY, not a borrowed object store (``--reference``, ``objects/info/alternates``). The mirror is replaced as a
whole by a newer one, which may happen while a job runs, and a checkout that borrows from it is then corrupt. The copy
is under 100 MB for a mirror of this kind. It is checked in a scratch repository (each pack against its own checksum,
then a walk of every object the tags reach) and enters the checkout only after that, so a bad mirror never touches it.

TRUST. The mirror's files are read as this account and end up in the checkout, so each must belong to ``--mirror-owner``
(root by default) and be writable by nobody else: no job on the server can then have changed them.

A PERSISTENT WORK FOLDER. ``actions/checkout`` deletes a pull request's refs before it fetches, so git no longer knows
that it has the objects and downloads them all again. ``refs/ci-keep/tested`` keeps the last tested commit known: the
next checkout in the same folder downloads only what changed.

``CHECKOUT_TOKEN`` (environment, optional) authenticates the fetch when the checkout kept no credential
(``persist-credentials: false``); it is passed to git through the environment and never written to a file.
Guard tests: tests/test_ci_checkout_history.py
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

NAME = "ci_checkout_history"
KEEP_REF = "refs/ci-keep/tested"
FULL_FETCH_ATTEMPTS = 3
RETRY_SECONDS = 10.0
#: Inherited variables that would point a git call at another repository than the one named.
_GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
                  "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_SHALLOW_FILE")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class HistoryError(RuntimeError):
    """The checkout cannot be given its history; the job must stop."""


class MirrorUnusable(RuntimeError):
    """The mirror is absent, not trusted or broken; everything is fetched from the remote instead."""


@dataclass(frozen=True)
class Request:
    checkout: Path
    repository: str
    sha: str
    base: str
    tags: str
    mirror: Path | None
    mirror_owner: int


def say(message: str) -> None:
    print(f"{NAME}: {message}", flush=True)


def git_env() -> dict[str, str]:
    """This environment without a repository redirect, and with ``CHECKOUT_TOKEN`` as git's only credential if set."""
    env = {key: value for key, value in os.environ.items() if key not in _GIT_REDIRECTS}
    env["GIT_TERMINAL_PROMPT"] = "0"
    token = env.pop("CHECKOUT_TOKEN", "")
    if token:
        key = f"http.{env.get('GITHUB_SERVER_URL', 'https://github.com')}/.extraheader"
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        # The empty value clears a header the checkout kept: GitHub refuses a request that carries two.
        env.update({"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": key, "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": key, "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {basic}"})
    return env


def git(repo: Path, *args: str, stdin: str | None = None) -> str:
    """One git command on ``repo``; a non-zero exit raises with git's own words."""
    command = ["git", "-C", str(repo), *args]
    try:
        done = subprocess.run(command, input=stdin, capture_output=True, text=True, env=git_env(), check=False)
    except OSError as exc:
        raise HistoryError(f"cannot start git: {exc}") from exc
    if done.returncode != 0:
        shown = " ".join(command[:6])
        raise HistoryError(f"`{shown} ...` exited {done.returncode}: {done.stderr.strip()[-2000:] or '<no stderr>'}")
    return done.stdout


def git_dir_of(repo: Path) -> Path:
    return repo / ".git" if (repo / ".git").exists() else repo


def require_trusted(mirror: Path, owner: int) -> Path:
    """The mirror's git directory, once every path in it belongs to ``owner`` and nobody else can write it."""
    if not mirror.is_dir():
        raise MirrorUnusable(f"there is no mirror at {mirror}")
    git_dir = git_dir_of(mirror)
    paths = [mirror, git_dir]
    for folder, folders, files in os.walk(git_dir, onerror=_unreadable):
        paths += [Path(folder) / name for name in (*folders, *files)]
    for path in paths:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != owner or info.st_mode & 0o022:
            raise MirrorUnusable(f"the mirror is not trusted: {path} must be a plain path of uid {owner} that nobody "
                                 f"else can write (uid {info.st_uid}, {stat.filemode(info.st_mode)})")
    return git_dir


def _unreadable(error: OSError) -> None:
    raise error


def mirror_tags(git_dir: Path, pattern: str) -> dict[str, str]:
    """``refs/tags/<pattern>`` of the mirror, name to object."""
    out = git(git_dir, f"--git-dir={git_dir}", "for-each-ref", "--format=%(refname) %(objectname)", "refs/tags")
    pairs = [line.split(" ") for line in out.splitlines()]
    tags = {name: obj for name, obj in pairs if fnmatch.fnmatchcase(name.removeprefix("refs/tags/"), pattern)}
    if not tags:
        raise MirrorUnusable(f"the mirror is broken: {git_dir} has no tag {pattern}")
    return tags


def copy_checked(source: Path, target: Path) -> None:
    """Copy one pack or index file; git ends both with the SHA-1 of all that precedes it, checked on the way."""
    digest, tail = hashlib.sha1(usedforsecurity=False), b""
    with source.open("rb") as reader, target.open("xb") as writer:
        for chunk in iter(lambda: reader.read(1 << 20), b""):
            writer.write(chunk)
            tail += chunk
            digest.update(tail[:-20])
            tail = tail[-20:]
    if digest.digest() != tail:
        raise MirrorUnusable(f"the mirror is broken: {source} does not match its own checksum")


def stage_mirror(git_dir: Path, tags: dict[str, str], scratch: Path) -> list[Path]:
    """Copy the mirror's packs into the bare repository ``scratch`` and prove they hold all the tags reach."""
    git(scratch.parent, "init", "--quiet", "--bare", str(scratch))
    packs = scratch / "objects" / "pack"
    for pack in sorted((git_dir / "objects" / "pack").glob("*.pack")):
        for name in (pack.name, pack.with_suffix(".idx").name):
            copy_checked(pack.with_name(name), packs / name)
    try:
        git(scratch, "update-ref", "--stdin", stdin=_creates(tags))
        git(scratch, "rev-list", "--objects", "--quiet", "--all")
    except HistoryError as exc:
        raise MirrorUnusable(f"the mirror is broken: its packs lack objects of its tags ({exc})") from exc
    return sorted(packs.iterdir(), key=lambda path: path.suffix == ".idx")  # a pack counts once its index is there


def _creates(tags: dict[str, str]) -> str:
    return "".join(f"update {name} {obj}\n" for name, obj in tags.items())


def seed_from_mirror(request: Request) -> str:
    """Copy the mirror's objects and tags into the checkout; returns what was done, for the log."""
    if request.mirror is None:
        raise MirrorUnusable("no mirror is named")
    started = time.monotonic()
    own = request.checkout / ".git"
    try:
        git_dir = require_trusted(request.mirror, request.mirror_owner)
        tags = mirror_tags(git_dir, request.tags)
        known = git(request.checkout, "for-each-ref", "--format=%(refname) %(objectname)", "refs/tags").splitlines()
        with tempfile.TemporaryDirectory(prefix="mirror-copy-", dir=own) as scratch:
            # Checked even when the folder has it all: the same tag names do not prove the packs are whole.
            staged = stage_mirror(git_dir, tags, Path(scratch) / "copy.git")
            if {f"{name} {obj}" for name, obj in tags.items()} <= set(known):
                return f"this folder already holds the {len(tags)} tags of the mirror {request.mirror}"
            for path in staged:
                path.replace(own / "objects" / "pack" / path.name)
    except (OSError, HistoryError) as exc:  # replaced while it was read, or unreadable
        raise MirrorUnusable(f"the mirror is broken: {exc}") from exc
    git(request.checkout, "update-ref", "--stdin", stdin=_creates(tags))
    return f"copied {len(tags)} tags from the mirror {request.mirror} in {time.monotonic() - started:.1f} s"


def fetch(request: Request, *refspecs: str) -> None:
    """Fetch the refspecs and the tested commit, with their full history."""
    deepen = ["--unshallow"] if (request.checkout / ".git" / "shallow").exists() else []
    git(request.checkout, "fetch", "--quiet", "--prune", "--no-tags", "--no-recurse-submodules", *deepen, "origin",
        *refspecs, request.sha)


def fetch_narrow(request: Request) -> None:
    try:
        fetch(request, f"+refs/heads/{request.base}:refs/remotes/origin/{request.base}",
              f"+refs/tags/{request.tags}:refs/tags/{request.tags}")
    except HistoryError as exc:
        raise MirrorUnusable(f"the fetch on top of the mirror failed: {exc}") from exc


def drop_other_refs(request: Request) -> None:
    """Remove the branches and tags an earlier job left in this folder, so every job reads the same refs."""
    base, tags = f"refs/remotes/origin/{request.base}", f"refs/tags/{request.tags}"
    refs = git(request.checkout, "for-each-ref", "--format=%(refname)", "refs/remotes", "refs/tags").splitlines()
    others = [ref for ref in refs if ref != base and not fnmatch.fnmatchcase(ref, tags)]
    git(request.checkout, "update-ref", "--no-deref", "--stdin", stdin="".join(f"delete {ref}\n" for ref in others))


def fetch_everything(request: Request) -> None:
    """Every branch and tag, as ``fetch-depth: 0`` fetches them, with the retries ``actions/checkout`` gives it."""
    for attempt in range(1, FULL_FETCH_ATTEMPTS + 1):
        try:
            return fetch(request, "+refs/heads/*:refs/remotes/origin/*", "+refs/tags/*:refs/tags/*")
        except HistoryError as exc:
            if attempt == FULL_FETCH_ATTEMPTS:
                raise
            say(f"attempt {attempt} of {FULL_FETCH_ATTEMPTS} failed, again in {RETRY_SECONDS:.0f} s: {exc}")
            time.sleep(RETRY_SECONDS)


def require_checkout(request: Request) -> None:
    """The folder is a checkout of ``repository`` at the tested commit."""
    if not (request.checkout / ".git").is_dir():
        raise HistoryError(f"{request.checkout} is not a checkout; run actions/checkout first")
    url = git(request.checkout, "remote", "get-url", "origin").strip()
    if not url.removesuffix(".git").endswith(f"/{request.repository}"):
        raise HistoryError(f"{request.checkout} is a checkout of {url}, not of {request.repository}")
    head = git(request.checkout, "rev-parse", "HEAD").strip()
    if head != request.sha:
        raise HistoryError(f"{request.checkout} is at {head}, not at the tested commit {request.sha}")


def require_history(request: Request) -> None:
    """The base branch is there and nothing is cut short."""
    ref = f"refs/remotes/origin/{request.base}"
    try:
        git(request.checkout, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except HistoryError as exc:
        raise HistoryError(f"{request.checkout} has no {ref} after the fetch: {exc}") from exc
    if git(request.checkout, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise HistoryError(f"the history of {request.checkout} is still cut short after the fetch")


def give_history(request: Request) -> None:
    require_checkout(request)
    started = time.monotonic()
    try:
        say(seed_from_mirror(request))
        fetch_narrow(request)
        drop_other_refs(request)
        what = f"{request.base}, the tags {request.tags} and {request.sha}"
    except MirrorUnusable as exc:
        say(f"{exc}; fetching every branch and tag from the remote")
        fetch_everything(request)
        what = "every branch and tag"
    require_history(request)
    git(request.checkout, "update-ref", KEEP_REF, request.sha)
    say(f"fetched {what} with full history, {time.monotonic() - started:.1f} s in all")


def parse(argv: Sequence[str] | None) -> Request:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--repository", required=True, help="owner/name, as the checkout's origin names it")
    parser.add_argument("--sha", required=True, help="the tested commit, which the checkout is at")
    parser.add_argument("--mirror", default="", help="the mirror on this server; empty: none")
    parser.add_argument("--mirror-owner", type=int, default=0, help="the uid that owns the mirror (default root)")
    parser.add_argument("--checkout", type=Path, default=Path("."), help="the job's checkout (default: here)")
    parser.add_argument("--base", default="main", help="the branch the tests read as origin/<base>")
    parser.add_argument("--tags", default="v*", help="the release tags, as a git glob")
    args = parser.parse_args(argv)
    if not _SHA.match(args.sha):
        parser.error(f"--sha must be a full 40-character commit id, got {args.sha!r}")
    if args.tags.count("*") != 1:
        parser.error(f"--tags must hold exactly one *, got {args.tags!r}")
    return Request(args.checkout.absolute(), args.repository, args.sha, args.base, args.tags,
                   Path(args.mirror) if args.mirror else None, args.mirror_owner)


def main(argv: Sequence[str] | None = None) -> int:
    if shutil.which("git") is None:
        print(f"::error::{NAME}: git is not on PATH", file=sys.stderr)
        return 1
    try:
        give_history(parse(argv))
    except HistoryError as exc:
        print(f"::error::{NAME}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
