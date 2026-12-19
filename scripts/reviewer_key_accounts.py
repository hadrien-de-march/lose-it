#!/usr/bin/env python3
"""Map each reviewer OAuth key of a ``.env`` file to its Claude account, never printing a token (hstack#4534).

OPERATOR-RUN. A ``claude setup-token`` token cannot read ``/api/oauth/profile`` (403), so the
account behind a key is found from what the Messages API sends back: one POST per key to
``/v1/messages`` with ``max_tokens: 1``, the ``oauth-2025-04-20`` beta and the Claude Code system
line. The answer's headers carry the subscription's 7-day utilization, its 7-day reset instant
and the organization id. The reset instant is unique per account, so matching it (and the
utilization) to each account's claude.ai usage page names the account of every key.

The keys probed are the ``_TOKEN_KEYS`` list of the sibling ``load-runner-tokens.sh`` -- the list
every reviewer rung's runner reads -- never a list of this file's own.

What it prints, per key: the variable name, the HTTP status, those three headers (the reset in
Europe/Paris), or ``absent``. Nothing else of the request or the answer: no token, no other
header, no body. A failed request prints only the exception's type, because some messages
(an invalid header value) quote the header that carried the token.

Usage: reviewer_key_accounts.py --env-file <path> [--model <id>]
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

API_URL = "https://api.anthropic.com/v1/messages"
#: The smallest current model; one output token of it is the whole cost of a probe.
DEFAULT_MODEL = "claude-haiku-5-5"
SYSTEM_LINE = "You are Claude Code, Anthropic's official CLI for Claude."
LOADER = Path(__file__).resolve().with_name("load-runner-tokens.sh")
UTILIZATION = "anthropic-ratelimit-unified-7d-utilization"
RESET = "anthropic-ratelimit-unified-7d-reset"
ORGANIZATION = "anthropic-organization-id"
PARIS = ZoneInfo("Europe/Paris")
TIMEOUT_S = 30.0
COLUMNS = ("variable", "http", "7d utilization", "7d reset (Paris)", "organization id")

#: ``(request, timeout) -> (status, headers)``; injected by the tests, so none reaches the network.
Opener = Callable[[urllib.request.Request, float], tuple[int, Mapping[str, str]]]


def loader_keys(loader: Path = LOADER) -> list[str]:
    """The ``_TOKEN_KEYS=( ... )`` array of ``load-runner-tokens.sh``, in its order."""
    text = loader.read_text(encoding="utf-8")
    match = re.search(r"^_TOKEN_KEYS=\(\n(.*?)^\)", text, re.MULTILINE | re.DOTALL)
    if match is None:
        raise SystemExit(f"reviewer_key_accounts: no _TOKEN_KEYS=( ... ) array in {loader}")
    keys = [line.strip() for line in match.group(1).splitlines() if line.strip()]
    bad = [key for key in keys if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key)]
    if not keys or bad:
        raise SystemExit(f"reviewer_key_accounts: unexpected _TOKEN_KEYS entries in {loader}: {bad or 'none'}")
    return keys


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def loader_value(lines: list[str], key: str) -> str | None:
    """The value ``load-runner-tokens.sh`` emits for ``key``, or None when it emits none.

    Byte for byte the loader's ``_read_key``: the FIRST line matching
    ``sed 's/^[[:space:]]*\\(export[[:space:]]*\\)\\{0,1\\}KEY=//p' | head -1``, its remainder
    untouched (no whitespace strip), absent when empty, then one wrapping quote pair removed and
    absent again when that leaves nothing. A later line is never read, so the probe sends exactly
    the token the runner would.
    """
    pattern = re.compile(r"^\s*(?:export\s*)?" + re.escape(key) + r"=(.*)$")
    first = next((match.group(1) for match in map(pattern.match, lines) if match is not None), None)
    if not first:
        return None
    return _strip_quotes(first) or None


def env_values(env_file: Path, keys: list[str]) -> dict[str, str]:
    """``{key: value}`` for every key the loader would emit from ``env_file``."""
    # sed splits on LF alone; str.splitlines would also split on VT, FF, U+2028 and others.
    lines = env_file.read_text(encoding="utf-8").split("\n")
    values = {key: loader_value(lines, key) for key in keys}
    return {key: value for key, value in values.items() if value is not None}


def build_request(token: str, model: str) -> urllib.request.Request:
    """The one probe: a 1-token Messages call authenticated the way Claude Code authenticates."""
    body = json.dumps(
        {"model": model, "max_tokens": 1, "system": SYSTEM_LINE, "messages": [{"role": "user", "content": "ping"}]}
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "anthropic-beta": "oauth-2025-04-20",
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    return urllib.request.Request(API_URL, data=body.encode("utf-8"), headers=headers, method="POST")


def default_open(request: urllib.request.Request, timeout: float) -> tuple[int, Mapping[str, str]]:
    """POST and return the status and headers. The body is never read, success or error."""
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
            return int(response.status), dict(response.headers.items())
    except urllib.error.HTTPError as error:
        headers = dict(error.headers.items()) if error.headers is not None else {}
        error.close()
        return int(error.code), headers


def paris_time(raw: str) -> str:
    """A reset header (epoch seconds or ISO 8601) in Europe/Paris; the raw value if it is neither."""
    try:
        instant = datetime.fromtimestamp(float(raw), tz=PARIS) if re.fullmatch(r"\d+(\.\d+)?", raw) else None
        if instant is None:
            instant = datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(PARIS)
    except (ValueError, OverflowError, OSError):
        return f"unparsed:{raw}"
    return instant.strftime("%a %d %b %H:%M %Z")


def error_cause(error: BaseException) -> str:
    """``error:<type>``, plus the type of a URLError's reason (``URLError(gaierror)`` = DNS,
    ``URLError(SSLCertVerificationError)`` = TLS). TYPES only: a message can quote the token's header."""
    reason = error.reason if isinstance(error, urllib.error.URLError) else None
    inner = f"({type(reason).__name__})" if isinstance(reason, BaseException) else ""
    return f"error:{type(error).__name__}{inner}"


