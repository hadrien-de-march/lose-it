#!/usr/bin/env python3
"""Which ``gh`` calls the quota floor judges, and which hosts' buckets they can spend (hstack#3982).

The half of ``gh_quota_floor.py`` that only reads argv and the local git and gh configuration, never the network:
``is_core_read`` says whether a call is a REST read GitHub charges to the core bucket, ``destination_hosts`` which
hosts it can reach; ``refusal`` words a refused read. A separate file, so each stays under the 400-line cap.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path


def credential_identity(real_gh: str, env: Mapping[str, str], host: str = "") -> str:
    """A digest of the credential gh itself selects for ``host``, never the credential (review round 9).

    ``gh auth token`` is asked rather than predicted: it applies gh's own rule (``GH_TOKEN``/``GITHUB_TOKEN`` for
    github.com, ``GH_ENTERPRISE_TOKEN``/``GITHUB_ENTERPRISE_TOKEN`` for a server, else the host's ACTIVE account),
    so two credentials on one host never share a reading. A local read, no request (``auth_token``).
    """
    import hashlib

    from gh_quota_credential import auth_token  # it imports this file

    try:
        done = auth_token(real_gh, env, host, timeout=10)
        token = done.stdout.strip() if done.returncode == 0 else ""
        if not token:
            detail = done.stderr.strip()[:200] if done.returncode else "no credential returned"
            print(f"hstack/gh: quota floor credential lookup for {host or 'the default host'} "
                  f"exited {done.returncode} ({detail}); keying its reading by the gh config dir", file=sys.stderr)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"hstack/gh: quota floor could not ask gh which credential {host or 'the default host'} uses "
              f"({exc}); keying its reading by the gh config dir", file=sys.stderr)
        token = ""
    SEEN_CLASSES[host or "github.com"] = token_class(token)
    source = "token:" + token if token else "none:" + env.get("GH_CONFIG_DIR", "~/.config/gh")
    return hashlib.sha256(source.encode()).hexdigest()


#: A token class by its documented GitHub prefix (hstack#5526); SEEN_CLASSES: what credential_identity already read.
CREDENTIAL_CLASSES = ("user", "app_installation", "unknown")
USER_TOKEN_PREFIXES = ("gho_", "ghp_", "ghu_", "github_pat_")  # ghu_: a GitHub App acting for a user (hstack#5736)
SEEN_CLASSES: dict[str, str] = {}


def token_class(token: str) -> str:
    """``app_installation``, ``user`` or ``unknown``, from the token's documented prefix ONLY; never the token."""
    return "app_installation" if token.startswith("ghs_") else (
        "user" if token.startswith(USER_TOKEN_PREFIXES) else "unknown")


#: The ``gh`` groups whose calls GitHub serves from the REST core bucket, each with its WRITE verbs (and their
#: built-in aliases). Every other verb of these groups is judged as a read: an allowlist of reads missed gh's own
#: ``ls`` aliases (review of #3987), and a verb gh adds later should meet the floor, not slip past it.
REST_WRITE_VERBS = {
    "run": {"cancel", "delete", "rerun"},
    "workflow": {"disable", "enable", "run"},
    "release": {"create", "new", "delete", "delete-asset", "edit", "upload"},
    "cache": {"delete"},
    "variable": {"delete", "remove", "set"},
}
#: ``gh api`` flags that take a value, so the endpoint is the first argument that is neither.
_API_VALUE_FLAGS = {"-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field", "--input",
                    "-q", "--jq", "-t", "--template", "--cache", "--hostname", "-p", "--preview"}
_API_BODY_FLAGS = {"-f", "--raw-field", "-F", "--field", "--input"}
_FREE_ENDPOINTS = ("rate_limit", "/rate_limit", "graphql", "/graphql")
#: The ``gh api`` flags that keep a GET out of the ETag cache, by their long name (``gh_etag_cache.py``).
BYPASS_FLAGS = {"-i": "--include", "-t": "--template", "-p": "--preview", **{flag: flag for flag in (
    "--include", "--template", "--preview", "--paginate", "--slurp", "--silent", "--cache", "--verbose", "--input")}}
