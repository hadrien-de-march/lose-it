"""Compares each push record on GitHub with the machine that pushed: its own record of pushes, the requests to its push
service, and the logs of the session that the record names (docs/session-review.md, "The audit").

``tampered`` needs positive evidence, because it stops every session review of the branch for 7 days. A log that shows
no push is none by itself. What cannot be told apart from an honest push is ``missing`` and accuses nobody.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from functools import cached_property, lru_cache
from pathlib import Path

import session_review_audit_push_logs as logs
from session_review_audit_judge import Judgement
from session_review_audit_logs import LogUnreadable
from session_review_audit_pass import AGAIN_SECONDS, PASSES, Pass, count, first_seen, record, say
from session_review_audit_state import RunState
from session_review_pushes import made_by_the_line, own_records
from session_review_records import Push, branch8, session8, short
from session_review_standing import CLEAN, MISSING, TAMPERED

HERE = Path(__file__).resolve().parent
Key = tuple[str, str]


def _service_requests() -> list[dict[str, object]]:
    """The pushes that hstack's own push service made here, each as a record of the session that asked for it."""
    if not (HERE / "push_spool" / "store.py").is_file():
        return []
    from push_spool import config, store

    _settings, repo = config.load(config.find(HERE))
    asked = store.entries(store.Spool(repo.folder(Path.home())))
    if broken := [one.error for one in asked if one.error]:
        raise ValueError(f"{len(broken)} request(s) to the push service cannot be read, the first: {broken[0]}")
    return [{"branch": one.request.branch, "sha": one.result.head, "claude_session": one.request.owner_session}
            for one in asked if one.request and one.result and one.result.state == "pushed" and one.result.head]


def _by_push(entries: Iterable[Mapping[str, object]]) -> dict[Key, set[str]]:
    """The session of each push, by the branch and the head as a record on GitHub names them; empty for a record that
    names a program or the number of a process."""
    found: dict[Key, set[str]] = {}
    for one in entries:
        key = branch8(str(one["branch"])), short(str(one["sha"]))
        found.setdefault(key, set()).add(str(one.get("claude_session") or ""))
    return found


class Own:
    """What this machine itself wrote down about the pushes to one repository. ``unread``: why the requests to a push
    service cannot be read; nobody is accused then."""

    def __init__(self, repo: str) -> None:
        entries = own_records(repo, HERE) or []
        self.unread = ""
        self.by_push = _by_push(entries)
        self.heads = {head for _branch, head in self.by_push}
        self.names = {branch8(str(one["branch"])): str(one["branch"]) for one in entries}
        self.since = min((float(str(one["recorded_at"])) for one in entries), default=math.inf)

    @cached_property
    def asked(self) -> dict[Key, set[str]]:
        """The same from the requests to a push service. Read only when the record above does not settle a push."""
        try:
            return _by_push([*made_by_the_line(), *_service_requests()])
        except (RuntimeError, OSError, ValueError, ImportError) as error:  # told once by the pass, see ``step``
            self.unread = f"{type(error).__name__}: {error}"
            return {}


class Logs:
    """The logs of the sessions that these records name, each read once in a pass for all of them."""

    def __init__(self, pushes: Iterable[Push]) -> None:
        self.wanted: dict[str, set[str]] = {}
        for push in pushes:
            self.wanted.setdefault(push.session8, set()).update((push.branch8, push.head12))
        self.shown = lru_cache(maxsize=None)(logs.shown)
        self.silence = lru_cache(maxsize=None)(
            lambda session: logs.silence(session, frozenset(self.wanted[session])))
        self.same_history = lru_cache(maxsize=None)(logs.same_history)


def _by_another(push: Push, others: set[str], beside: set[str], read: Logs) -> Judgement:
    """This machine names other sessions for the push. Beside a record of the one that pushed, nobody is hidden."""
    if any(session8(one) in beside for one in others):
        return Judgement(MISSING, "the session that pushed is on record too, and this one is not known here")
    if any(read.same_history(push.session8, one) for one in others):
        return Judgement(MISSING, "the session that pushed went on under this id, or this one under the other")
    return Judgement(TAMPERED, "this machine's own record names another session for this push")


