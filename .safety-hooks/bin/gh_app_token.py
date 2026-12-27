#!/usr/bin/env python3
"""A GitHub App identity for named automation readers, so they stop spending the user's REST bucket (hstack#6943).

Every token of one GitHub user shares one 5,000-call hourly REST bucket. On 2026-12-21 automation readers ran it dry
three times, and every session's GitHub calls failed with it. A GitHub App installation has a bucket of its own; this
module gives that identity to any caller the host names, from the one place every gh call passes: the quota floor.

The floor calls :func:`adopt` for each REST read. The call is sent with the installation token in ``GH_TOKEN`` when an
App is configured, the read is a ``gh api`` GET on github.com under one of the App's ``owners``, its caller (as the call
ledger names it) is one of the App's ``callers``, and the installation has the permission that endpoint needs. Writes
never move: a comment, a seal or a merge keeps the user's identity, so author checks and branch rules see no change.

Configuration, one per host, never in a repository (it names an App of the operator's account):

* ``HSTACK_GH_APP_ID``, ``HSTACK_GH_APP_INSTALLATION_ID``, ``HSTACK_GH_APP_KEY_PATH``, ``HSTACK_GH_APP_OWNERS`` and
  ``HSTACK_GH_APP_CALLERS`` (comma-separated) in the environment, all five together; else
* the JSON file ``HSTACK_GH_APP_CONFIG`` names, by default ``~/.hstack/github-app/automation.json``:
  ``{"app_id": 1, "installation_id": 2, "private_key_path": "~/...pem", "owners": [...], "callers": [...]}``, with
  ``"refused_reads": true`` for a read of ANY caller that the user's bucket refuses (``adopt_refused``).

No configuration: nothing changes, nothing is said. ``HSTACK_GH_APP=0`` turns it off for one process tree. One that
cannot be used (malformed, a key file missing, unreadable or open to others, GitHub refusing the token) is said in ONE
stderr line naming the cause, and that call keeps the user's token.
The installation token is cached in memory for the process and in a 0600 file under the quota directory, and renewed
:data:`RENEW_MARGIN_SECONDS` before it expires. The private key never leaves its file (``openssl`` is given its
path); no token, JWT or key byte is ever printed, logged or put in an error. Docs: docs/github-app-automation.md.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gh_quota_argv as rules  # noqa: E402 - the sibling file

API = "https://api.github.com"
SWITCH_ENV = "HSTACK_GH_APP"
CONFIG_ENV = "HSTACK_GH_APP_CONFIG"
DEFAULT_CONFIG = "~/.hstack/github-app/automation.json"
ENV_KEYS = {"app_id": "HSTACK_GH_APP_ID", "installation_id": "HSTACK_GH_APP_INSTALLATION_ID",
            "private_key_path": "HSTACK_GH_APP_KEY_PATH", "owners": "HSTACK_GH_APP_OWNERS",
            "callers": "HSTACK_GH_APP_CALLERS"}
#: A cached token with less than this left is replaced (the brief of hstack#6943: five minutes before expiry).
RENEW_MARGIN_SECONDS = 300
#: GitHub refuses a JWT that expires more than 10 minutes ahead; the issue time is backdated for clock drift.
JWT_LIFETIME_SECONDS = 540
JWT_BACKDATE_SECONDS = 60
TIMEOUT_SECONDS = 20
#: What :func:`adopt` returns: which identity the call is sent with.
IDENTITY_USER = "user"
IDENTITY_APP = "app"
IDENTITY_FALLBACK = "user-fallback"
#: The permission a repository endpoint's first segment after ``repos/<owner>/<repo>/`` needs (read level).
SEGMENT_PERMISSIONS = {"": "metadata", "actions": "actions", "issues": "issues", "pulls": "pull_requests",
                       "commits": "contents", "contents": "contents", "git": "contents", "branches": "contents",
                       "compare": "contents", "releases": "contents", "tags": "contents", "labels": "issues",
                       "milestones": "issues", "check-runs": "checks", "check-suites": "checks",
                       "statuses": "statuses", "collaborators": "metadata"}
#: ``actions/<this>`` reads another permission than the runs and workflows.
ACTIONS_CHILD_PERMISSIONS = {"runners": "administration", "variables": "actions_variables", "secrets": "secrets"}
#: ``commits/<sha>/<this>`` reads another permission than the commit itself.
COMMIT_CHILD_PERMISSIONS = {"check-runs": "checks", "check-suites": "checks", "status": "statuses",
                            "statuses": "statuses", "pulls": "pull_requests"}

TYPE_CHECKING = False
if TYPE_CHECKING:
    from urllib.error import HTTPError

Signer = Callable[[bytes], bytes]
Post = Callable[[str, Mapping[str, str]], bytes]


class AppTokenError(RuntimeError):
    """The App identity cannot be used. The message never carries the key, the JWT or a token."""


class AppConfig(NamedTuple):
    app_id: int
    installation_id: int
    private_key_path: Path
    owners: frozenset[str]  #: lower-case account names whose repositories the installation covers
    callers: frozenset[str]  #: caller labels as the call ledger writes them
    refused_reads: bool = False  #: for any caller's read that the user's bucket refuses


class AppToken(NamedTuple):
    token: str
    expires_at: float  #: seconds since the epoch
    permissions: Mapping[str, str]  #: what GitHub granted the installation, e.g. {"issues": "write"}


#: The token this process already holds, per (App, installation): a paginated or repeated read signs nothing again.
_MEMORY: dict[tuple[int, int], AppToken] = {}


def _names(raw: object, key: str, source: str) -> frozenset[str]:
    items = raw.split(",") if isinstance(raw, str) else raw
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise AppTokenError(f"{source}: `{key}` must be a list of names; got a {type(raw).__name__}")
    names = frozenset(item.strip() for item in items if item.strip())
    if not names:
        raise AppTokenError(f"{source}: `{key}` names nothing")
    return names


def _positive(raw: object, key: str, source: str) -> int:
    try:
        number = int(str(raw)) if not isinstance(raw, bool) else 0
    except ValueError:
        number = 0
    if number < 1:
        raise AppTokenError(f"{source}: `{key}` must be a positive integer; got {raw!r}")
    return number


def parse_config(raw: Mapping[str, object], source: str) -> AppConfig:
    """The validated configuration; every key is required, a missing or malformed one is named."""
    missing = [key for key in ENV_KEYS if key not in raw]
    if missing:
        raise AppTokenError(f"{source}: missing {', '.join(missing)} (all of {', '.join(ENV_KEYS)} are required)")
    key_path = raw["private_key_path"]
    if not isinstance(key_path, str) or not key_path.strip():
        raise AppTokenError(f"{source}: `private_key_path` must be a path; got {key_path!r}")
    if not isinstance(raw.get("refused_reads", False), bool):
        raise AppTokenError(f"{source}: `refused_reads` must be true or false; got {raw['refused_reads']!r}")
    return AppConfig(app_id=_positive(raw["app_id"], "app_id", source),
                     installation_id=_positive(raw["installation_id"], "installation_id", source),
                     private_key_path=Path(key_path).expanduser(),
                     owners=frozenset(name.lower() for name in _names(raw["owners"], "owners", source)),
                     callers=_names(raw["callers"], "callers", source),
                     refused_reads=raw.get("refused_reads") is True)


def load_config(env: Mapping[str, str]) -> AppConfig | None:
    """The environment's configuration, else the config file's; ``None`` when neither exists or it is switched off."""
    if env.get(SWITCH_ENV, "").strip() == "0":
        return None
    if any(env.get(name, "").strip() for name in ENV_KEYS.values()):
        given = {key: env[name] for key, name in ENV_KEYS.items() if env.get(name, "").strip()}
        return parse_config(given, "the HSTACK_GH_APP_* environment")
    path = Path(env.get(CONFIG_ENV, "").strip() or DEFAULT_CONFIG).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        raise AppTokenError(f"{path}: cannot be read ({type(exc).__name__})") from exc
    try:
        node = json.loads(text)
    except ValueError as exc:
        raise AppTokenError(f"{path}: is not JSON ({exc})") from exc
    if not isinstance(node, dict):
        raise AppTokenError(f"{path}: must hold a JSON object; got a {type(node).__name__}")
    return parse_config(node, str(path))


def check_key(path: Path) -> None:
    """Refuse a key that is missing, not a file, unreadable, or open to anyone but its owner (wider than 0600)."""
    try:
        mode = path.stat().st_mode
    except FileNotFoundError as exc:
        raise AppTokenError(f"the App private key {path} does not exist") from exc
    except OSError as exc:
        raise AppTokenError(f"the App private key {path} cannot be read ({type(exc).__name__})") from exc
    if not stat.S_ISREG(mode):
        raise AppTokenError(f"the App private key {path} is not a regular file")
    if mode & 0o077:
        raise AppTokenError(f"the App private key {path} has mode {stat.S_IMODE(mode):04o}, wider than 0600; "
                            f"run `chmod 600 {path}`")
    if not os.access(path, os.R_OK):
        raise AppTokenError(f"the App private key {path} is not readable by this user")


def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def openssl_signer(key_path: Path) -> Signer:
    """An RS256 signer that hands ``openssl`` the key's PATH; the key's bytes are never read here."""

    def sign(message: bytes) -> bytes:
        argv = ["openssl", "dgst", "-sha256", "-sign", str(key_path)]
        try:
            done = subprocess.run(argv, input=message, capture_output=True, check=False, timeout=TIMEOUT_SECONDS)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AppTokenError(f"could not run openssl to sign with {key_path} ({type(exc).__name__})") from exc
        if done.returncode != 0 or not done.stdout:
            said = " ".join(done.stderr.decode("utf-8", errors="replace").split())[:200] or "no stderr"
            raise AppTokenError(f"openssl could not sign with {key_path} (exit {done.returncode}): {said}")
        return done.stdout

    return sign


def encode_jwt(app_id: int, now: float, sign: Signer) -> str:
    """The App's JWT: issued a minute ago, valid nine more minutes, issuer the App id, signed RS256."""
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
    claims = {"iat": int(now) - JWT_BACKDATE_SECONDS, "exp": int(now) + JWT_LIFETIME_SECONDS, "iss": str(app_id)}
    payload = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    return f"{header}.{payload}.{_b64url(sign(f'{header}.{payload}'.encode('ascii')))}"