#: Why the ETag cache let a call by, the call ledger's ``bypass_cause`` (2026-12-08): fixed words only, so no
#: caller text reaches the ledger. ``header:if-none-match`` is a caller's own conditional request (a 304 it gets is
#: already free); ``field`` a ``-f``/``-F`` the key cannot hold (``@file``, stdin, a ``{repo}`` placeholder).
PORCELAIN_WHY = "never critical merge-path caller-unknown flag option arguments repo terminal".split()
BYPASS_CAUSES = frozenset({
    "not-api", "disabled", "terminal", "method", "endpoint", "endpoint-count", "host", "url", "free-endpoint",
    "header", "header:if-none-match", "jq", "field", "flag-value", "flag:other", "quota-refused",
    *(f"flag:{flag}" for flag in BYPASS_FLAGS.values()), *(f"porcelain:{why}" for why in PORCELAIN_WHY)})
#: Flags that never take a value wherever they sit before the command words.
_BOOL_FLAGS = {"-h", "--help", "--version"}
_HOST_FLAGS = {"-R", "--repo", "--hostname"}  # the flags that name the host a call reaches
#: Commands gh sends to its default host, whatever GH_REPO, ``--repo`` (a search filter) or the git remotes say.
_ACCOUNT_COMMANDS = {("gist",), ("search",), ("ssh-key",), ("gpg-key",), ("org",), ("project",), ("status",),
                     ("repo", "list"), ("repo", "ls")}
# Value arity is command-specific: -i is boolean for api, but takes a value for run watch;
# -w is a workflow value for run list, but boolean for run/workflow/release view.
_VALUE_FLAGS = {  # by group, then by verb; a group's prose options may hold text that looks like a host flag
    ("issue",): "-b --body -F --body-file --title",
    ("pr",): "-b --body -F --body-file --title --subject",
    ("release",): "-F --notes-file -n --notes --title",
    **{(group, verb): "-c --comment" for group in ("issue", "pr") for verb in ("close", "reopen")},
    ("run", "list"): "-b --branch -c --commit --created -e --event -L --limit -s --status -u --user -w --workflow",
    ("run", "view"): "-a --attempt -j --job",
    ("run", "watch"): "-i --interval",
    ("run", "download"): "-D --dir -n --name -p --pattern",
    ("workflow", "list"): "-L --limit",
    ("workflow", "view"): "-r --ref",
    ("release", "list"): "-L --limit -O --order",
    ("release", "download"): "-A --archive -D --dir -O --output -p --pattern",
    ("cache", "list"): "-k --key -L --limit -O --order -r --ref -S --sort",
    ("variable", "list"): "-e --env -o --org",
    ("variable", "get"): "-e --env -o --org",
}


def _split_flag(arg: str, value_flags: set[str] = _API_VALUE_FLAGS) -> tuple[str, str | None]:
    """Find a value option after short booleans, using this command's option arity."""
    if arg.startswith("--"):
        flag, sep, inline = arg.partition("=")
        return flag, (inline if sep else None)
    if arg.startswith("-"):
        for index, short in enumerate(arg[1:], start=1):
            flag, rest = "-" + short, arg[index + 1:]
            if flag in value_flags:
                # The first value option consumes the remaining cluster, or the next argv word.
                return flag, (rest[1:] if rest.startswith("=") else rest) if rest else None
            if rest.startswith("="):
                break  # explicit boolean value (-i=false) is not a cluster of more flags
    return arg, None


def _note(message: str) -> None:
    print(f"hstack/gh: quota floor: {message}", file=sys.stderr)


def _api_parts(args: Sequence[str]) -> tuple[str, str, bool]:
    """``gh api ARGS`` -> (method as given, endpoint, whether a body flag is present)."""
    method, endpoint, body, index = "", "", False, 0
    while index < len(args):
        arg = args[index]
        flag, inline = _split_flag(arg)
        if flag in _API_VALUE_FLAGS:
            value = inline if inline is not None else (args[index + 1] if index + 1 < len(args) else "")
            index += 1 if inline is not None else 2
            method = value.upper() if flag in ("-X", "--method") else method
            body = body or flag in _API_BODY_FLAGS
            continue
        if not arg.startswith("-") and not endpoint:
            endpoint = arg
        index += 1
    return method, endpoint, body


