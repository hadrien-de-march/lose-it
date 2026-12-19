"""GitHub I/O of the Claude review grant ledger: the ledger token, the ``gh`` transport, reads and writes.

The rules are ``claude_review_grants_rules.py`` (pure); the command line is ``claude_review_grants.py``.
Founders' decisions, 2026-12-16 (hstack#6573); design: ``docs/plans/2026-12-16-claude-review-budget.md``,
"1. The ledger" and "2. The ledger token".

THE TOKEN. The fleet ledger's token lives in its own file (``AGENT_REVIEW_GRANT_LEDGER_TOKEN_FILE``, default
``$HOME/.config/hstack/agent-review-grant-ledger-token``), never in a ``.env`` a reviewer CLI inherits. It is
read here, at the moment the helper calls GitHub, and handed to ``gh`` as ``GH_TOKEN`` in the environment
of that child process only: never exported to ``os.environ``, never printed, never written. When the
ledger is the job's own repository and the file is absent, the job's own ``GH_TOKEN`` is used.

FAIL CLOSED. Every failure (no token, a ``gh`` error, a timeout, an unparsable answer, a page limit) raises
:class:`Unprovable` with a stable cause; the caller exits 11 and no Claude rung is invoked.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

sys.path.insert(0, str(Path(__file__).resolve().parent))

import claude_review_grants_rules as rules  # noqa: E402

TOKEN_FILE_ENV = "AGENT_REVIEW_GRANT_LEDGER_TOKEN_FILE"
DEFAULT_TOKEN_FILE = Path(".config") / "hstack" / "agent-review-grant-ledger-token"
#: A listing longer than this is refused as unprovable rather than read partially.
MAX_ITEMS = 5000
CREATED = "created"
TAKEN = "taken"
_STATUS_RE = re.compile(r"HTTP/\S+ ([0-9]{3})")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class Unprovable(RuntimeError):
    """The ledger could not be read or written with certainty; ``cause`` is a stable machine token."""

    def __init__(self, cause: str, detail: str) -> None:
        super().__init__(f"{detail} [{cause}]")
        self.cause = cause
        self.detail = detail


@dataclass(frozen=True)
class Response:
    """An HTTP answer: status code and parsed JSON body (None when empty)."""

    status: int
    body: object


class Api(Protocol):
    """The GitHub REST calls the ledger needs; :class:`GhApi` is the real one."""

    def send(self, method: str, path: str, payload: Mapping[str, object] | None = None) -> Response: ...

    def listing(self, path: str) -> list[dict[str, object]]: ...


def valid_repo(name: str) -> bool:
    """An ``owner/name`` repository."""
    return bool(_REPO_RE.fullmatch(name))


def ledger_token(ledger: str, job_repo: str, environ: Mapping[str, str], home: Path) -> str | None:
    """The ledger token from its file; None means "use the job's own GH_TOKEN" (own-repository ledger only)."""
    path = Path(environ.get(TOKEN_FILE_ENV) or home / DEFAULT_TOKEN_FILE)
    if not path.exists() and not path.is_symlink():
        if ledger.lower() != job_repo.lower():
            detail = f"ledger {ledger} is not this repository ({job_repo}); token file {path} is absent"
            raise Unprovable("no_token_file", detail)
        if not environ.get("GH_TOKEN"):
            detail = f"ledger {ledger} is this repository but GH_TOKEN is empty and {path} is absent"
            raise Unprovable("no_job_token", detail)
        return None
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise Unprovable("token_file_unreadable", f"token file {path} cannot be read: {type(exc).__name__}") from None
    if not text or any(char.isspace() for char in text):
        raise Unprovable("token_file_empty", f"token file {path} holds no single token")
    return text


def parse_response(text: str) -> Response:
    """Status and JSON body of ``gh api -i`` output (headers, a blank line, the body)."""
    match = _STATUS_RE.match(text)
    if match is None:
        raise Unprovable("unparsable", "`gh api -i` printed no HTTP status line")
    parts = re.split(r"\r?\n\r?\n", text, maxsplit=1)
    raw = parts[1].strip() if len(parts) == 2 else ""
    try:
        body: object = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        raise Unprovable("unparsable", f"HTTP {match.group(1)} answer is not JSON") from None
    return Response(int(match.group(1)), body)


def json_values(text: str) -> list[object]:
    """Every JSON value in ``text`` (``gh --jq`` prints one per result)."""
    decoder, index = json.JSONDecoder(), 0
    values: list[object] = []
    while True:
        while index < len(text) and text[index].isspace():
            index += 1
        if index == len(text):
            return values
        value, index = decoder.raw_decode(text, index)
        values.append(value)


class GhApi:
    """``gh api`` with the ledger token in the child's environment only."""

    __slots__ = ("_env", "_secret", "_timeout")

    def __init__(self, token: str | None, timeout: float) -> None:
        self._env = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        if token is not None:
            self._env["GH_TOKEN"] = token
        # The effective child token, so an inherited job GH_TOKEN (own-repository ledger) is redacted too.
        self._secret = self._env.get("GH_TOKEN", "")
        self._timeout = timeout

    def __repr__(self) -> str:
        return "GhApi(token=<hidden>)"

    def _scrub(self, text: str) -> str:
        return text.replace(self._secret, "<hidden>") if self._secret else text

    def _run(self, args: list[str], stdin: str | None) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True,
                                  timeout=self._timeout, env=self._env, check=False)
        except subprocess.TimeoutExpired:
            raise Unprovable("timeout", f"`gh {args[1] if len(args) > 1 else ''}` ran past {self._timeout} s") from None
        except OSError as exc:
            raise Unprovable("gh_unavailable", f"`gh` could not start: {exc.strerror}") from None

    def send(self, method: str, path: str, payload: Mapping[str, object] | None = None) -> Response:
        args = ["api", "-i", "--method", method, path] + (["--input", "-"] if payload is not None else [])
        done = self._run(args, json.dumps(payload) if payload is not None else None)
        try:
            response = parse_response(done.stdout)
        except Unprovable as exc:
            stderr = self._scrub(done.stderr.strip())[:200]
            raise Unprovable(exc.cause, f"{method} {path}: {exc.detail}; {stderr}") from None
        # gh exits non-zero on an HTTP error (422 already_exists stays readable); after a success status a
        # non-zero exit means the transfer failed, so the write is not proven.
        if done.returncode != 0 and response.status < 400:
            stderr = self._scrub(done.stderr.strip())[:200]
            detail = f"{method} {path} exited {done.returncode} after HTTP {response.status}: {stderr}"
            raise Unprovable("gh_failed", detail)
        return response

    def listing(self, path: str) -> list[dict[str, object]]:
        done = self._run(["api", "--paginate", path, "--jq", ".[]"], None)
        if done.returncode != 0:
            stderr = self._scrub(done.stderr.strip())[:200]
            raise Unprovable("gh_failed", f"GET {path} exited {done.returncode}: {stderr}")
        try:
            rows = json_values(done.stdout)
        except json.JSONDecodeError:
            raise Unprovable("unparsable", f"GET {path} printed a value that is not JSON") from None
        return checked_rows(path, rows)