def http_post(url: str, headers: Mapping[str, str]) -> bytes:
    """One empty-body POST to GitHub; a refusal or an unreachable host is an :class:`AppTokenError`."""
    import urllib.error  # only a mint, once an hour, needs them: this file loads with every REST read
    import urllib.request

    request = urllib.request.Request(url, data=b"", headers=dict(headers), method="POST")  # noqa: S310 - fixed https
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as answer:  # noqa: S310 - fixed https URL
            body: bytes = answer.read()
            return body
    except urllib.error.HTTPError as exc:
        raise AppTokenError(f"GitHub refused the installation token (HTTP {exc.code}{_refusal(exc)})") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AppTokenError(f"GitHub could not be reached for the installation token ({type(exc).__name__})") from exc


def _refusal(exc: HTTPError) -> str:
    """GitHub's own sentence for a refused request (``Bad credentials``, ``Integration not found``), if readable."""
    try:
        node = json.loads(exc.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    message = node.get("message") if isinstance(node, dict) else None
    return f": {' '.join(message.split())[:200]}" if isinstance(message, str) else ""


def parse_token(raw: bytes) -> AppToken:
    """GitHub's answer: the token, its expiry and the granted permissions; any other shape is an error."""
    from datetime import datetime

    try:
        node = json.loads(raw)
        token, permissions = node["token"], node.get("permissions", {})
        expiry = datetime.fromisoformat(str(node["expires_at"]).replace("Z", "+00:00")).timestamp()
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AppTokenError(f"GitHub's installation token answer is not the documented shape ({type(exc).__name__})"
                            ) from exc
    if not isinstance(token, str) or not token or not isinstance(permissions, dict):
        raise AppTokenError("GitHub's installation token answer carries no token or no permissions object")
    return AppToken(token, expiry, {str(key): str(value) for key, value in permissions.items()})


def mint(config: AppConfig, now: float, sign: Signer, post: Post) -> AppToken:
    """A fresh installation token, asked for as the App."""
    headers = {"Authorization": f"Bearer {encode_jwt(config.app_id, now, sign)}",
               "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "hstack-gh-app-token"}
    return parse_token(post(f"{API}/app/installations/{config.installation_id}/access_tokens", headers))


def cache_path(root: Path, config: AppConfig) -> Path:
    return root / f"app-token-{config.app_id}-{config.installation_id}.json"


def read_cache(path: Path, now: float) -> AppToken | None:
    """The cached token when it has more than :data:`RENEW_MARGIN_SECONDS` left. An absent file is a silent miss; an
    unreadable or malformed one is said on stderr, by path and kind of failure (never its contents), and a fresh token
    replaces it."""
    try:
        node = json.loads(path.read_text(encoding="utf-8"))
        token = AppToken(node["token"], float(node["expires_at"]), dict(node["permissions"]))
        if not isinstance(token.token, str) or not token.token:
            raise TypeError("the cached token is not a non-empty string")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
        print(f"hstack/gh-app: WARN the installation token cache {path} could not be read ({type(exc).__name__}); "
              "minting a fresh token", file=sys.stderr)
        return None
    return token if token.expires_at - now > RENEW_MARGIN_SECONDS else None


def write_cache(path: Path, token: AppToken) -> None:
    """Replace the cache atomically; the file is mode 0600 from its first byte."""
    body = json.dumps({"token": token.token, "expires_at": token.expires_at, "permissions": dict(token.permissions)})
    scratch = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    descriptor = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(body)
    os.replace(scratch, path)


def installation_token(config: AppConfig, root: Path, now: float, sign: Signer | None = None,
                       post: Post = http_post) -> AppToken:
    """The token from memory, else the cache file, else a fresh one, minted under a lock so concurrent calls mint
    once. A cache that cannot be written costs a mint per call, which is said; it never costs the token."""
    memo = _MEMORY.get((config.app_id, config.installation_id))
    if memo is not None and memo.expires_at - now > RENEW_MARGIN_SECONDS:
        return memo
    path = cache_path(root, config)
    root.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(f"{path.name}.lock"), "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        token = read_cache(path, now)
        if token is None:
            token = mint(config, now, sign or openssl_signer(config.private_key_path), post)
            try:
                write_cache(path, token)
            except OSError as exc:
                print(f"hstack/gh-app: WARN the installation token could not be cached in {path} "
                      f"({type(exc).__name__}); it is minted again next call", file=sys.stderr)
    _MEMORY[(config.app_id, config.installation_id)] = token
    return token


def required_permission(endpoint: str) -> str | None:
    """The permission a ``repos/<owner>/<repo>/...`` read needs; ``None`` for an endpoint this module does not map
    (such a call keeps the user's token rather than risk a 403)."""
    segments = endpoint.split("?", 1)[0].strip("/").split("/")
    if len(segments) < 3 or segments[0] != "repos":
        return None
    head = segments[3] if len(segments) > 3 else ""
    if head == "commits" and len(segments) > 5:
        return COMMIT_CHILD_PERMISSIONS.get(segments[5])
    if head == "actions" and len(segments) > 4:
        return ACTIONS_CHILD_PERMISSIONS.get(segments[4], "actions")
    return SEGMENT_PERMISSIONS.get(head)


def caller_matches(label: str, callers: frozenset[str]) -> bool:
    """``label`` (as the ledger writes it) is listed, or is ``<python> -m <a listed module>``."""
    return label in callers or any(label.endswith(f" -m {name}") for name in callers)


def ledger_caller(env: Mapping[str, str]) -> str:
    """The caller label the call ledger writes for this call (same parent walk, same naming)."""
    from gh_quota_ledger import caller_label, parent_script

    return caller_label(env, parent_script(os.getppid())[0])


def path_owner(named: Sequence[str], gh_args: Sequence[str], env: Mapping[str, str]) -> str:
    """The owner a path names, ``{owner}/{repo}`` and ``:owner/:repo`` filled as gh fills them; ``""`` in doubt."""
    if not any(sign in part for part in named for sign in "{:"):
        return named[0].lower()
    from gh_porcelain_repo import _PLACEHOLDER_PAIRS, resolved_repo
    repo = resolved_repo(gh_args, env) if list(named) in _PLACEHOLDER_PAIRS else None
    return repo[1].split("/")[0] if repo is not None and repo[0] == "github.com" else ""


def eligible(config: AppConfig, gh_args: Sequence[str], env: Mapping[str, str]) -> str | None:
    """The permission this call needs when it may go out as the App (a ``gh api`` GET on github.com under one of the
    App's owners), else ``None``."""
    shape = rules.call_shape(gh_args)
    if shape["command"] != "api" or shape["method"] != "GET":
        return None
    hosts = {rules._normal_host(host) or "github.com" for host in rules.destination_hosts(gh_args, env)}
    segments = shape["endpoint"].strip("/").split("/")
    if hosts != {"github.com"} or len(segments) < 3 or path_owner(segments[1:3], gh_args, env) not in config.owners:
        return None
    return required_permission(shape["endpoint"])


def _app_token_for(config: AppConfig, gh_args: Sequence[str], env: Mapping[str, str], root: Path, now: float,
                   caller: str | None, sign: Signer | None, post: Post) -> AppToken | None:
    permission = eligible(config, gh_args, env)
    if permission is None or not caller_matches(caller if caller is not None else ledger_caller(env), config.callers):
        return None
    check_key(config.private_key_path)  # every call: a key removed or opened up stops the App at once, not in an hour
    token = installation_token(config, root, now, sign, post)
    if permission not in token.permissions:
        raise AppTokenError(f"installation {config.installation_id} of App {config.app_id} lacks the "
                            f"`{permission}` permission this read needs (403 resource not accessible); grant "
                            f"`{permission}: read` in the App's settings")
    return token


def adopt(env: MutableMapping[str, str], gh_args: Sequence[str], root: Path, *, now: float | None = None,
          caller: str | None = None, sign: Signer | None = None, post: Post = http_post) -> str:
    """Put the installation token in ``env["GH_TOKEN"]`` when this call qualifies; say which identity it uses.

    Never raises: an unusable App is one stderr line naming the cause, and the call keeps the user's token.
    """
    try:
        config = load_config(env)
        if config is None:
            return IDENTITY_USER
        token = _app_token_for(config, gh_args, env, root, time.time() if now is None else now, caller, sign, post)
    except Exception as exc:  # noqa: BLE001 - the App must never stand between a caller and GitHub
        reason = str(exc) if isinstance(exc, AppTokenError) else f"internal error ({type(exc).__name__})"
        print(f"hstack/gh-app: {reason}; this call uses the user's gh token", file=sys.stderr)
        return IDENTITY_FALLBACK
    if token is None:
        return IDENTITY_USER
    env["GH_TOKEN"] = token.token
    return IDENTITY_APP
