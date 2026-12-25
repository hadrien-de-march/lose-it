#!/usr/bin/env python3
"""Which repository a gh call reaches, and which calls write, for gh_porcelain_cache.py (the 400-line cap).

A porcelain answer is keyed by the repository gh resolves the call to (``resolved_repo``: ``-R``, else ``GH_REPO``,
else the checkout's only remote; with several remotes gh may pick by its own ``gh-resolved`` setting, so nothing is
told). Every call the wrapper meters that may change a repository (``is_write``: any verb outside ``READ_VERBS``, a
non-GET ``gh api`` call, a GraphQL mutation or a query this cannot read) drops the cached answers of each repository
it targets (``write_targets``), or of every repository when that cannot be told (``ALL_MARKER``). A drop is a marker
file whose mtime is the write's time; gh_porcelain_cache.py serves and stores no answer from a call that started
before it plus ``WRITE_GRACE_SECONDS``. Nothing is marked until the store exists, so with the cache never used a
write costs one ``stat``.
"""

from __future__ import annotations

import hashlib
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from gh_etag_store import CacheEvents, failure_cause
from gh_quota_argv import _command_words, _host_flags, _normal_host, _ssh_hostname, _url_host, call_shape

Command = tuple[str, str]
Repo = tuple[str, str]
#: Commands that never change a repository; any other verb is a write, an unknown one included.
READ_VERBS = frozenset("view list ls status checks diff watch download checkout clone get check verify".split())
READ_GROUPS = frozenset("search auth browse status completion config help alias version".split())
_FIELD_FLAGS = ("-f", "-F", "--raw-field", "--field")
WRITE_GRACE_SECONDS = 30.0
ROOT_NAME = "porcelain-cache"  # gh_etag_cache.py, gh.j2 and git.j2 name this folder too
ALL_MARKER = "all.dropped"  # gh.j2 and git.j2 touch it
#: The two spellings gh fills from the resolved repository; any other placeholder use leaves the target untold.
_PLACEHOLDER_PAIRS = (["{owner}", "{repo}"], [":owner", ":repo"])
_REPO_PATH = re.compile(r"/?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


def split_flag(arg: str, values: Mapping[str, str]) -> tuple[str, str | None]:
    if arg.startswith("--"):
        name, sep, value = arg.partition("=")
        return name, value if sep else None
    if len(arg) > 2 and arg[:2] in values:
        return arg[:2], arg[2:].removeprefix("=")
    return arg, None


def command(argv: Sequence[str]) -> Command:
    """The gh group and verb, read the way gh's command lookup reads them."""
    words = [word for _, word in _command_words(argv)]
    return (words[0] if words else "", words[1] if len(words) > 1 else "")


def _pair(host: str, path: str) -> Repo | None:
    match = _REPO_PATH.fullmatch(path)
    return (host.lower(), f"{match[1]}/{match[2]}".lower()) if host and match else None


def _remote(url: str, env: Mapping[str, str]) -> Repo | None:
    host, ssh = _url_host(url)
    if not host:
        return None
    path = url.partition("://")[2].partition("/")[2] if "://" in url else url.partition(":")[2]
    path = "/".join(path.strip("/").split("/")[:2])  # a pull request or run URL names its repository first
    return _pair(_normal_host(_ssh_hostname(host, env) if ssh else host), path)


def repo_of(value: str, env: Mapping[str, str]) -> Repo | None:
    """``(host, owner/repo)`` a ``-R``/``GH_REPO`` value or a git URL names, lower-cased, else ``None``."""
    if "://" in value or value.startswith("git@"):
        return _remote(value, env)
    parts = value.split("/")
    if len(parts) == 3:
        return _pair(_normal_host(parts[0]), "/".join(parts[1:]))
    if len(parts) == 2:
        return _pair(_normal_host(env.get("GH_HOST", "").strip() or "github.com"), value)
    return None


def _remote_urls(env: Mapping[str, str]) -> list[str]:
    try:
        done = subprocess.run(["git", "remote", "-v"], capture_output=True, text=True, timeout=10, env=dict(env),
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"hstack/gh-cache: `git remote -v` failed ({type(exc).__name__}: {exc}); no repository is told, so a "
              "read is not cached and a write voids every repository", file=sys.stderr)
        return []
    if done.returncode != 0:
        if "not a git repository" not in done.stderr:  # outside a checkout gh resolves no repository either
            print(f"hstack/gh-cache: `git remote -v` exited {done.returncode} ({done.stderr.strip()[:200]}); no "
                  "repository is told, so a read is not cached and a write voids every repository", file=sys.stderr)
        return []
    return list(dict.fromkeys(line.split()[1] for line in done.stdout.splitlines() if len(line.split()) > 1))


def resolved_repo(argv: Sequence[str], env: Mapping[str, str]) -> Repo | None:
    """The repository gh resolves the call to: ``-R``, else ``GH_REPO``, else the checkout's only remote."""
    value = _host_flags(argv)[1] or env.get("GH_REPO", "").strip()
    if value:
        return repo_of(value, env)
    urls = _remote_urls(env)
    return _remote(urls[0], env) if len(urls) == 1 else None


def _graphql_read(argv: Sequence[str]) -> bool:
    """Whether a ``gh api graphql`` call carries an inline query, not a mutation (a file or stdin is not known)."""
    for index, arg in enumerate(argv):
        flag, value = split_flag(arg, {"-f": "", "-F": ""})
        if flag in _FIELD_FLAGS and value is None and index + 1 < len(argv):
            value = argv[index + 1]
        if flag in _FIELD_FLAGS and value and value.startswith("query="):
            return value[len("query="):].lstrip().startswith(("query", "{"))
    return False


def is_write(argv: Sequence[str]) -> bool:
    """Whether the call may change a repository: any verb outside ``READ_VERBS``, a non-GET ``gh api`` call, a
    GraphQL mutation."""
    group, verb = command(argv)
    if group == "api":
        shape = call_shape(argv)
        if shape["method"].upper() in ("GET", "HEAD"):
            return False
        return not (shape["endpoint"].split("?")[0].rstrip("/").endswith("graphql") and _graphql_read(argv))
    return bool(group) and group not in READ_GROUPS and verb not in READ_VERBS


def write_targets(argv: Sequence[str], env: Mapping[str, str]) -> list[Repo | None]:
    """The repositories a write reaches (``None``: every repository, when none can be told)."""
    if command(argv)[0] == "api":
        endpoint = call_shape(argv)["endpoint"]
        path = endpoint.partition("://")[2].partition("/")[2] if "://" in endpoint else endpoint
        parts = path.removeprefix("api/v3/").lstrip("/").split("?")[0].split("/")
        if len(parts) < 3 or parts[0] != "repos":
            return [None]
        if parts[1:3] in _PLACEHOLDER_PAIRS:  # gh fills both from the repository it resolves
            return [resolved_repo(argv, env)]
        if any(sign in part for part in parts[1:3] for sign in "{}:"):
            return [None]  # one placeholder beside a literal (repos/{owner}/other) names a repository not told here
        host = _host_flags(argv)[0] or env.get("GH_HOST", "").strip() or "github.com"
        return [_pair(_normal_host(host), "/".join(parts[1:3]))]
    targets = [repo_of(arg, env) for arg in argv if arg.startswith(("https://", "http://"))]
    return [*targets, resolved_repo(argv, env)] if all(targets) else [None]


def repo_digest(repo: Repo) -> str:
    return hashlib.sha256(f"{repo[0]}/{repo[1]}".encode()).hexdigest()[:32]


def drop(base: Path, target: Repo | None) -> None:
    """Mark a write to ``target`` (every repository when ``None``) and remove the entries it makes stale."""
    marker = base / (ALL_MARKER if target is None else f"{repo_digest(target)}.dropped")
    marker.touch(mode=0o600)  # an existing marker takes the time of this write
    for path in base.glob("*/*.json" if target is None else f"{repo_digest(target)}/*.json"):
        path.unlink(missing_ok=True)


def note_write(argv: Sequence[str], env: Mapping[str, str], root: Path, events: CacheEvents) -> None:
    """Drop what a write makes stale, once the store exists; a failed drop is said like any cache failure."""
    base = root / ROOT_NAME
    if not base.is_dir() or not is_write(argv):
        return
    try:
        for target in dict.fromkeys(write_targets(argv, env)):
            drop(base, target)
    except OSError as exc:
        events.fail("store-error", "evict", "", failure_cause(exc), exc)
