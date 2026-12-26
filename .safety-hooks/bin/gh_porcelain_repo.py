#!/usr/bin/env python3
"""Which repository a gh call reaches, and which calls write, for gh_porcelain_cache.py (the 400-line cap).

A porcelain answer is keyed by the repository gh resolves the call to (``resolved_repo``: ``-R``, else ``GH_REPO``,
else the checkout's only remote; with several remotes gh may pick by its own ``gh-resolved`` setting, so nothing is
told). Every call the wrapper meters that may change a repository (``is_write``: any verb outside ``READ_VERBS``, a
non-GET ``gh api`` call, a GraphQL document holding more than queries and fragments, or one this cannot read) drops
the cached answers of each repository it targets (``write_targets``), or of every repository when that cannot be told.
A drop is a marker file whose mtime is the write's time; gh_porcelain_cache.py serves and stores no answer from a call
that started before it plus ``WRITE_GRACE_SECONDS``. Nothing is marked until the store exists, so with the cache never
used a write costs one ``stat``.

A drop also names the families it voids (``write_kind``): only a write that may start, stop or change a workflow run
(a push or a merge, a rerun or a cancel, a dispatch, a pull request opened) or one this cannot classify voids
``gh run`` answers; the writes known to move no run (``NOT_RUN_WRITES``, a repository REST path outside ``_RUN_REST``,
a GraphQL mutation outside ``RUN_MUTATIONS``) void every other family. A ``git push`` is judged by
gh_porcelain_push.py.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from gh_etag_store import CacheEvents, failure_cause
from gh_quota_argv import _command_words, _host_flags, _normal_host, _ssh_hostname, _url_host, call_shape

Command = tuple[str, str]
Repo = tuple[str, str]
#: Commands that never change a repository; any other verb is a write, an unknown one included.
READ_VERBS = frozenset("view list ls status checks diff watch download checkout clone get check verify".split())
READ_GROUPS = frozenset("search auth browse status completion config help alias version".split())
_FIELD_FLAGS = ("-f", "-F", "--raw-field", "--field")
WRITE_GRACE_SECONDS = 30.0
ROOT_NAME = "porcelain-cache"  # gh_etag_cache.py, gh.j2 and git.j2 name this folder too
ALL_MARKER = "all.dropped"  # gh.j2 and git.j2 touch it
EVERY_KIND, NOT_RUN = "", "other"  # what a drop voids: every family, or every family but gh run's
NOT_RUN_WRITES = {
    "pr": frozenset("comment edit review close lock unlock".split()),
    "issue": frozenset("create comment edit close reopen delete transfer pin unpin lock unlock".split()),
    "label": frozenset("create edit delete clone".split()),
}
#: The paths under ``repos/O/R/`` whose writes may move a run: refs, contents, merges, branches and a release's tag
#: are pushes; ``pulls`` and ``pulls/N`` open or reopen; any Actions or check write.
_RUN_REST = re.compile(r"(?:actions|check-runs|check-suites|dispatches|merges|merge-upstream|git/refs|contents|releases"
                       r"|branches)(?:/.*)?|pulls(?:/[0-9]+(?:/(?:merge|update-branch))?)?")
RUN_MUTATIONS = frozenset(
    "mergePullRequest enqueuePullRequest dequeuePullRequest enablePullRequestAutoMerge createPullRequest"
    " reopenPullRequest markPullRequestReadyForReview updatePullRequestBranch revertPullRequest mergeBranch"
    " createCommitOnBranch createRef updateRef updateRefs deleteRef rerequestCheckSuite approveDeployments"
    " rejectDeployments".split())
MAX_QUERY_BYTES = 1 << 20
#: One GraphQL token: blanks, commas or a comment (ignored), a block or plain string, a name, a number, a punctuator.
_TOKEN = re.compile(r'[ \t\r\n,\ufeff]+|#[^\r\n]*|"""(?:\\"""|[^"]|"(?!""))*"""|"(?:\\.|[^"\\\r\n])*"'
                    r"|[_A-Za-z][_0-9A-Za-z]*|-?[0-9][0-9.eE+-]*|\.\.\.|[!$&():=@\[\]{}|]")
