#!/usr/bin/env python3
"""What a push ACTUALLY did — MEASURED, never inferred from its arguments.

The attribution record (``pr_push_record.py``) may only contain refs THIS
session really moved, at the object it really sent, in the repository git
really pushed to. Three agent-review rounds on #8768 each found another way
that INFERRING any of those from the command line is wrong:

* the destination was resolved by asking ``git remote get-url`` about the first
  non-option argument — blind to an explicit URL, to an option operand before
  the repository, and to a per-remote pushurl;
* the dry-run test matched ``--dry-run`` and a lone ``-n``, then (after a fix)
  short-option clusters, and still missed git's accepted ``--dry``
  abbreviation and ``--push-option -- -n``;
* the SHA was read from the source ref AFTER the push, so a source that the
  same push had just moved (``refs/remotes/origin/main`` beside ``main:main``)
  recorded the wrong object.

Patching each spelling could not converge, because all three are the same
mistake: reconstructing what git did from what it was ASKED to do. This module
therefore measures instead, on three independent readings, and records a ref
only when all three agree:

1. **What git says it did** — ``git push --porcelain`` names the destination
   (``To <url>``, one block per push URL) and flags which refs it MOVED.
2. **What the source pointed at BEFORE the push** — a ref snapshot taken by
   ``scripts/pr-push.sh`` at the pre-push boundary, so a source ref the push
   itself moved cannot be misread afterwards.
3. **What the destination HOLDS afterwards** — ``git ls-remote`` against the
   URL git named. This is what retires dry-run detection entirely: a dry run
   leaves the remote where it was, so its SHA cannot match the snapshot and
   nothing is recorded. No argument spelling can change what the remote holds.

Every disagreement records NOTHING, which is the safe direction: an unrecorded
push reads as UNKNOWN (treated as FOREIGN), while a wrongly recorded one hands
this session a false OWN over somebody else's branch.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_BRANCH_REF_PREFIX: Final = "refs/heads/"

#: ``git push --porcelain`` flags meaning "this push MOVED the destination ref
#: to what the source names": space = fast-forward, ``+`` = forced update,
#: ``*`` = new ref. ``=`` (up to date), ``-`` (deleted) and ``!`` (rejected)
#: are exactly the shapes that leave the command green while this session moved
#: nothing.
_UPDATED_FLAGS: Final = frozenset({" ", "+", "*"})

#: Said in exactly one place: the missing-destination refusal is reached both
#: when a ref line precedes every ``To`` line and when there is none at all.
_NO_TO_LINE: Final = (
    "git's push output carries no `To <url>` line, so the destination "
    "repository is UNKNOWN. Refusing to guess one from the remote "
    "configuration: a record keyed on the wrong repository can flip "
    "somebody else's branch to OWN."
)

#: Ports that carry no identity: the default for the scheme that names them.
_DEFAULT_PORTS: Final = frozenset({"22", "443", "80", "9418"})

#: Namespaces git itself searches for a short source name, in git's order.
_REF_NAMESPACES: Final = (
    "refs/{name}",
    "refs/heads/{name}",
    "refs/tags/{name}",
    "refs/remotes/{name}",
    "refs/remotes/{name}/HEAD",
)


class PushEvidenceError(RuntimeError):
    """Raised when git's report cannot be read. Never guessed around."""


@dataclass(frozen=True)
class PushedRef:
    """One destination BRANCH this push actually moved, where, and to what.

    The repository travels WITH the ref rather than beside the list: a remote
    configured with several ``pushurl`` entries makes git push to each in turn
    and print a separate ``To <url>`` block per destination, so a single
    repository key applied to every ref would record a fork's branch against
    the base repo — the false-OWN direction.
    """

    repo: str
    branch: str
    sha: str


def parse_porcelain(text: str) -> list[tuple[str, str, str]]:
    """``(destination URL, source ref, destination BRANCH)`` per UPDATED ref.

    The URL comes from the ``To <url>`` line each ref line sits UNDER — read,
    never re-derived: git has already applied every alias, ``insteadOf`` rule,
    per-remote pushurl and explicit-URL operand by the time it prints it. A
    push to a multi-``pushurl`` remote prints ONE BLOCK PER DESTINATION, so
    each ref is bound to the block it belongs to.

    Anything the push did not move — an up-to-date ref (``=``), a deletion
    (``-``), a rejection (``!``) — is left out, and so is every non-branch
    destination.
    """
    updated: list[tuple[str, str, str]] = []
    destination: str | None = None
    seen_destination = False
    for line in text.splitlines():
        if line.startswith("To "):
            destination = _destination_of(line)
            seen_destination = True
            continue
        if not line or line.startswith(("Done", "Everything up-to-date")):
            continue
        if line[0] not in _UPDATED_FLAGS:
            continue
        parsed = _ref_pair(line)
        if parsed is None:
            continue
        if destination is None:
            raise PushEvidenceError(_NO_TO_LINE)
        updated.append((destination, *parsed))
    if not seen_destination:
        raise PushEvidenceError(_NO_TO_LINE)
    return updated


def _destination_of(line: str) -> str:
    url = line[len("To ") :].strip()
    if not url:
        raise PushEvidenceError(
            "git's push output has an EMPTY `To` line, so the destination "
            "repository is UNKNOWN. Refusing to guess one."
        )
    return url


def _ref_pair(line: str) -> tuple[str, str] | None:
    """``(source ref, destination branch)`` from one porcelain status line."""
    fields = line[1:].split("\t")
    if len(fields) < 2:
        return None
    refs = fields[0].strip() or fields[1].strip()
    if ":" not in refs:
        return None
    source, destination = refs.split(":", 1)
    if not source or not destination.startswith(_BRANCH_REF_PREFIX):
        return None
    return source, destination[len(_BRANCH_REF_PREFIX) :]