def _free_endpoint(endpoint: str) -> bool:
    """graphql and rate_limit, as a path or as an absolute URL (``https://HOST/api/v3/rate_limit`` on a server)."""
    path = endpoint.split("?")[0]
    if "://" in path:
        path = "/" + path.partition("://")[2].partition("/")[2]
        for prefix in ("/api/v3/", "/api/"):
            path = "/" + path[len(prefix):] if path.startswith(prefix) else path
    return path in _FREE_ENDPOINTS


def _api_is_core_read(args: Sequence[str]) -> bool:
    """``gh api ARGS``: a REST GET (the default without a body) to anything but graphql or rate_limit."""
    method, endpoint, body = _api_parts(args)
    if not endpoint or _free_endpoint(endpoint):
        return False
    return (method or ("POST" if body else "GET")) in ("GET", "HEAD")


def _command_words(argv: Sequence[str]) -> list[tuple[int, str]]:
    """The positional words (with their index), every flag skipped the way cobra's command lookup skips it.

    A flag spelled without ``=`` takes the next argument as its value unless it is a known boolean, as cobra reads
    a flag it does not know at that level: ``gh --repo o/r run list`` and ``gh run -R o/r list`` are both ``run list``
    (review of #3987).
    """
    words: list[tuple[int, str]] = []
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg.startswith("-") and len(arg) > 1:
            attached = "=" in arg or (not arg.startswith("--") and len(arg) > 2)
            index += 1 if attached or arg in _BOOL_FLAGS else 2
            continue
        words.append((index, arg))
        index += 1
    return words


def is_core_read(argv: Sequence[str]) -> bool:
    """Whether this ``gh`` invocation is a read GitHub charges to the REST core bucket."""
    words = _command_words(argv)
    if not words:
        return False
    group_index, group = words[0]
    if group == "api":
        return _api_is_core_read([*argv[:group_index], *argv[group_index + 1:]])
    writes = REST_WRITE_VERBS.get(group)
    return writes is not None and len(words) > 1 and words[1][1] not in writes


def one_request(argv: Sequence[str]) -> bool:
    """Whether the call sends one request: ``gh api`` without ``--paginate`` (a gh command may send several)."""
    return argv[:1] == ["api"] and not any(arg.startswith("--paginate") for arg in argv)


def call_shape(argv: Sequence[str]) -> dict[str, str]:
    """What the call ledger may record about a call (hstack#4183): an ALLOWLIST, never a flag value or a free word.

    ``command`` is the gh group and verb (``run list``; ``api`` alone), and for ``gh api`` the ``method`` (``-X``,
    else GET, POST with a body) and the ``endpoint`` positional, read with ``_API_VALUE_FLAGS`` (every value-taking
    flag of ``gh api``). Every other argv word (a header, a field, a body, a title, a run id) is left out by
    construction. No ``-R`` repo: this file knows only some flags' arity, so ``--repo=x`` could be a body (#4186).
    """
    words = _command_words(argv)
    names = [word for _, word in words]
    shape = {"command": " ".join(names[:1] if names[:1] == ["api"] else names[:2]), "method": "", "endpoint": ""}
    if names[:1] == ["api"]:
        group_index = words[0][0]
        method, endpoint, body = _api_parts([*argv[:group_index], *argv[group_index + 1:]])
        shape["method"] = method or ("POST" if body else "GET")
        shape["endpoint"] = endpoint
    return shape


def _host_value_flags(argv: Sequence[str]) -> set[str]:
    """Value-taking options of this command, including values that themselves look like flags."""
    words = [word for _, word in _command_words(argv)]
    if words and words[0] == "api":
        return _API_VALUE_FLAGS | _HOST_FLAGS
    if len(words) > 1 and words[1] == "ls":
        words[1] = "list"
    specific = f"{_VALUE_FLAGS.get(tuple(words[:1]), '')} {_VALUE_FLAGS.get(tuple(words[:2]), '')}"
    return _HOST_FLAGS | set(specific.split()) | {"-q", "--jq", "--json", "-t", "--template"}


def _host_flags(argv: Sequence[str]) -> tuple[str, str]:
    """The last ``--hostname`` and the last ``-R/--repo`` value: pflag keeps the LAST of a repeated flag (round 5)."""
    hostname = repo = ""
    value_flags = _host_value_flags(argv)
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        flag, inline = _split_flag(arg, value_flags)
        value = inline if inline is not None else (argv[index + 1] if index + 1 < len(argv) else "")
        if flag == "--hostname" and value:
            hostname = value
        elif flag in ("-R", "--repo") and value:
            repo = value
        index += 2 if flag in value_flags and inline is None else 1
    return hostname, repo


