#!/usr/bin/env python3
"""Which repository a gh call reaches, read as gh itself resolves it (gh_app_token.py asks before it picks a login).

``-R`` names it, else ``GH_REPO``, else the checkout's only remote. With several remotes gh may pick by its own
``gh-resolved`` setting, so nothing is told then.
"""

from __future__ import annotations

import re
import subprocess
import sys
from collections.abc import Mapping, Sequence

from gh_quota_argv import _host_flags, _normal_host, _ssh_hostname, _url_host

Repo = tuple[str, str]
#: The two spellings gh fills from the resolved repository; any other placeholder use leaves the target untold.
PLACEHOLDER_PAIRS = (["{owner}", "{repo}"], [":owner", ":repo"])
_REPO_PATH = re.compile(r"/?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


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
        print(f"hstack/gh: `git remote -v` failed ({type(exc).__name__}: {exc}); the repository of "
              "this call is not told", file=sys.stderr)
        return []
    if done.returncode != 0:
        if "not a git repository" not in done.stderr:  # outside a checkout gh resolves no repository either
            print(f"hstack/gh: `git remote -v` exited {done.returncode} ({done.stderr.strip()[:200]}); the "
                  "repository of this call is not told", file=sys.stderr)
        return []
    return list(dict.fromkeys(line.split()[1] for line in done.stdout.splitlines() if len(line.split()) > 1))


def resolved_repo(argv: Sequence[str], env: Mapping[str, str]) -> Repo | None:
    """The repository gh resolves the call to: ``-R``, else ``GH_REPO``, else the checkout's only remote."""
    value = _host_flags(argv)[1] or env.get("GH_REPO", "").strip()
    if value:
        return repo_of(value, env)
    urls = _remote_urls(env)
    return _remote(urls[0], env) if len(urls) == 1 else None