def _host_and_path(url: str) -> tuple[str, str]:
    """``(host, path)`` for a remote URL, host empty for a local filesystem."""
    if "://" in url:
        after_scheme = url.split("://", 1)[1]
        netloc, _, path = after_scheme.partition("/")
        return _canonical_host(netloc), path
    if url.startswith(("/", ".", "~")):
        return "", url
    # scp-like `git@host:owner/name.git`: the FIRST colon ends the host.
    host, separator, path = url.partition(":")
    if not separator:
        return "", url
    return _canonical_host(host), path


def _canonical_host(netloc: str) -> str:
    """``host[:port]`` — userinfo dropped, case folded, default port dropped."""
    host = netloc.rsplit("@", 1)[-1].strip().lower()
    name, separator, port = host.rpartition(":")
    if separator and port.isdigit() and port in _DEFAULT_PORTS:
        return name
    return host


def repo_identity(url: str) -> str:
    """The destination's IDENTITY: ``host/full/path``, or ``file/<abs path>``.

    NOT ``owner/name``. A destination with no host is a FILESYSTEM path, kept
    whole and prefixed ``file:`` — and its ``.git`` suffix is NOT stripped
    there, because ``/tmp/x.git`` and ``/tmp/x`` are two different directories.
    Dropping the host and every path component but the last
    two made two DIFFERENT repositories share one attribution key: pushing to a
    local bare ``/tmp/<owner>/<name>.git``, or to the same
    owner/name on another host, produced an entry that matched an untouched
    GitHub branch at the same SHA and claimed a peer's push as OWN
    (agent-review HIGH on #8768). Every component that distinguishes two
    destinations is therefore kept, and a URL that identifies nothing is a
    refusal rather than a guess.

    A record written before this change keys on the bare ``owner/name`` and so
    matches nothing here — it reads UNKNOWN, the safe direction, rather than
    being reinterpreted under a key it never meant.
    """
    text = url.strip()
    if not text:
        raise PushEvidenceError(
            "cannot derive a repository identity from an EMPTY remote URL. "
            "The record is keyed on it, so there would be nothing to key."
        )
    host, path = _host_and_path(text)
    if not host:
        return "file:" + str(Path(path or text).expanduser().resolve())
    trimmed = path.strip("/")
    if trimmed.endswith(".git"):
        trimmed = trimmed[: -len(".git")]
    segments = [segment for segment in trimmed.split("/") if segment]
    if not segments:
        raise PushEvidenceError(
            f"remote URL {url!r} names host {host!r} but no repository path. "
            "Refusing to guess one: a wrong key records a push nobody can "
            "ever match back."
        )
    return "/".join([host, *segments])


def read_snapshot(text: str) -> dict[str, str]:
    """``refname -> object name`` from the pre-push ref snapshot."""
    snapshot: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        oid, separator, ref = line.partition(" ")
        if not separator or not ref.strip():
            raise PushEvidenceError(
                f"the pre-push ref snapshot is malformed at line {lineno}: "
                f"{line!r}. It is the only immutable reading of what each "
                "source pointed at, so a partial one is refused, not patched."
            )
        snapshot[ref.strip()] = oid.strip()
    return snapshot


def _is_object_name(text: str) -> bool:
    return len(text) == 40 and all(c in "0123456789abcdef" for c in text.lower())


def snapshot_sha(source: str, snapshot: dict[str, str]) -> str | None:
    """What ``source`` pointed at BEFORE the push, or None if unresolvable.

    Resolved against the SNAPSHOT, never against the live repository: pushing
    ``refs/remotes/origin/main:refs/heads/other`` alongside ``main:main`` moves
    the tracking ref, so reading the source afterwards yields the object the
    push did NOT send (agent-review HIGH on #8768).
    """
    if _is_object_name(source):
        return source.lower()
    if source in snapshot:
        return snapshot[source]
    for template in _REF_NAMESPACES:
        candidate = template.format(name=source)
        if candidate in snapshot:
            return snapshot[candidate]
    return None


def remote_branch_sha(url: str, branch: str, *, repo_root: Path) -> str | None:
    """What the DESTINATION holds for ``branch`` now — measured, not assumed."""
    ref = f"{_BRANCH_REF_PREFIX}{branch}"
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "ls-remote", "--exit-code", url, ref],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 2:
        return None
    if proc.returncode != 0:
        raise PushEvidenceError(
            f"`git ls-remote {url} {ref}` failed (rc={proc.returncode}): "
            f"{proc.stderr.strip()}. The destination cannot be read, so this "
            "push cannot be proven; refusing to record an unproven one."
        )
    first = proc.stdout.split("\n", 1)[0].split("\t", 1)[0].strip().lower()
    return first or None


def resolve_pushed_refs(
    porcelain: str,
    *,
    snapshot: dict[str, str],
    remote_reader: Callable[[str, str], str | None],
) -> list[PushedRef]:
    """The branches this push PROVABLY moved, each with its repo and object.

    A ref survives only when git said it moved it, the snapshot says what its
    source pointed at, and the destination now HOLDS exactly that object. A
    dry run fails the third test (the remote never moved) without anyone
    parsing an argument; a concurrent peer push fails it too, and both record
    nothing, which reads as UNKNOWN rather than as a false OWN.
    """
    pushed: list[PushedRef] = []
    for url, source, branch in parse_porcelain(porcelain):
        sent = snapshot_sha(source, snapshot)
        if sent is None:
            continue
        if remote_reader(url, branch) != sent:
            continue
        pushed.append(PushedRef(repo=repo_identity(url), branch=branch, sha=sent))
    return pushed
