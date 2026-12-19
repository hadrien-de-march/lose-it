"""Refresh a Codex ChatGPT login's access token the way the Codex CLI does, for the weekly-headroom gate.

hstack#6072: the gate in ``codex_weekly_headroom.py`` skips a codex rung BEFORE ``codex`` runs when it cannot read
the usage (fail closed, OPERATOR RULING 2026-10-05), and only a codex run refreshed the login's access token. So once
that token expired, ``codex`` never ran again on the host, the token never refreshed, and only an operator re-login
cleared it. The gate now calls :func:`refresh` once on an HTTP 401: one POST to the OAuth token endpoint and no model
call, so no credit is spent.

The request is the Codex CLI's own, read from codex-cli 0.170.0 (the native binary of ``@openai/codex``, crate
``codex-login``, ``login/src/auth/manager.rs``): ``POST https://auth.openai.com/oauth/token``, form encoded
(``application/x-www-form-urlencoded``), with ``grant_type=refresh_token``, ``refresh_token`` and the CLI's client
id. The answer's ``access_token``, ``id_token`` and ``refresh_token`` replace the stored ones and ``last_refresh`` is
stamped, as the CLI does. The CLI's lock file, ``auth.lock`` beside ``auth.json``, serialises this with any codex run
and any other gate on the host: a refresh token used twice may be refused as reused.

No token, no answer body and no file content is ever printed, logged or put in an exception: only HTTP statuses and
an OAuth error code that is a short identifier. ``auth.json`` is replaced atomically, mode 600, keeping its owner.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pwd
import re
import socket
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

TOKEN_URL: Final = "https://auth.openai.com/oauth/token"
#: The Codex CLI's OAuth client id (codex-cli 0.170.0, ``login/src/auth/manager.rs``).
CLIENT_ID: Final = "app_EMoamEEZ73f0CkXaXp7hrann"
LOCK_NAME: Final = "auth.lock"
LOCK_WAIT_SECONDS: Final = 10.0
HTTP_TIMEOUT_SECONDS: Final = 10.0
MAX_RESPONSE_BYTES: Final = 100_000
#: The token endpoint's answers that mean the refresh token itself is refused (revoked, expired, reused).
REFUSED_STATUSES: Final = frozenset({400, 401, 403})
_ERROR_CODE: Final = re.compile(r"[a-z0-9_.-]{1,64}")

#: ``(url, form body, timeout) -> (status, body)`` for any HTTP answer; raises ``OSError`` when none arrived.
Post = Callable[[str, bytes, float], tuple[int, bytes]]
Tokens = dict[str, str]


class RefreshError(Exception):
    """The token could not be refreshed. ``dead``: the login itself is refused, so only a re-login heals it."""

    def __init__(self, dead: bool, detail: str) -> None:
        super().__init__(detail)
        self.dead = dead
        self.detail = detail

    @property
    def cause(self) -> str:
        """The gate's cause token: ``http_401`` keeps a dead login on the credential-health path (agent-review.sh)."""
        return "http_401" if self.dead else "token_refresh_failed"

    @property
    def reason(self) -> str:
        """The gate's one-line reason: what was refused, and what heals it."""
        then = relogin_hint() if self.dead else "the next review tries again"
        return f"the usage endpoint answered HTTP 401 (access token expired or revoked) and {self.detail}; {then}"


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the refresh token to a host this module did not pin."""

    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def relogin_hint() -> str:
    """The operator's command that heals a dead login on THIS host, as the account running the gate."""
    user = pwd.getpwuid(os.geteuid()).pw_name
    return f"re-login needed: ssh -t root@{socket.gethostname()} 'sudo -u {user} -H codex login --device-auth'"


def post_form(url: str, body: bytes, timeout: float) -> tuple[int, bytes]:
    """One form POST to the pinned endpoint, TLS verified, redirects refused; an error answer keeps its body."""
    request = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "User-Agent": "codex-weekly-headroom-gate/1",
        },
        method="POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirects()).open(request, timeout=timeout) as response:
            return int(response.status), response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with contextlib.suppress(OSError):  # the status alone decides; an unreadable error body is no code
            return int(exc.code), exc.read(MAX_RESPONSE_BYTES + 1)
        return int(exc.code), b""


