"""Which room member pushed a parent's reviewed commit: the author that ``authors.py`` leaves its findings to.

Two places on this host say who pushed, both by the exact commit:

* the push service (``scripts/push_spool``) keeps each request with the session that asked for it. Its word comes first:
  ``pr-push.sh`` records the service's pushes too, but not for which Claude session;
* ``pr-push.sh`` records every other push with its Claude session, where ``pr_push.record_dir`` is set.

In each the newest push alone decides. When that one cannot be read or names no session, the commit has no known author,
and an older push never stands in for it. A session becomes a member by the rules of ``push_spool.notify``, but never by
its branch: a branch name proves nobody. Whatever could not be read is a line of ``Found.notes``.
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from push_spool.store import Entry, Spool

#: Sorts after every time a record holds: a push whose time cannot be read may be the newest one.
_UNDATED: Final = "~"


@dataclass(frozen=True)
class Found:
    """Who pushed each commit; one without a known author is absent. ``notes`` says what stood in its way."""

    members: Mapping[str, str] = field(default_factory=dict)
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Source:
    """The repository whose pushes are asked for; *config* is the parsed ``.hstack.yaml`` at *where*, of that repository
    or, for a fork, of the one it was forked from. *sender* is the member the drain posts as, empty without a room."""

    repo: str
    root: Path
    where: str
    config: Mapping[object, object]
    sender: str = ""


def _asked_push(spool: Spool, entry: Entry, notes: list[str]) -> tuple[str, str, str] | None:
    """``(commit, time, session)`` of a request that was pushed, or may have been: then its session is empty."""
    from push_spool.store import SpoolError, read_result

    if not entry.error:
        result, request = entry.result, entry.request
        if request is None or result is None or result.state != "pushed":
            return None
        return result.head or request.expected_head, result.updated_at, request.owner_session
    notes.append(f"a request to the push service cannot be read: {entry.error}")
    if entry.request is not None:  # its result is the unreadable half
        return entry.request.expected_head, _UNDATED, ""
    try:
        result = read_result(spool, entry.id)
    except SpoolError as exc:  # neither half says which commit it was
        notes.append(f"nor can its result: {exc}")
        return None
    return (result.head, result.updated_at, "") if result and result.state == "pushed" and result.head else None


def _asked(source: Source, shas: Collection[str], notes: list[str]) -> dict[str, str]:
    """The session that asked the push service for each commit; none where the service has no folder, and none for a
    fork: the service pushes to the configured repository only."""
    from push_spool.config import repo_of
    from push_spool.store import Spool, entries

    served = repo_of(source.where, source.config)
    if served.github.casefold() != source.repo.casefold():
        return {}
    spool = Spool(served.folder(Path.home()))
    pushes = [one for entry in entries(spool) if (one := _asked_push(spool, entry, notes)) and one[0] in shas]
    return {sha: session for sha, _at, session in sorted(pushes, key=lambda one: one[1])}


def _recorded(source: Source, shas: Collection[str], notes: list[str]) -> dict[str, str]:
    """The Claude session that ``pr-push.sh`` recorded for each commit; none where no record is kept."""
    from pr_push_store import recorded_at
    from session_review_pushes import own_records

    found: dict[str, str] = {}
    for entry in sorted(own_records(source.repo, source.root) or [], key=recorded_at):
        if entry["sha"] in shas:
            found[str(entry["sha"])] = str(entry.get("claude_session") or "")
    notes += [f"the newest recorded push of {sha[:12]} names no Claude session"
              for sha, session in found.items() if not session]
    return found


_READERS: Final[tuple[Callable[[Source, Collection[str], list[str]], dict[str, str]], ...]] = (_asked, _recorded)


def _sessions(source: Source, shas: Collection[str], notes: list[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    for read in _READERS:
        left = frozenset(shas) - found.keys()
        try:
            found |= read(source, left, notes) if left else {}
        except (ImportError, OSError, RuntimeError, ValueError) as exc:
            notes.append(f"who pushed {len(left)} commit(s) cannot be read, so they have no known author: "
                         f"{type(exc).__name__}: {exc}")
            break  # the next place could only name an older push
    return found


def find(source: Source, shas: Collection[str]) -> Found:
    """The author of each commit of *shas* that has a known one. It reads this host's files; what cannot be read is a
    note, never an exception."""
    service = importlib.util.find_spec("push_spool")
    if service is None or service.submodule_search_locations is None:  # a push_spool.py of the repository's own
        return Found(notes=("no author is known: hstack's scripts/push_spool, whose `notify` rules name a session's "
                            "member, is not here",))
    from push_spool import notices
    from push_spool.config import SpoolConfigError, parse

    try:
        rules = parse(source.where, source.config).notify
    except SpoolConfigError as exc:
        return Found(notes=(f"no author is known: {exc}",))
    notes: list[str] = []
    members: dict[str, str] = {}
    for sha, session in _sessions(source, shas, notes).items():
        if not session:
            continue
        to = notices.route(session, "", None, rules, source.sender)  # no branch: its prefix names no author
        if to.unmapped:
            notes.append(to.unmapped)
        else:
            members[sha] = to.member
    return Found(members, tuple(dict.fromkeys(notes)))
