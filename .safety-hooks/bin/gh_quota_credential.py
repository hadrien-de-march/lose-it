#!/usr/bin/env python3
"""Which bucket a ``gh`` call's credential spends, for the call ledger (hstack#5526, #5791 review).

``credential_class`` reads ``user``, ``app_installation`` or ``unknown`` from a token's documented prefix only
(``gh_quota_argv.token_class``) and never logs any part of a token. Only a call whose every destination is
github.com is classified: gh sends another host its own token (``GH_ENTERPRISE_TOKEN``), so a github.com token never
speaks for it. An explicit ``Authorization`` header on ``gh api`` is the credential the call sends, so it wins over
the environment. A separate file because ``gh_quota_argv.py`` sits at the fleet's 400-line cap.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path

TYPE_CHECKING = False  # typing's own name for it costs an import on every gh call
if TYPE_CHECKING:
    from typing import TypeVar

    Found = TypeVar("Found")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_quota_argv as rules  # noqa: E402 - the sibling file

#: The groups whose selector may name its own host (``gh pr view https://HOST/o/r/pull/1``, ``gh repo view H/o/r``).
URL_SELECTOR_GROUPS = ("pr", "issue", "repo")
#: Flags whose value is prose, never a selector.
_TEXT_FLAGS = ("-b", "--body", "-t", "--title", "-d", "--description")
_AUTH_FLAGS = ("-H", "--header")
#: The variables gh reads to pick a token or the config folder it comes from.
_TOKEN_ENV = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_HOST", "GH_CONFIG_DIR",
              "XDG_CONFIG_HOME", "HOME")
#: What this one gh call already looked up (``one_call``); None outside a call, so no answer outlives it.
_LOOKUPS: dict[tuple[str, ...], object] | None = None


@contextmanager
def one_call() -> Iterator[None]:
    """Within it, ``once`` asks each question one time: a judged read started ``gh auth token`` up to three times,
    and ``ps`` and ``git remote`` twice, for the same answer (2026-12-22, about 50 ms of CPU per gh start)."""
    global _LOOKUPS
    outer, _LOOKUPS = _LOOKUPS, {}
    try:
        yield
    finally:
        _LOOKUPS = outer


def once(question: tuple[str, ...], ask: Callable[[], Found]) -> Found:  # noqa: UP047 - a host's python3 can be 3.9
    """``ask()``, or inside ``one_call`` the answer it already gave to ``question``; a failure is never kept."""
    if _LOOKUPS is None:
        return ask()
    if question not in _LOOKUPS:
        answer = ask()
        if isinstance(answer, subprocess.CompletedProcess) and answer.returncode != 0:
            return answer
        _LOOKUPS[question] = answer
    found: Found = _LOOKUPS[question]  # type: ignore[assignment]  # each question names one ask
    return found


def auth_token(real_gh: str, env: Mapping[str, str], host: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """What ``gh auth token`` answers for ``host`` (``""`` is gh's default host), started only when it has to be.

    For github.com gh prints ``GH_TOKEN``, else ``GITHUB_TOKEN``, whenever one is set, so that answer needs no
    process. Every other case (a login, another host) is gh's to resolve, and is asked once per call.
    """
    argv = [real_gh, "auth", "token", *(["--hostname", host] if host else [])]
    given = env.get("GH_TOKEN") or env.get("GITHUB_TOKEN")
    if given and (rules._normal_host(host) == "github.com" or (not host and _default_is_github(env))):
        return subprocess.CompletedProcess(argv, 0, given + "\n", "")
    return once((*argv, *(f"{name}={env.get(name, '')}" for name in _TOKEN_ENV)),
                lambda: subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=dict(env),
                                       check=False))


def _default_is_github(env: Mapping[str, str]) -> bool:
    """Whether gh's default host is github.com: no other host in ``GH_HOST``, and none as the only login."""
    return all(rules._normal_host(host) in ("", "github.com")
               for host in rules._default_hosts(env, rules._logged_in_hosts(env)))


def bucket_host(host: str, env: Mapping[str, str]) -> str:
    """The name of ``host``'s quota bucket: github.com by name (``--hostname``, a URL, ``-R``, ``GH_REPO``,
    ``GH_HOST``) and as gh's default (``""``) are one bucket, so they share one reading and spend it together. By name
    it is that bucket whatever the caller's default host is; a default that is another host is a bucket of its own."""
    if rules._normal_host(host) == "github.com":
        return ""
    return host or ("" if _default_is_github(env) else "<non-github-default>")


def credential_class(real_gh: str, env: Mapping[str, str], argv: Sequence[str] = ()) -> str:
    """The token class of a call to github.com ONLY, else ``unknown``; never raises, never logs a token.

    The destination is ``destination_hosts`` plus a URL selector of ``gh pr``/``gh issue``; then an explicit
    ``Authorization`` header of ``gh api``; then GH_TOKEN, GITHUB_TOKEN or the gh login (``env_class``).
    """
    try:
        hosts = {rules._normal_host(host) or "github.com" for host in rules.destination_hosts(argv, env)}
        hosts |= selector_hosts(argv)
        header = header_class(argv)
    except Exception as exc:  # noqa: BLE001 - a ledger field never stands between a call and GitHub
        print(f"hstack/gh: call ledger could not resolve the call's destination ({type(exc).__name__}); "
              "recording unknown", file=sys.stderr)
        return "unknown"
    if argv and hosts != {"github.com"}:
        return "unknown"
    return header if header is not None else env_class(real_gh, env)


def selector_hosts(argv: Sequence[str]) -> set[str]:
    """The hosts named by a selector of ``gh pr``/``gh issue``/``gh repo``: a URL, or for ``gh repo`` also
    ``HOST/OWNER/REPO``, wherever it sits (round 2 of this PR).

    No flag arity is assumed, so a selector after a boolean flag (``--comments``) or after ``--`` is still read; an
    unknown flag's value that looks like one reads ``unknown``, the safe side. Only a prose flag's value is skipped
    (``_TEXT_FLAGS``: round 1, a URL inside a body is not a destination).
    """
    words = rules._command_words(argv)
    if not words or words[0][1] not in URL_SELECTOR_GROUPS:
        return set()
    hosts: set[str] = set()
    previous = ""
    for arg in argv[words[0][0] + 1:]:
        named = "://" in arg or arg.startswith("git@") or words[0][1] == "repo"
        if named and previous not in _TEXT_FLAGS and not arg.startswith("-"):
            hosts.add(rules._repo_host(arg) or "github.com")
        previous = arg
    return hosts


def header_class(argv: Sequence[str]) -> str | None:
    """The class of a ``gh api`` ``Authorization`` header (``-H``/``--header``), None without one.

    Exactly one header of the form ``token X`` or ``bearer X`` is classified; several, or any other form, read
    ``unknown``. Flags are walked with ``gh api``'s own arity (``_API_VALUE_FLAGS``), so a body value is never read.
    """
    words = rules._command_words(argv)
    if not words or words[0][1] != "api":
        return None
    args, index = [*argv[:words[0][0]], *argv[words[0][0] + 1:]], 0
    found: list[list[str]] = []
    while index < len(args) and args[index] != "--":
        flag, inline = rules._split_flag(args[index])
        takes_next = flag in rules._API_VALUE_FLAGS and inline is None
        value = inline if inline is not None else (args[index + 1] if takes_next and index + 1 < len(args) else "")
        name, _, credential = value.partition(":")
        if flag in _AUTH_FLAGS and name.strip().lower() == "authorization":
            found.append(credential.split())
        index += 2 if takes_next else 1
    if not found:
        return None
    single = found[0] if len(found) == 1 else []
    return rules.token_class(single[1]) if len(single) == 2 and single[0].lower() in ("bearer", "token") else "unknown"


def env_class(real_gh: str, env: Mapping[str, str]) -> str:
    """GH_TOKEN, GITHUB_TOKEN, else the gh login, whose class ``credential_identity`` may already have read."""
    token = env.get("GH_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip()
    if token or not real_gh or "github.com" in rules.SEEN_CLASSES:
        return rules.token_class(token) if token else rules.SEEN_CLASSES.get("github.com", "unknown")
    try:
        done = auth_token(real_gh, env, "github.com", timeout=5)
        token = done.stdout.strip() if done.returncode == 0 else ""
        cause = f"exited {done.returncode}" if done.returncode else "returned no credential"
    except Exception as exc:  # noqa: BLE001 - a ledger field never stands between a call and GitHub
        token, cause = "", f"failed ({type(exc).__name__})"
    if not token:
        print(f"hstack/gh: call ledger auth token lookup for github.com {cause}; recording unknown", file=sys.stderr)
    return rules.token_class(token)
