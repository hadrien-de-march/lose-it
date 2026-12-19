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
from collections.abc import Mapping, Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_quota_argv as rules  # noqa: E402 - the sibling file

#: The groups whose selector may name its own host (``gh pr view https://HOST/o/r/pull/1``, ``gh repo view H/o/r``).
URL_SELECTOR_GROUPS = ("pr", "issue", "repo")
#: Flags whose value is prose, never a selector.
_TEXT_FLAGS = ("-b", "--body", "-t", "--title", "-d", "--description")
_AUTH_FLAGS = ("-H", "--header")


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
        done = subprocess.run([real_gh, "auth", "token", "--hostname", "github.com"], capture_output=True,
                              text=True, timeout=5, env=dict(env), check=False)
        token = done.stdout.strip() if done.returncode == 0 else ""
        cause = f"exited {done.returncode}" if done.returncode else "returned no credential"
    except Exception as exc:  # noqa: BLE001 - a ledger field never stands between a call and GitHub
        token, cause = "", f"failed ({type(exc).__name__})"
    if not token:
        print(f"hstack/gh: call ledger auth token lookup for github.com {cause}; recording unknown", file=sys.stderr)
    return rules.token_class(token)
