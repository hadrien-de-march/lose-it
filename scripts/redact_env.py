#!/usr/bin/env python3
"""Mask secret values in an environment read from stdin (hstack#6210): ``env -0 | python3 scripts/redact_env.py``.

The agent Bash secrets guard (``agent_bash_guards_secrets``) refuses ``env``, ``printenv`` and ``docker inspect``
unless their output goes straight into this script, and refuses every env-file read. A key is secret when its name
contains, in any case, TOKEN, SECRET, PASSWORD, PASSWD, KEY, CREDENTIAL, PRIVATE, AUTH or COOKIE.

It parses no text with patterns (OPERATOR DECISION 2026-12-11 on hstack#6211, round 8, a redesign of the redactor):
every format below has record boundaries a parser gives it, so no value can run past a boundary it guessed.

* NUL-framed records (``env -0``, ``printenv -0``, ``/proc/<pid>/environ``): split ONLY at NUL, then at each record's
  FIRST ``=``; the value of a secret key is masked whole, and so is any value holding a newline (it could hide a
  second, newline-framed dump); each record is written on its own line.
* JSON (``docker inspect``, ``{{json ...}}``, a single JSON string): the whole input goes through ``json.loads`` and
  the parsed tree is walked. The WHOLE value under a secret key (a scalar, an object or a list) becomes the string
  ``"<redacted>"``, as does the ``value`` beside a secret Kubernetes ``name``; in every string holding ``=`` (a
  ``Config.Env`` entry ``NAME=value``, an argument ``--db-password=x``), everything after the first ``=`` whose text
  before it names a secret is masked, so a ``NAME=value`` string is split at its FIRST ``=`` whatever the name
  (``1TOKEN=x``). The output is the tree written back with ``json.dumps``: valid JSON.
* Env files (``.env``) are never read: shell quoting and line continuations cannot be bounded safely, so the guard
  refuses every read of one, and agents get secrets through the broker of hstack#6212 (OPERATOR DECISION 2026-12-11
  on hstack#6211, round 9).

Anything else (an env file, YAML, free text, JSON lines) is refused: nothing on stdout, exit 3. ``--keys-only``
prints only the key names of the NUL and JSON formats, one per line, never a value, and never reads inside a value
held under a secret key. A password in a URL's user part (``scheme://user:<masked>@host``) is masked in every value,
whatever its key, before any ``NAME=`` masking cuts the value. Bytes that are not UTF-8 pass through NUL-framed
records as they are.

Threat model (OPERATOR DECISIONS 2026-12-11 on hstack#6211): this masks what an agent prints by accident; a
determined hostile agent is answered by the broker redesign of hstack#6212, since ``python3 -c`` can always print the
environment.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator
from typing import TYPE_CHECKING, BinaryIO

MASK = "<redacted>"
UNKNOWN_FORMAT = 3
EMPTY_INPUT = ("the input is empty: the command before the pipe printed nothing, most likely because it failed (a "
               "missing or stopped container, a docker error); its own error is on stderr above")
# Matches a NAME only, never a value: it decides which keys are secret, not where a value ends.
SECRET_KEY = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY|CREDENTIAL|PRIVATE|AUTH|COOKIE", re.IGNORECASE)
_IDENTIFIER_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-")
if TYPE_CHECKING:
    # Read by type checkers only: a runtime ``X | Y`` alias fails on the Python 3.9 a bare ``python3`` may be (macOS).
    from typing import TypeAlias

    # UP040 is silenced below: the ``type`` statement it asks for is a syntax error on Python 3.9.
    JsonNode: TypeAlias = None | bool | int | float | str | list["JsonNode"] | dict[str, "JsonNode"]  # noqa: UP040


class UnknownFormat(ValueError):
    """The input is none of the formats this script can redact safely."""


def secret_key(key: str) -> bool:
    return SECRET_KEY.search(key) is not None


def _url(value: str) -> str:
    """``value`` with a URL password masked: everything between ``://user:`` and the LAST ``@`` (masking more than
    the password when a later ``@`` exists, never less). A later ``@`` is never read as a path character, even in
    ``https://h.example:8443/users/@alice``: ``h.example:8443/users/`` may as well be a user and a password holding
    a ``/`` (``https://user.name:123/x/@h:8443/db``), and no reading tells the two apart, so the redactor masks
    (hstack#6139 #6211, decided on #6723 after three review rounds each found a leak in a path-``@`` exception)."""
    scheme = value.find("://")
    at = value.rfind("@")
    if scheme < 0 or at < scheme:
        return value
    userinfo = value[scheme + 3:at]
    if ":" not in userinfo:
        return value
    return value[:scheme + 3] + userinfo.split(":", 1)[0] + ":" + MASK + value[at:]


def _assignment(text: str) -> str:
    """``text`` with everything after the first ``=`` whose prefix names a secret masked; a ``NAME=value`` string
    is split at its FIRST ``=`` (``1TOKEN=x`` included), and ``X=1 --api-token=y`` masks from the second. A URL
    password is masked FIRST, since a cut at ``?token=`` would otherwise keep the ``user:password@`` before it."""
    text = _url(text)
    for at, char in enumerate(text):
        if char == "=" and secret_key(text[:at]):
            return text[:at + 1] + MASK
    return text


def _record(record: str) -> str:
    """One NUL-framed record: its key is everything before its first ``=``; a secret or multi-line value is masked."""
    if "=" not in record:
        raise UnknownFormat("a NUL-framed record has no '='")
    key, value = record.split("=", 1)
    if secret_key(key) or "\n" in value:
        return f"{key}={MASK}"
    return f"{key}={_url(value)}"


def _records(text: str) -> list[str]:
    """The NUL-framed records of ``text``: each ends with a NUL and holds an ``=``. A stream cut partway through a
    record, or a record without ``=``, is refused, so a partial dump never passes as complete (hstack#6139 #6211)."""
    if not text.endswith("\0"):
        raise UnknownFormat("the NUL-framed stream ends partway through a record (no NUL after the last one)")
    records = text[:-1].split("\0")
    for number, record in enumerate(records, 1):
        if "=" not in record:
            raise UnknownFormat(f"NUL-framed record {number} has no '='")
    return records


def _secret_field(key: str, name: JsonNode) -> bool:
    """Whether the value under ``key`` is secret: a secret key, or the ``value`` beside a secret Kubernetes ``name``.
    Both masking and ``--keys-only`` use it, so neither ever reads inside such a value."""
    return secret_key(key) or (key == "value" and isinstance(name, str) and secret_key(name))


def _mask_node(node: JsonNode) -> JsonNode:
    """``node`` with every secret value masked whole; a masked value is the JSON string ``MASK``."""
    if isinstance(node, dict):
        name = node.get("name")
        return {key: MASK if _secret_field(key, name) else _mask_node(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_mask_node(item) for item in node]
    if isinstance(node, str):
        return _assignment(node)
    return node


def _parse_json(text: str) -> JsonNode:
    try:
        parsed: JsonNode = json.loads(text)
    except ValueError as exc:
        raise UnknownFormat("the input is neither NUL-framed records nor one whole JSON document") from exc
    return parsed


def redact(text: str) -> str:
    """``text`` with every secret value masked; raises ``UnknownFormat`` unless it is NUL-framed records or JSON."""
    if "\0" in text:
        return "".join(_record(record) + "\n" for record in _records(text))
    return json.dumps(_mask_node(_parse_json(text)), indent=2) + "\n"


def _walk_keys(node: JsonNode) -> Iterator[str]:
    """Every mapping key and every ``NAME`` of a ``NAME=value`` string of a parsed document, never a value, and
    nothing from inside a value held under a secret field."""
    if isinstance(node, dict):
        name = node.get("name")
        for key, value in node.items():
            yield key
            if not _secret_field(key, name):
                yield from _walk_keys(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_keys(item)
    elif isinstance(node, str) and "=" in node:
        name = node.split("=", 1)[0]
        if name and set(name) <= _IDENTIFIER_CHARS:
            yield name


def keys_only(text: str) -> str:
    """The key names of ``text``, one per line, never a value; raises ``UnknownFormat`` when no format reads it."""
    if "\0" in text:
        keys = [record.split("=", 1)[0] for record in _records(text)]
    else:
        keys = list(_walk_keys(_parse_json(text)))
    return "".join(key + "\n" for key in keys)


def main(argv: list[str] | None = None, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    """Read stdin, write it masked (or its key names, ``--keys-only``) to stdout; exit 3 on a format it cannot read."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keys-only", action="store_true", help="print only the key names, never a value")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    text = (stdin or sys.stdin.buffer).read().decode("utf-8", errors="surrogateescape")
    try:
        if not text.strip():
            raise UnknownFormat(EMPTY_INPUT)
        out = keys_only(text) if args.keys_only else redact(text)
    except UnknownFormat as exc:
        print(f"redact_env.py: refused, nothing printed: {exc}. Only NUL-framed records (env -0) and one JSON "
              "document are read; env files are never readable by agents (hstack#6212).", file=sys.stderr)
        return UNKNOWN_FORMAT
    target = stdout or sys.stdout.buffer
    target.write(out.encode("utf-8", errors="surrogateescape"))
    target.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