_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_CLOSING = {"}": "{", ")": "(", "]": "["}
READ_DEFINITIONS = frozenset({"query", "fragment", "{"})
#: The two spellings gh fills from the resolved repository; any other placeholder use leaves the target untold.
_PLACEHOLDER_PAIRS = (["{owner}", "{repo}"], [":owner", ":repo"])
_REPO_PATH = re.compile(r"/?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")


def split_flag(arg: str, values: Mapping[str, str]) -> tuple[str, str | None]:
    if arg.startswith("--"):
        name, sep, value = arg.partition("=")
        return name, value if sep else None
    if len(arg) > 2 and arg[:2] in values:
        return arg[:2], arg[2:].removeprefix("=")
    return arg, None


def command(argv: Sequence[str]) -> Command:
    """The gh group and verb, read the way gh's command lookup reads them."""
    words = [word for _, word in _command_words(argv)]
    return (words[0] if words else "", words[1] if len(words) > 1 else "")


def _pair(host: str, path: str) -> Repo | None:
    match = _REPO_PATH.fullmatch(path)
    return (host.lower(), f"{match[1]}/{match[2]}".lower()) if host and match else None


def _remote(url: str, env: Mapping[str, str]) -> Repo | None:
    host, ssh = _url_host(url)
    if not host:
        return None
    path = url.partition("://")[2].partition("/")[2] if "://" in url else url.partition(":")[2]
    path = "/".join(path.strip("/").split("/")[:2])  # a pull request or run URL names its repository first
    return _pair(_normal_host(_ssh_hostname(host, env) if ssh else host), path)


def repo_of(value: str, env: Mapping[str, str]) -> Repo | None:
    """``(host, owner/repo)`` a ``-R``/``GH_REPO`` value or a git URL names, lower-cased, else ``None``."""
    if "://" in value or value.startswith("git@"):
        return _remote(value, env)
    parts = value.split("/")
    if len(parts) == 3:
        return _pair(_normal_host(parts[0]), "/".join(parts[1:]))
    if len(parts) == 2:
        return _pair(_normal_host(env.get("GH_HOST", "").strip() or "github.com"), value)
    return None


def _remote_urls(env: Mapping[str, str]) -> list[str]:
    try:
        done = subprocess.run(["git", "remote", "-v"], capture_output=True, text=True, timeout=10, env=dict(env),
                              check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"hstack/gh-cache: `git remote -v` failed ({type(exc).__name__}: {exc}); no repository is told, so a "
              "read is not cached and a write voids every repository", file=sys.stderr)
        return []
    if done.returncode != 0:
        if "not a git repository" not in done.stderr:  # outside a checkout gh resolves no repository either
            print(f"hstack/gh-cache: `git remote -v` exited {done.returncode} ({done.stderr.strip()[:200]}); no "
                  "repository is told, so a read is not cached and a write voids every repository", file=sys.stderr)
        return []
    return list(dict.fromkeys(line.split()[1] for line in done.stdout.splitlines() if len(line.split()) > 1))


def resolved_repo(argv: Sequence[str], env: Mapping[str, str]) -> Repo | None:
    """The repository gh resolves the call to: ``-R``, else ``GH_REPO``, else the checkout's only remote."""
    value = _host_flags(argv)[1] or env.get("GH_REPO", "").strip()
    if value:
        return repo_of(value, env)
    urls = _remote_urls(env)
    return _remote(urls[0], env) if len(urls) == 1 else None


def _query_file(path: str) -> str | None:
    """A ``-F query=@path`` file's text; ``None``, said, for stdin, a pipe, an oversized or unreadable file, which
    gh may read but this must not (reading a pipe would take the query from gh)."""
    try:
        if path == "-" or not stat.S_ISREG(os.stat(path).st_mode):
            raise OSError("not a regular file")
        with open(path, "rb") as handle:
            data = handle.read(MAX_QUERY_BYTES + 1)
        if len(data) > MAX_QUERY_BYTES:
            raise OSError(f"over {MAX_QUERY_BYTES} bytes")
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"hstack/gh-cache: GraphQL query file {path!r} not read ({exc}); the call counts as a write",
              file=sys.stderr)
        return None


