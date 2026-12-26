#!/usr/bin/env python3
"""Which repositories a ``git push`` reaches, so the git wrapper voids only their cached gh answers.

The git wrapper runs ``gh_porcelain_push.py push <store> <real git> <index of push> <git argv...>`` once the porcelain
store exists. The remote is the ``<repository>`` the push names (its first positional, else ``--repo``), else the
current branch's ``pushRemote``, ``remote.pushDefault``, the branch's ``remote``, then ``origin``, as git picks it. A
configured remote's push URLs come from ``git remote get-url --push --all``, with git's own ``insteadOf`` rewriting;
each is named by gh_porcelain_repo.py's ``_remote``, as a gh read in that checkout is, so both reach one digest.

Any doubt voids every repository, as every push did before: an option this does not know (an abbreviated one, ``--all``
and ``--mirror`` included), a git lookup that fails or times out, a URL given on the command line while an
``insteadOf`` rule is configured, a URL that names no GitHub host, or a push that takes submodules along, by option or
configuration: each goes to a remote of its own. Each doubt is said on stderr.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from gh_porcelain_repo import Repo, _remote, drop
from gh_quota_argv import _normal_host

GIT_TIMEOUT_SECONDS = 5.0
_VALUES = frozenset({"--repo", "--receive-pack", "--exec", "--push-option", "--recurse-submodules"})
_SWITCHES = frozenset(
    "--delete --tags --dry-run --porcelain --force --force-if-includes --no-force-if-includes --no-verify --verify"
    " --follow-tags --no-follow-tags --set-upstream --progress --no-progress --thin --no-thin --quiet --verbose"
    " --prune --signed --no-signed --atomic --no-atomic --no-recurse-submodules --ipv4 --ipv6 --force-with-lease"
    " --no-force-with-lease".split())
_OPTIONAL = frozenset({"--signed", "--force-with-lease"})  # each takes a value only after "="
_SHORT_SWITCHES = frozenset("fndquv46")
#: What leaves submodules where they are; ``check`` only looks. Any other value may push them.
_NO_SUBMODULE_PUSH = frozenset({"no", "false", "off", "0", "check"})


class Doubt(ValueError):
    """The push's repositories cannot be told; the message names what could not be read."""


def _short(word: str, words: Sequence[str], index: int) -> int:
    """Past a short-option cluster at ``words[index - 1]``: ``-o`` takes the rest of the cluster or the next word."""
    for at, letter in enumerate(word[1:], start=1):
        if letter == "o":
            return index if at < len(word) - 1 else index + 1
        if letter not in _SHORT_SWITCHES:
            raise Doubt(f"git push option -{letter} is not one this reads")
    return index


def push_repository(words: Sequence[str]) -> str | None:
    """The ``<repository>`` a push's arguments name: the first positional, else ``--repo``; ``None`` for none."""
    positional: str | None = None
    flagged: str | None = None
    index = 0
    while index < len(words):
        word, index = words[index], index + 1
        name, sep, value = word.partition("=")
        if word == "--":
            if positional is None and index < len(words):
                positional = words[index]
            break
        if not word.startswith("-") or word == "-":
            if positional is None:
                positional = word
        elif not word.startswith("--"):
            index = _short(word, words, index)
        elif name in _VALUES:
            if not sep and index >= len(words):
                raise Doubt(f"git push option {name} has no value")
            if not sep:
                value, index = words[index], index + 1
            if name == "--repo":
                flagged = value
            if name == "--recurse-submodules" and value.lower() not in _NO_SUBMODULE_PUSH:
                raise Doubt(f"git push option {name}={value} may push submodules to repositories not told here")
        elif name not in _SWITCHES or (sep and name not in _OPTIONAL):
            raise Doubt(f"git push option {word!r} is not one this reads")
    return positional or flagged


def _git(git: str, prefix: Sequence[str], args: Sequence[str], env: Mapping[str, str],
         ok: tuple[int, ...] = (0,)) -> str:
    """``git <prefix> <args>``'s stdout, bounded by ``GIT_TIMEOUT_SECONDS``; a failure is a ``Doubt`` naming it."""
    shown = f"`git {' '.join(args)}`"
    try:
        done = subprocess.run([git, *prefix, *args], capture_output=True, text=True, timeout=GIT_TIMEOUT_SECONDS,
                              env=dict(env), check=False)
    except subprocess.TimeoutExpired as exc:
        raise Doubt(f"{shown} gave no answer in {GIT_TIMEOUT_SECONDS:.0f} s") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise Doubt(f"{shown} could not run ({type(exc).__name__}: {exc})") from exc
    if done.returncode not in ok:
        raise Doubt(f"{shown} exited {done.returncode} ({done.stderr.strip()[:200]})")
    return done.stdout


