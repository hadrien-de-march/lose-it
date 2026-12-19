"""The ONE ``gh`` subprocess seam of the deploy-evidence group.

Every script of the group shells out to ``gh`` through :func:`gh`, so the
credential rule lives in one place: when ``repo.github_login`` is rendered and
no ``GH_TOKEN``/``GITHUB_TOKEN`` is preset, the token of THAT login is resolved
once (``gh auth token --user <login>``) and passed to every child. A host
logged into several accounts can then never answer a private repository's
reads as the wrong account (a 404 that reads as "absent"). A login that cannot
produce a token RAISES; it never falls back to the ambient account.
"""

from __future__ import annotations

import functools
import hashlib
import os
import subprocess
import sys
from collections.abc import Callable, Sequence

from deploy_evidence_deadline import run


class GhCredentialError(RuntimeError):
    """The configured login has no usable token on this host."""


@functools.lru_cache(maxsize=8)
def _token_for(login: str) -> str:
    proc = run(["gh", "auth", "token", "--user", login])
    token = proc.stdout.strip()
    if proc.returncode != 0 or not token:
        raise GhCredentialError(
            f"`gh auth token --user {login}` exited {proc.returncode} ({proc.stderr.strip() or 'no token'}): "
            f"log the account in with `gh auth login`, or export GH_TOKEN for it."
        )
    return token


def gh_env(login: str) -> dict[str, str] | None:
    """The environment for a ``gh`` child: pinned to ``login``, or ``None`` (inherit) when no pin applies."""

    if not login or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN"):
        return None
    return {**os.environ, "GH_TOKEN": _token_for(login)}


@functools.lru_cache(maxsize=1)
def _ambient_token() -> str:
    """The token ``gh`` itself would use with nothing pinned; empty when ``gh auth token`` prints none."""

    proc = run(["gh", "auth", "token"])
    if proc.returncode != 0:
        print(f"deploy-evidence: `gh auth token` exited {proc.returncode} ({proc.stderr.strip() or 'no stderr'}); "
              "no ambient credential identity", file=sys.stderr)
        return ""
    return proc.stdout.strip()


def token_identity(
    login: str, *, pinned: Callable[[str], str] | None = None, ambient: Callable[[], str] | None = None
) -> str | None:
    """A SHA-256 of the credential a ``gh`` child runs as (never the credential), or ``None`` if none is known.

    Same precedence as :func:`gh_env` and ``gh``: a preset ``GH_TOKEN``/``GITHUB_TOKEN``, else the pinned
    ``login``'s token, else the ambient account's. It keys per-account caches, so two accounts never share an entry.
    ``pinned`` and ``ambient`` are the token lookups (``gh auth token`` by default); a test passes fakes.
    """

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token and login:
        token = (pinned or _token_for)(login)
    token = token or (ambient or _ambient_token)()
    return hashlib.sha256(token.encode()).hexdigest() if token else None


def credential_hint(login: str) -> str:
    """The remedy every "cannot read" refusal names."""

    if login:
        return f'export GH_TOKEN="$(gh auth token --user {login})"'
    return "export GH_TOKEN for an account that can read this repository's Actions variables and runs"


def gh(args: Sequence[str], *, login: str = "") -> subprocess.CompletedProcess[str]:
    """Run ``gh <args>``; the caller judges the return code (never raised here)."""

    return run(["gh", *args], env=gh_env(login))


def is_not_found(proc: subprocess.CompletedProcess[str]) -> bool:
    return "HTTP 404" in proc.stderr or "Not Found" in proc.stderr


def is_forbidden(proc: subprocess.CompletedProcess[str]) -> bool:
    return "HTTP 403" in proc.stderr or "Forbidden" in proc.stderr