def probe_row(key: str, token: str | None, model: str, opener: Opener) -> tuple[str, ...]:
    """One table row; a probe that raised reads ``error:<type>`` in the http column."""
    if token is None:
        return (key, "absent", "-", "-", "-")
    try:
        status, headers = opener(build_request(token, model), TIMEOUT_S)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as error:
        return (key, error_cause(error), "-", "-", "-")
    lower = {name.lower(): value for name, value in headers.items()}
    reset = lower.get(RESET)
    return (
        key,
        str(status),
        lower.get(UTILIZATION, "-"),
        paris_time(reset) if reset else "-",
        lower.get(ORGANIZATION, "-"),
    )


def render(rows: list[tuple[str, ...]]) -> str:
    """A fixed-width text table with a header row."""
    table = [COLUMNS, *rows]
    widths = [max(len(row[index]) for row in table) for index in range(len(COLUMNS))]
    lines = ["  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip() for row in table]
    return "\n".join(lines)


def main(argv: list[str] | None = None, opener: Opener = default_open) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--env-file", required=True, type=Path, help="the .env file holding the reviewer keys")
    parser.add_argument("--model", default=DEFAULT_MODEL, help=f"the model of the probe (default {DEFAULT_MODEL})")
    args = parser.parse_args(argv)
    if not args.env_file.is_file():
        print(f"reviewer_key_accounts: {args.env_file} is not a readable file; nothing was sent.", file=sys.stderr)
        return 2
    keys = loader_keys()
    values = env_values(args.env_file, keys)
    rows = [probe_row(key, values.get(key), args.model, opener) for key in keys]
    print(render(rows))
    failed = [row[0] for row in rows if row[1].startswith("error:")]
    if failed:
        print(f"reviewer_key_accounts: no answer from {API_URL} for {', '.join(failed)}, so no account is named "
              "for them; the http column gives the cause (URLError = network/DNS/TLS, TimeoutError = "
              f"no answer within {TIMEOUT_S:.0f} s).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