def graphql_document(argv: Sequence[str]) -> str | None:
    """The one ``query`` field of a ``gh api graphql`` call, inline or from ``-F query=@path``; ``None`` when it is
    missing, given twice, read from a file that cannot be read, or the body comes from ``--input``."""
    queries: list[tuple[str, str]] = []
    for index, arg in enumerate(argv):
        flag, value = split_flag(arg, {"-f": "", "-F": ""})
        if flag == "--input":
            return None
        if flag in _FIELD_FLAGS and value is None and index + 1 < len(argv):
            value = argv[index + 1]
        if flag in _FIELD_FLAGS and value and value.startswith("query="):
            queries.append((flag, value[len("query="):]))
    if len(queries) != 1:
        return None
    flag, text = queries[0]
    return _query_file(text[1:]) if flag in ("-F", "--field") and text.startswith("@") else text


def _tokens(document: str) -> list[str] | None:
    """The significant tokens of a GraphQL document, each string as ``"``; ``None`` when a character fits no token."""
    tokens: list[str] = []
    index = 0
    while index < len(document):
        match = _TOKEN.match(document, index)
        if match is None:
            return None
        index = match.end()
        if match[0][0] not in " \t\r\n,\ufeff#":
            tokens.append('"' if match[0][0] == '"' else match[0])
    return tokens


def graphql_definitions(document: str) -> list[str] | None:
    """The word opening each top-level definition (``{`` for an anonymous query), plus any top-level ``mutation`` or
    ``subscription`` word; ``None`` when the document does not parse as definitions. GraphQL knows no empty ``()``, and
    an empty ``{}`` only as a value, which stands inside parentheses."""
    tokens = _tokens(document)
    if tokens is None:
        return None
    found: list[str] = []
    stack: list[str] = []
    expect = True
    for before, token in zip(["", *tokens], tokens, strict=False):
        if before + token == "()" or (before + token == "{}" and "(" not in stack):
            return None
        if not stack and expect and not _NAME.fullmatch(token):
            if token != "{":
                return None
            found.append(token)
            expect = False
        if token in _CLOSING.values():
            stack.append(token)
        elif token in _CLOSING:
            if not stack or stack.pop() != _CLOSING[token]:
                return None
            expect = not stack and token == "}"
        elif not stack and _NAME.fullmatch(token):
            if expect or token in ("mutation", "subscription"):
                found.append(token)
            expect = False
        elif not stack and token != "@":
            return None
    return found if found and expect and not stack else None


def _graphql_read(argv: Sequence[str]) -> bool:
    """Whether a ``gh api graphql`` call's document holds only queries and fragments."""
    document = graphql_document(argv)
    definitions = None if document is None else graphql_definitions(document)
    return definitions is not None and set(definitions) <= READ_DEFINITIONS


def _is_graphql(endpoint: str) -> bool:
    return endpoint.split("?")[0].rstrip("/").endswith("graphql")


def _rest_parts(endpoint: str) -> list[str]:
    """A REST endpoint's path segments, host and ``api/v3`` prefix left out."""
    path = endpoint.partition("://")[2].partition("/")[2] if "://" in endpoint else endpoint
    return path.removeprefix("api/v3/").lstrip("/").split("?")[0].split("/")


def is_write(argv: Sequence[str]) -> bool:
    """Whether the call may change a repository: any verb outside ``READ_VERBS``, a non-GET ``gh api`` call, a
    GraphQL document that is not only queries and fragments."""
    group, verb = command(argv)
    if group == "api":
        shape = call_shape(argv)
        if shape["method"].upper() in ("GET", "HEAD"):
            return False
        return not (_is_graphql(shape["endpoint"]) and _graphql_read(argv))
    return bool(group) and group not in READ_GROUPS and verb not in READ_VERBS