def _by_silence(push: Push, own: Own, read: Logs) -> Judgement:
    """Nothing here names a session for the push: only a whole log without a word of the branch or the commit
    speaks against it."""
    if push.head12 in own.heads or (push.branch8, push.head12) in own.asked:
        return Judgement(MISSING, "this machine pushed that commit, and its record does not say for which session")
    if own.since >= push.at:
        return Judgement(MISSING, "this machine's own record of pushes does not reach back to this one")
    found = read.silence(push.session8)
    if found.why:
        return Judgement(MISSING, found.why)
    if {push.branch8, push.head12} & found.named:
        return Judgement(MISSING, "the session's log names the branch or the commit and shows no push of it")
    if not found.first < push.at < found.last:
        return Judgement(MISSING, "the session's log does not cover the time of the push")
    return Judgement(TAMPERED, "the session's log is whole and names neither the branch nor the commit, and this "
                               "machine has no record of the push")


def judge(push: Push, own: Own, beside: set[str], read: Logs) -> Judgement:
    """One push record; *beside* are the sessions that other records name for the same push. ``clean`` is only kept in
    the audit's memory."""
    key = push.branch8, push.head12
    named = own.by_push.get(key, set())
    if any(session8(one) == push.session8 for one in named):
        return Judgement(CLEAN, "this machine's own record names the session")
    if any(session8(one) == push.session8 for one in own.asked.get(key, ())):
        return Judgement(CLEAN, "the session asked the push service for it")
    if push.branch8 in read.shown(push.session8):
        return Judgement(CLEAN, "the session's log shows a push of the branch")
    if own.unread:
        return Judgement(MISSING, "the requests to the push service cannot be read")
    if named and "" not in named:
        return _by_another(push, named, beside, read)
    return _by_silence(push, own, read)


def _settled(one: Pass, kept: RunState | None) -> bool:
    """A push that agreed or was found untrue stays so. A log may come back or grow, so a missing one is compared again
    now and then."""
    if kept is None:
        return False
    waits = kept.posted == kept.result == MISSING and one.now - kept.looked < AGAIN_SECONDS
    return kept.result == CLEAN or kept.posted == TAMPERED or waits


def _audit(one: Pass, push: Push, own: Own, beside: set[str], read: Logs) -> None:
    """Judge one record, and write the result once enough passes agree on it. One that agrees is not written."""
    kept = one.state.runs.setdefault(push.record_id, first_seen(one, push.record_id))
    if kept.posted == TAMPERED:
        return
    try:
        found = judge(push, own, beside, read)
    except LogUnreadable as error:  # it accuses nobody, and the pass fails, so that somebody looks at the log
        one.trouble.append(f"push record {push.record_id}: {error}")
        found = Judgement(MISSING, "a log of the session cannot be read")
    count(one, kept, found.result, "push")
    if found.result == CLEAN:
        return
    if kept.posted != found.result and kept.passes >= PASSES[found.result]:
        record(one, push.record_id, kept, found.why, "push record")
    else:
        say(f"push record {push.record_id}: {found.result} ({found.why}), seen {kept.passes} time(s)")


def step(one: Pass) -> None:
    """Every push record of the window without a settled result. One written by hand and marked so needs none."""
    waiting = [push for push in one.known.pushes
               if not push.unseen and not _settled(one, one.state.runs.get(push.record_id))]
    if not waiting:
        return
    try:
        own, read = Own(one.repo), Logs(waiting)
    except Exception as error:  # noqa: BLE001 -- named; the reviews were compared and stay so
        one.trouble.append(f"no push record was compared: {type(error).__name__}: {error}")
        return
    sessions: dict[Key, set[str]] = {}
    for push in one.known.pushes:
        sessions.setdefault((push.branch8, push.head12), set()).add(push.session8)
    for push in waiting:
        beside = sessions[push.branch8, push.head12] - {push.session8}
        try:
            _audit(one, push, own, beside, read)
        except Exception as error:  # noqa: BLE001 -- one record that cannot be compared must not stop the others
            one.trouble.append(f"push record {push.record_id}: {type(error).__name__}: {error}")
    one.trouble += [f"the requests to the push service: {own.unread}"] if own.unread else []
    states = Counter(kept.result for push in waiting if (kept := one.state.runs.get(push.record_id)))
    say(f"{len(waiting)} push record(s) compared: "
        f"{', '.join(f'{states[name]} {name}' for name in sorted(states) if name) or 'none has a result'}")


def branch_name(repo: str, push: Push) -> str:
    """The branch of a push as this machine's own record names it, empty when it does not or cannot be read; a pass
    names that failure itself."""
    try:
        return Own(repo).names.get(push.branch8, "")
    except Exception as error:  # noqa: BLE001 -- the room is told all the same, without the name
        say(f"the branch of push record {push.record_id} cannot be looked up: {type(error).__name__}: {error}")
        return ""