def _normal_host(host: str) -> str:
    """gh's host normalisation: lower case, ``*.github.com`` is github.com, ``*.T.ghe.com`` is ``T.ghe.com``."""
    host = host.lower()
    if host.endswith(".github.com"):
        return "github.com"
    if host.endswith(".ghe.com"):
        return host[: -len(".ghe.com")].rsplit(".", 1)[-1] + ".ghe.com"
    return host


def _url_host(url: str) -> tuple[str, bool]:
    """A git URL's host as gh parses it (scp-like ``user@host:path`` too), and whether it is an ssh URL."""
    scheme, sep, rest = url.partition("://")
    if not sep:
        if ":" not in url or "\\" in url:
            return "", False
        scheme, rest = "ssh", url.replace(":", "/", 1)
    return rest.split("/", 1)[0].rpartition("@")[2].split(":")[0].lower(), "ssh" in scheme


def _repo_host(value: str) -> str:
    """The host a ``-R``/``GH_REPO`` value names: ``HOST/OWNER/REPO`` or a URL; ``OWNER/REPO`` names none (``""``)."""
    if "://" in value or value.startswith("git@"):
        return _normal_host(_url_host(value)[0])
    parts = value.split("/")
    return _normal_host(parts[0]) if len(parts) == 3 else ""