def write_kind(argv: Sequence[str]) -> str:
    """``NOT_RUN`` for a write known to move no workflow run, else ``EVERY_KIND``."""
    group, verb = command(argv)
    if group != "api":
        return NOT_RUN if verb in NOT_RUN_WRITES.get(group, frozenset()) else EVERY_KIND
    endpoint = call_shape(argv)["endpoint"]
    if _is_graphql(endpoint):
        document = graphql_document(argv)
        if document is None or graphql_definitions(document) is None:
            return EVERY_KIND
        return NOT_RUN if RUN_MUTATIONS.isdisjoint(_tokens(document) or ()) else EVERY_KIND
    parts = _rest_parts(endpoint)
    rest = "/".join(parts[3:]).rstrip("/")
    return NOT_RUN if parts[0] == "repos" and rest and not _RUN_REST.fullmatch(rest) else EVERY_KIND


def write_targets(argv: Sequence[str], env: Mapping[str, str]) -> list[Repo | None]:
    """The repositories a write reaches (``None``: every repository, when none can be told)."""
    if command(argv)[0] == "api":
        parts = _rest_parts(call_shape(argv)["endpoint"])
        if len(parts) < 3 or parts[0] != "repos":
            return [None]
        if parts[1:3] in _PLACEHOLDER_PAIRS:  # gh fills both from the repository it resolves
            return [resolved_repo(argv, env)]
        if any(sign in part for part in parts[1:3] for sign in "{}:"):
            return [None]  # one placeholder beside a literal (repos/{owner}/other) names a repository not told here
        host = _host_flags(argv)[0] or env.get("GH_HOST", "").strip() or "github.com"
        return [_pair(_normal_host(host), "/".join(parts[1:3]))]
    targets = [repo_of(arg, env) for arg in argv if arg.startswith(("https://", "http://"))]
    return [*targets, resolved_repo(argv, env)] if all(targets) else [None]


def repo_digest(repo: Repo) -> str:
    return hashlib.sha256(f"{repo[0]}/{repo[1]}".encode()).hexdigest()[:32]


def marker(base: Path, target: Repo | None, kind: str) -> Path:
    """The marker of a ``kind`` drop for ``target``: ``all.dropped``, ``<digest>.dropped``, ``all.other.dropped``..."""
    scope = "all" if target is None else repo_digest(target)
    return base / (f"{scope}.{kind}.dropped" if kind else f"{scope}.dropped")


def markers(base: Path, repo: Repo, cmd: Command) -> tuple[Path, ...]:
    """Every marker that voids an answer of ``cmd`` for ``repo``: a ``gh run`` answer only by an every-family drop."""
    kinds = (EVERY_KIND,) if cmd[0] == "run" else (EVERY_KIND, NOT_RUN)
    return tuple(marker(base, target, kind) for kind in kinds for target in (None, repo))


def drop(base: Path, target: Repo | None, kind: str = EVERY_KIND) -> None:
    """Mark a ``kind`` write to ``target`` (every repository when ``None``); an every-family one also removes the
    entries it makes stale, while a narrower one leaves them to its marker, since an entry's file names no family."""
    marker(base, target, kind).touch(mode=0o600)  # an existing marker takes the time of this write
    if kind != EVERY_KIND:
        return
    for path in base.glob("*/*.json" if target is None else f"{repo_digest(target)}/*.json"):
        path.unlink(missing_ok=True)


def note_write(argv: Sequence[str], env: Mapping[str, str], root: Path, events: CacheEvents) -> None:
    """Drop what a write makes stale, once the store exists; a failed drop is said like any cache failure."""
    base = root / ROOT_NAME
    if not base.is_dir() or not is_write(argv):
        return
    try:
        kind = write_kind(argv)
        for target in dict.fromkeys(write_targets(argv, env)):
            drop(base, target, kind)
    except OSError as exc:
        events.fail("store-error", "evict", "", failure_cause(exc), exc)
