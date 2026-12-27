#!/usr/bin/env python3
"""Which bucket a ``gh`` call's credential spends, for the call ledger (hstack#5526, #5791 review).

``credential_class`` reads ``user``, ``app_installation`` or ``unknown`` from a token's documented prefix only
(``gh_quota_argv.token_class``) and never logs any part of a token. Only a call whose every destination is
github.com is classified: gh sends another host its own token (``GH_ENTERPRISE_TOKEN``), so a github.com token never
speaks for it. An explicit ``Authorization`` header on ``gh api`` is the credential the call sends, so it wins over
the environment. ``login_tag`` tells two logins of one class apart, as each has its own bucket. ``adopt_refused`` moves
a read from the user's bucket to the App's. A separate file because ``gh_quota_argv.py`` sits at the 400-line cap.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping, MutableMapping, Sequence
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
#: How long the recorded class of a gh login is believed (``_recorded_class``).
LOGIN_CLASS_SECONDS = 3600.0
#: What this one gh call already looked up (``one_call``); None outside a call, so no answer outlives it.
_LOOKUPS: dict[tuple[str, ...], object] | None = None
#: The digest (``credential_identity``'s) of the gh login this process already read for github.com, else empty.
SEEN_LOGIN: list[str] = []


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
    done = once((*argv, *(f"{name}={env.get(name, '')}" for name in _TOKEN_ENV)),
                lambda: subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=dict(env),
                                       check=False))
    if done.returncode == 0 and done.stdout.strip() and bucket_host(host, env) == "":
        SEEN_LOGIN[:] = [_identity(done.stdout.strip())]
    return done


def _identity(token: str) -> str:
    """``gh_quota_argv.credential_identity``'s digest of ``token``: one login keeps one name in both places."""
    import hashlib

    return hashlib.sha256(f"token:{token}".encode()).hexdigest()


def ledger_fields(credential: str, bucket: str) -> dict[str, str]:
    """The two fields of a ledger line about its credential, each only in the shape the ledger allows. A call of an
    unknown credential names no login: it may have gone to another host."""
    if credential not in rules.CREDENTIAL_CLASSES or credential == "unknown":
        return {"credential": "unknown"}
    return {"credential": credential, **({"bucket": bucket} if re.fullmatch("[0-9a-f]{16}", bucket) else {})}