def _ssh_hostname(alias: str, env: Mapping[str, str]) -> str:
    """What the ssh config maps ``alias`` to (``ssh -G``, as gh translates ssh remotes); the alias if unreadable."""
    try:
        done = subprocess.run(["ssh", "-G", alias], capture_output=True, text=True, timeout=5, env=dict(env),
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _note(f"`ssh -G {alias}` failed ({exc}); judging the remote host {alias!r} as written")
        return alias
    names = [line[len("hostname "):].strip() for line in done.stdout.splitlines() if line.startswith("hostname ")]
    if done.returncode != 0 or not names or not names[0]:
        _note(f"`ssh -G {alias}` exited {done.returncode} without a hostname ({done.stderr.strip()[:200]}); "
              f"judging the remote host {alias!r} as written")
        return alias
    return names[0]


def _remote_hosts(env: Mapping[str, str], cwd: str | None) -> list[str]:
    """The hosts of the working directory's git remotes (``git remote -v``, so after ``insteadOf``)."""
    where = cwd or os.getcwd()
    try:
        done = subprocess.run(["git", "remote", "-v"], capture_output=True, text=True, timeout=10, env=dict(env),
                              cwd=cwd, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        _note(f"could not read the git remotes of {where} ({exc}); judging only the default host")
        return []
    if done.returncode != 0:
        # Outside a checkout gh resolves no repository either, so no host is lost; anything else is said.
        if "not a git repository" not in done.stderr:
            _note(f"`git remote -v` in {where} exited {done.returncode} ({done.stderr.strip()[:200]}); "
                  "judging only the default host")
        return []
    hosts: list[str] = []
    for url in dict.fromkeys(line.split()[1] for line in done.stdout.splitlines() if len(line.split()) > 1):
        host, ssh = _url_host(url)
        if host:
            hosts.append(_normal_host(_ssh_hostname(host, env) if ssh else host))
    return hosts


def _logged_in_hosts(env: Mapping[str, str]) -> set[str] | None:
    """The hosts gh holds a login for, the top-level keys of its ``hosts.yml`` (no value is read); None if unread."""
    config = env.get("GH_CONFIG_DIR") or str(
        Path(env.get("XDG_CONFIG_HOME") or Path(env.get("HOME", "/")) / ".config") / "gh")
    try:
        lines = (Path(config) / "hosts.yml").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None  # a token-only setup has no hosts.yml; None judges every remote host, the safe superset
    except (OSError, UnicodeDecodeError) as exc:  # a damaged file is named, never echoed (#5791 review)
        _note(f"could not read {config}/hosts.yml ({exc}); judging every remote host, logged in or not")
        return None
    return {_normal_host(line.rstrip()[:-1].strip("'\"")) for line in lines
            if line[:1] not in ("", " ", "\t", "#", "-") and line.rstrip().endswith(":")}


def _default_hosts(env: Mapping[str, str], logged_in: set[str] | None) -> list[str]:
    """gh's default host: ``GH_HOST``, else github.com (``""``), or the sole logged-in host when that is another."""
    if env.get("GH_HOST", "").strip():
        return [env.get("GH_HOST", "").strip()]
    sole = sorted(logged_in or ())
    return ["", sole[0]] if len(sole) == 1 and sole[0] != "github.com" else [""]


def _api_url_host(argv: Sequence[str], group_index: int) -> str:
    """The host of an absolute ``gh api`` endpoint URL (``api.github.com`` is github.com); ``""`` for a path."""
    endpoint = _api_parts([*argv[:group_index], *argv[group_index + 1:]])[1]
    return _normal_host(_url_host(endpoint)[0]) if "://" in endpoint else ""


def destination_hosts(argv: Sequence[str], env: Mapping[str, str], cwd: str | None = None) -> list[str]:
    """Every host this call can reach, each judged against its own bucket (review of #3987, rounds 3, 5 and 7).

    ``gh api`` reaches an absolute endpoint URL's own host, whatever ``--hostname`` says, because gh requests the URL
    as written and authenticates for its host (round 8); else ``--hostname``, else gh's default host (``""``:
    github.com). A repository command reaches the host of ``-R/--repo`` or ``GH_REPO`` (``HOST/OWNER/REPO`` or a URL),
    else of the git remote gh picks. That pick is not predicted: every logged-in remote host is judged with the default
    ones, a superset. git is asked only while a remote can add one: never when github.com is the one login and default.
    """
    hostname, repo = _host_flags(argv)
    words = _command_words(argv)
    if words and words[0][1] == "api" and _api_url_host(argv, words[0][0]):
        return [_api_url_host(argv, words[0][0])]
    if hostname:
        return [hostname]
    logged_in = _logged_in_hosts(env)
    defaults = _default_hosts(env, logged_in)
    if not words or words[0][1] == "api" or _ACCOUNT_COMMANDS & {(words[0][1],), tuple(w for _, w in words[:2])}:
        return defaults  # no repository picks the host: for gh api GH_REPO only fills {owner}/{repo}
    repo = repo or env.get("GH_REPO", "").strip()
    if repo:
        return [_repo_host(repo)] if _repo_host(repo) else defaults
    reachable = None if logged_in is None else logged_in | {"github.com", defaults[0].lower()}
    alias = {defaults[0].lower() or "github.com": defaults[0]}
    hosts = list(defaults)
    from gh_quota_credential import once  # it imports this file

    unsure = reachable is None or any(alias.get(host, host) not in hosts for host in reachable if host)
    for host in once(("remote-hosts", cwd or os.getcwd()), lambda: _remote_hosts(env, cwd)) if unsure else ():
        if (reachable is None or host in reachable) and alias.get(host, host) not in hosts:
            hosts.append(alias.get(host, host))
    return hosts


def refusal(klass: str, floor: int, data: Mapping[str, float], now: float, *, mid_run: bool = False,
            host: str = "") -> str:
    """The loud, actionable message a refused or stopped read prints. A balance above the ``floor`` is refused only
    when every answer was out of date on arrival (``SharedReading``): that one need not wait for the reset."""
    reset, above = int(data["reset"]), data["remaining"] > floor
    stamp = time.strftime("%H:%M:%S %Z", time.localtime(reset))
    what = ("this command was stopped mid-run (its earlier requests were already sent)" if mid_run
            else "this read was refused before it was sent")
    return (f"hstack/gh: QUOTA FLOOR - {int(data['remaining'])} of {int(data['limit'])} REST calls left on "
            f"{host or 'the default host'}, {'too near' if above else 'under'} "
            f"the '{klass}' floor of {floor}; {what}, to keep the reserve for merges and CI scalers "
            f"(hstack#3982). The bucket resets at {stamp} (in {max(0, reset - int(now))} s). "
            f"Retry {'in a minute' if above else 'after the reset'}; "
            "set HSTACK_GH_CLASS=critical only for a merge-gate, CI-capacity or "
            "PRODUCTION DEPLOY call (deploy preflight, a production roll or rollback).")