def _error_code(body: bytes) -> str:
    """The OAuth error code of a refusal when it is a short identifier; never any other byte of the body."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else error
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else ""


def _answer_tokens(raw: bytes) -> Tokens:
    """The refreshed tokens of a 200 answer; the access token is required, the other two kept when present."""
    try:
        payload = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_RESPONSE_BYTES else None
    except (UnicodeDecodeError, ValueError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("access_token"), str) or not payload["access_token"]:
        raise RefreshError(False, "the token endpoint answered HTTP 200 without an access token")
    keys = ("access_token", "id_token", "refresh_token")
    return {key: payload[key] for key in keys if isinstance(payload.get(key), str) and payload[key]}


def _exchange(refresh_token: str, post: Post, timeout: float) -> Tokens:
    """The one refresh request, its refusal named by status and error code only."""
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLIENT_ID}
    try:
        status, raw = post(TOKEN_URL, urllib.parse.urlencode(form).encode("ascii"), timeout)
    except OSError as exc:
        raise RefreshError(False, f"the token endpoint could not be reached ({type(exc).__name__})") from None
    if status in REFUSED_STATUSES:
        code = _error_code(raw)
        raise RefreshError(True, f"the token endpoint refused the refresh (HTTP {status}{', ' + code if code else ''})")
    if status != 200:
        raise RefreshError(False, f"the token endpoint answered HTTP {status}")
    return _answer_tokens(raw)


@contextlib.contextmanager
def _locked(home: Path, wait: float) -> Iterator[None]:
    """Hold the CLI's ``auth.lock`` (flock) for the read-refresh-write, waiting at most ``wait`` seconds."""
    try:
        fd = os.open(home / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise RefreshError(False, f"the lock {home / LOCK_NAME} cannot be opened ({type(exc).__name__})") from None
    try:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RefreshError(False, f"{home / LOCK_NAME} stayed locked for {wait:g}s") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)


def _read_auth(auth_path: Path) -> dict[str, object]:
    try:
        auth = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise RefreshError(False, f"the auth file cannot be read again ({type(exc).__name__})") from None
    if not isinstance(auth, dict):
        raise RefreshError(True, "the auth file is not a JSON object")
    return auth


class _Stage:
    """A temp file beside the auth file, made BEFORE the refresh: the endpoint may rotate the refresh token, and a
    rotated token that cannot be saved loses the login, so a directory this process cannot write fails first."""

    def __init__(self, target: Path) -> None:
        self.target = target
        try:
            info = target.stat()
            self.fd, name = tempfile.mkstemp(prefix=".auth.json.", suffix=".tmp", dir=target.parent)
        except OSError as exc:
            raise RefreshError(False, f"no temp file can be made beside the auth file ({type(exc).__name__})") from None
        self.path = Path(name)
        try:
            os.fchmod(self.fd, 0o600)
            if (info.st_uid, info.st_gid) != (os.geteuid(), os.getegid()):
                os.fchown(self.fd, info.st_uid, info.st_gid)
        except OSError as exc:
            self.discard()
            raise RefreshError(False, f"the temp file cannot take mode 600 and the auth file's owner "
                                      f"({type(exc).__name__})") from None

    def commit(self, auth: dict[str, object]) -> None:
        """Write, flush and rename over the auth file: a reader sees the old file or the new one, never a part."""
        data = (json.dumps(auth, indent=2) + "\n").encode("utf-8")
        fd, self.fd = self.fd, -1  # the file object below owns and closes it
        try:
            with os.fdopen(fd, "wb", closefd=True) as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(self.path, self.target)
        except OSError as exc:
            raise RefreshError(True, f"the refreshed tokens could not be saved ({type(exc).__name__})") from None

    def discard(self) -> None:
        if self.fd >= 0:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = -1
        with contextlib.suppress(FileNotFoundError):
            self.path.unlink()


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _stored_tokens(auth: dict[str, object]) -> dict[str, object]:
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict):
        raise RefreshError(True, "the auth file carries no tokens object")
    return tokens


def _refresh_locked(auth_path: Path, stale_token: str, post: Post, timeout: float, now: datetime) -> str:
    auth = _read_auth(auth_path)
    tokens = _stored_tokens(auth)
    current = tokens.get("access_token")
    if isinstance(current, str) and current and current != stale_token:
        return current  # another codex run or gate refreshed it while this one waited for the lock
    refresh_token = tokens.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise RefreshError(True, "the auth file carries no refresh token")
    stage = _Stage(auth_path)
    try:
        fresh = _exchange(refresh_token, post, timeout)
        tokens.update(fresh)
        auth["last_refresh"] = _stamp(now)
        stage.commit(auth)
    finally:
        stage.discard()
    return fresh["access_token"]


def refresh(auth_path: Path, stale_token: str, *, post: Post = post_form, timeout: float = HTTP_TIMEOUT_SECONDS,
            now: datetime | None = None, lock_wait: float = LOCK_WAIT_SECONDS) -> str:
    """A fresh access token for the login at ``auth_path``, saved there; :class:`RefreshError` when there is none.

    ``stale_token`` is the token the usage endpoint refused: when the file already holds another one, a concurrent
    refresh won and that token is returned without a request.
    """
    with _locked(auth_path.parent, lock_wait):
        return _refresh_locked(auth_path, stale_token, post, timeout, now or datetime.now(UTC))