def _config(git: str, prefix: Sequence[str], env: Mapping[str, str]) -> dict[str, list[str]]:
    """Every configuration value by key, ``-c`` ones included; git lower-cases a key's section and name."""
    table: dict[str, list[str]] = {}
    for entry in _git(git, prefix, ["config", "--list", "-z"], env).split("\0"):
        if entry:
            key, _, value = entry.partition("\n")
            table.setdefault(key, []).append(value)
    return table


def _default_remote(git: str, prefix: Sequence[str], table: Mapping[str, list[str]], env: Mapping[str, str]) -> str:
    """The remote a push naming none goes to (``symbolic-ref`` exits 1 on a detached HEAD, which has no branch)."""
    branch = _git(git, prefix, ["symbolic-ref", "-q", "--short", "HEAD"], env, ok=(0, 1)).strip()
    keys = [f"branch.{branch}.pushremote", "remote.pushdefault", f"branch.{branch}.remote"] if branch else [
        "remote.pushdefault"]
    for key in keys:
        if table.get(key) and table[key][-1]:
            return table[key][-1]
    return "origin"


def _push_urls(git: str, prefix: Sequence[str], repository: str, env: Mapping[str, str]) -> list[str]:
    table = _config(git, prefix, env)
    for key in ("push.recursesubmodules", "submodule.recurse"):
        if key in table and table[key][-1].lower() not in _NO_SUBMODULE_PUSH:
            raise Doubt(f"the setting {key}={table[key][-1]} may push submodules to repositories not told here")
    remote = repository or _default_remote(git, prefix, table, env)
    if f"remote.{remote}.url" in table or f"remote.{remote}.pushurl" in table:
        urls = _git(git, prefix, ["remote", "get-url", "--push", "--all", remote], env).splitlines()
        if not urls:
            raise Doubt(f"remote {remote!r} has no push URL")
        return urls
    if any(key.endswith("insteadof") for key in table):  # git rewrites a URL given on the command line too
        raise Doubt(f"{remote!r} is no configured remote and an insteadOf rule may rewrite it")
    return [remote]


def _github_repo(url: str, env: Mapping[str, str]) -> Repo:
    """The ``(host, owner/name)`` a push URL names; a ``Doubt`` for a path, an unparsed URL or a non-GitHub host."""
    repo = _remote(url, env)
    hosts = {"github.com", _normal_host(env.get("GH_HOST", "").strip() or "github.com")}
    if repo is None or not (repo[0] in hosts or repo[0].endswith(".ghe.com")):
        raise Doubt(f"push URL {url!r} names no GitHub repository the cache keys")
    return repo


def push_targets(git: str, prefix: Sequence[str], words: Sequence[str], env: Mapping[str, str]) -> list[Repo | None]:
    """The repositories a push with git's global options ``prefix`` and push arguments ``words`` reaches;
    ``[None]`` (every repository), said on stderr, when any of them cannot be told."""
    try:
        return [_github_repo(url, env) for url in _push_urls(git, prefix, push_repository(words) or "", env)]
    except Doubt as exc:
        print(f"hstack/gh-cache: {exc}; this push voids every repository's cached gh answers", file=sys.stderr)
        return [None]


def main(argv: Sequence[str], env: Mapping[str, str]) -> int:
    """``push <store> <real git> <index of push> <git argv...>``: drop what the push makes stale; 2 on bad usage and 1
    when a marker cannot be written, so the wrapper marks every repository itself."""
    at = int(argv[3]) if len(argv) > 3 and argv[3].isdigit() else -1
    if argv[:1] != ["push"] or not 0 <= at < len(argv) - 4 or argv[4 + at] != "push":
        print(f"hstack/gh-cache: usage: push <store> <real git> <index of push> <git argv...>; got {list(argv)[:4]}",
              file=sys.stderr)
        return 2
    base, git, words = Path(argv[1]), argv[2], argv[4:]
    try:
        for target in dict.fromkeys(push_targets(git, words[:at], words[at + 1:], env)):
            drop(base, target)
    except OSError as exc:
        print(f"hstack/gh-cache: could not mark a push in {base} ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:], os.environ))