def login_tag(env: Mapping[str, str], argv: Sequence[str]) -> str:
    """Which github.com login a call was sent with: the name of that login's quota reading (``reading_digest``), never
    any part of its token. An App's token is new every hour, and so is its name.

    Empty for a call that sends its own ``Authorization`` header, and for one of the gh login whose token nothing in
    this process has read: a ledger field starts no process of its own. Every judged read has read it.
    """
    from gh_quota_seen import reading_digest

    if header_class(argv) is not None:
        return ""
    token = env.get("GH_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip()
    seen = _identity(token) if token else "".join(SEEN_LOGIN)
    return reading_digest(seen, "") if seen else ""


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


def credential_class(real_gh: str, env: Mapping[str, str], argv: Sequence[str] = (), root: Path | None = None) -> str:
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
    return header if header is not None else env_class(real_gh, env, root)


def selector_hosts(argv: Sequence[str]) -> set[str]:
    """The hosts named by a selector of ``gh pr``/``gh issue``/``gh repo``: a URL, or for ``gh repo`` also
    ``HOST/OWNER/REPO``, wherever it sits.

    No flag arity is assumed, so a selector after a boolean flag (``--comments``) or after ``--`` is still read; an
    unknown flag's value that looks like one reads ``unknown``, the safe side. Only a prose flag's value is skipped
    (``_TEXT_FLAGS``: a URL inside a body is not a destination).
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


def _login_state(env: Mapping[str, str], root: Path) -> tuple[Path, str]:
    """Where the class of the gh login of ``env``'s config folder is recorded, and the state of its ``hosts.yml``,
    which every login, logout and account switch rewrites; OSError without that file."""
    import hashlib

    config = env.get("GH_CONFIG_DIR") or os.path.join(
        env.get("XDG_CONFIG_HOME") or os.path.join(env.get("HOME", "/"), ".config"), "gh")
    info = os.stat(os.path.join(config, "hosts.yml"))
    name = hashlib.sha256(os.path.abspath(config).encode()).hexdigest()[:16]
    return root / f"login-{name}.class", f"{info.st_dev}.{info.st_ino}.{info.st_size}.{info.st_mtime_ns}"


def _recorded_class(env: Mapping[str, str], root: Path) -> str:
    """The class recorded for this login under ``LOGIN_CLASS_SECONDS`` ago and since its last change, else ``""``.
    A record that is there and cannot be used is named on stderr, never its content."""
    path = root
    try:
        path, state = _login_state(env, root)
        age = time.time() - path.stat().st_mtime
        recorded, _, found = path.read_text(encoding="ascii").strip().partition(" ")
        if found not in rules.CREDENTIAL_CLASSES:
            raise ValueError("no known class")
    except (FileNotFoundError, NotADirectoryError):
        return ""  # nothing recorded, or no hosts.yml: gh is asked, as before
    except (OSError, ValueError) as exc:
        cause = exc.strerror if isinstance(exc, OSError) else "damaged"
        print(f"hstack/gh: could not read the recorded class of the gh login in {path} ({cause}); asking gh again",
              file=sys.stderr)
        return ""
    return found if recorded == state and 0 <= age < LOGIN_CLASS_SECONDS else ""


def _record_class(env: Mapping[str, str], root: Path, before: tuple[Path, str], found: str) -> None:
    """Record the CLASS a lookup just found, never the token; not when the login changed during the lookup."""
    if _login_state(env, root) != before:
        return
    path, state = before
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}")
    temporary.write_text(f"{state} {found}\n", encoding="ascii")
    os.replace(temporary, path)


def _login_class(real_gh: str, env: Mapping[str, str], root: Path | None) -> str:
    """The class of the gh login: the recorded one, else asked of gh and recorded. The ledger's label is all it is
    used for: what a read is judged and cached under is always the token gh answers (``auth_token``)."""
    try:
        before = _login_state(env, root) if root is not None else None
    except (FileNotFoundError, NotADirectoryError):
        before = None
    except OSError as exc:
        print(f"hstack/gh: could not read the state of the gh login in {exc.filename} ({exc.strerror}); asking gh, "
              "and recording nothing", file=sys.stderr)
        before = None
    if root is not None and before is not None and (known := _recorded_class(env, root)):
        return known
    done = auth_token(real_gh, env, "github.com", timeout=5)
    found = rules.token_class(done.stdout.strip()) if done.returncode == 0 else "unknown"
    if root is not None and before is not None and found != "unknown":
        try:
            _record_class(env, root, before, found)
        except OSError as exc:
            print(f"hstack/gh: could not record the class of the gh login under {root} ({type(exc).__name__}); the "
                  "next call asks gh again", file=sys.stderr)
    if done.returncode or not done.stdout.strip():
        cause = f"exited {done.returncode}" if done.returncode else "returned no credential"
        print(f"hstack/gh: call ledger auth token lookup for github.com {cause}; recording unknown", file=sys.stderr)
    return found


def env_class(real_gh: str, env: Mapping[str, str], root: Path | None = None) -> str:
    """GH_TOKEN, GITHUB_TOKEN, else the gh login, whose class ``credential_identity`` may already have read, or an
    earlier call recorded under ``root``."""
    token = env.get("GH_TOKEN", "").strip() or env.get("GITHUB_TOKEN", "").strip()
    if token or not real_gh or "github.com" in rules.SEEN_CLASSES:
        return rules.token_class(token) if token else rules.SEEN_CLASSES.get("github.com", "unknown")
    try:
        return _login_class(real_gh, env, root)
    except Exception as exc:  # noqa: BLE001 - a ledger field never stands between a call and GitHub
        print(f"hstack/gh: call ledger auth token lookup for github.com failed ({type(exc).__name__}); "
              "recording unknown", file=sys.stderr)
        return "unknown"


def adopt_refused(real_gh: str, env: MutableMapping[str, str], gh_args: Sequence[str], root: Path) -> bool:
    """Whether a read the quota floor refuses now goes out as the host's App, whose token is then in ``env``.

    Only where the host's App file says ``"refused_reads": true``, and only for a read the App may send
    (``gh_app_token.eligible``) that the user's login would send: a call with an ``Authorization`` header of its own
    keeps that one whatever ``GH_TOKEN`` says, and another App's token is no user's. The caller need not be one of the
    App's ``callers``. The floor then judges the read again, on the App's bucket; refused there too, the login is the
    App's, so the answer is False and the read is refused as before. Nothing is printed: the ledger's ``credential``
    field says who sent the call.
    """
    if header_class(gh_args) is not None or credential_class(real_gh, env, gh_args, root) != "user":
        return False
    import gh_app_token as app  # beside this file; the floor calls this only where it loaded

    try:
        config = app.load_config(env)
    except app.AppTokenError:
        return False  # why: the floor offered this read to the App first, and that said the cause on stderr
    return (config is not None and config.refused_reads
            and app.adopt(env, gh_args, root, caller=min(config.callers)) == app.IDENTITY_APP)