def checked_rows(path: str, rows: list[object]) -> list[dict[str, object]]:
    """A listing's rows, each an object, at most :data:`MAX_ITEMS`."""
    if len(rows) > MAX_ITEMS:
        raise Unprovable("page_limit", f"GET {path} listed {len(rows)} items, over {MAX_ITEMS}")
    if not all(isinstance(row, dict) for row in rows):
        raise Unprovable("unparsable", f"GET {path} listed a value that is not an object")
    return [row for row in rows if isinstance(row, dict)]


def field_str(row: Mapping[str, object], name: str) -> str:
    """A string field of a GitHub object (``null`` reads as ``""``)."""
    value = row.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise Unprovable("unparsable", f"field {name} is {type(value).__name__}, expected a string")
    return value


def field_int(row: Mapping[str, object], name: str) -> int:
    """An integer field of a GitHub object."""
    value = row.get(name)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Unprovable("unparsable", f"field {name} is {type(value).__name__}, expected an integer")
    return value


def to_comment(row: Mapping[str, object]) -> rules.Comment:
    """A GitHub issue comment object as a :class:`rules.Comment`."""
    user = row.get("user")
    login = field_str(user, "login") if isinstance(user, dict) else ""
    issue_url = field_str(row, "issue_url")
    number = issue_url.rsplit("/", 1)[-1]
    if not number.isdigit():
        raise Unprovable("unparsable", f"comment {row.get('id')} names no issue ({issue_url!r})")
    return rules.Comment(field_int(row, "id"), int(number), login, field_str(row, "author_association"),
                         field_str(row, "body"), field_str(row, "created_at"))


def to_issue(row: Mapping[str, object]) -> rules.Issue:
    """A GitHub issue object as a :class:`rules.Issue`."""
    labels = row.get("labels")
    rows = labels if isinstance(labels, list) else []
    names = tuple(field_str(label, "name") for label in rows if isinstance(label, dict))
    return rules.Issue(field_int(row, "number"), field_str(row, "state"), names, field_str(row, "body"),
                       field_str(row, "created_at"), field_str(row, "html_url"))
