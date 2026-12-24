#!/usr/bin/env python3
"""The credential a git URL may carry (``https://user:token@host/...``), kept out of messages and process lists.

``gated-pytest.sh --remote`` reads origin's push URL to look at the push destination itself, never at a fetch mirror.
Given to git as an argument, that URL is readable in ``ps`` by every user of the host, twice: git repeats it to its
``remote-https`` child. So the URL loses its userinfo before git starts, and git gets the credential through its
environment, which only the same user can read (hstack#7279).

Guard tests: tests/test_agent_pytest_url.py
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import unquote

#: The userinfo of a URL, up to the LAST ``@`` before its path: a password may hold an unescaped one.
_URL_USERINFO = re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s]+@", re.IGNORECASE)
_HTTP_URL = re.compile(r"(?P<scheme>https?)://(?P<userinfo>[^/\s]+)@(?P<host>[^/\s@]+)(?P<rest>/\S*)?", re.IGNORECASE)
PASSWORD_ENV = "HSTACK_AGENT_PYTEST_GIT_PASSWORD"
#: Answers git's ``get`` with the variable's value; the text itself holds no secret.
_HELPER = f"""!f() {{ test "$1" = get && printf 'password=%s\\n' "${PASSWORD_ENV}"; }}; f"""


def scrubbed(text: str) -> str:
    """``text`` with every URL's userinfo replaced by ``[redacted]``."""
    return _URL_USERINFO.sub(r"\1[redacted]@", text)


def without_credential(argv: list[str], environ: Mapping[str, str]) -> tuple[list[str], dict[str, str] | None]:
    """A git ``argv`` whose http(s) URL lost its userinfo, and the environment that gives git the same credential
    (``GIT_CONFIG_COUNT``, git 2.31); any other argv unchanged, with None (inherit).

    The user name is ``credential.<url>.username``. A password also replaces the configured helpers for that host, as
    it did inside the URL; without one they are still asked. Nothing is prompted for: git puts the user name, which
    may be the token itself, in the arguments of the askpass program (an empty ``GIT_ASKPASS`` runs none). An ssh
    URL's user name is no secret and stays."""
    found = [(at, url) for at, word in enumerate(argv) if (url := _HTTP_URL.fullmatch(word))]
    if argv[:1] != ["git"] or not found:
        return argv, None
    clean, env, settings = list(argv), dict(environ), list[tuple[str, str]]()
    for at, url in found:
        base = f"{url['scheme']}://{url['host']}"
        clean[at] = base + (url["rest"] or "")
        user, colon, password = url["userinfo"].partition(":")
        settings.append((f"credential.{base}.username", unquote(user)))
        if colon:
            env[PASSWORD_ENV] = unquote(password)
            settings += [(f"credential.{base}.helper", ""), (f"credential.{base}.helper", _HELPER)]
    env["GIT_ASKPASS"], env["GIT_TERMINAL_PROMPT"] = "", "0"
    first = int(env.get("GIT_CONFIG_COUNT") or 0)
    for index, (key, value) in enumerate(settings, start=first):
        env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
    env["GIT_CONFIG_COUNT"] = str(first + len(settings))
    return clean, env
