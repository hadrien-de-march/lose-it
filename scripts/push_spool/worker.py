"""The worker ``tick`` starts for one request: hold the branch, push once, record what it gave.

A request whose session submitted the same branch again later is ``replaced``: the later one pushes. A push that still
runs although its worker died is left to end: until then no request of its branch is tried, not even one that starts
before the others.

A try that gave no result is due again after :data:`RETRY_SECONDS`, at most ``MAX_ATTEMPTS`` times. A try only GitHub's
rate limit refused gives its attempt back and waits for the limit to end, at most ``rate_limit.WALL_SECONDS`` in all.
"""

from __future__ import annotations

import os
from collections.abc import Callable, MutableMapping
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from . import rate_limit
from .processes import survivor
from .pushing import Outcome, Tools, process
from .store import (
    MAX_ATTEMPTS,
    REPLACED,
    REQUEUED,
    Request,
    Result,
    Spool,
    append_outcome,
    branch_lock,
    entries,
    local,
    outcome_line,
    parse_stamp,
    read_request,
    read_result,
    try_lock,
    utc_stamp,
    write_result,
)

RETRY_SECONDS: Final = 300
#: All a push inherits: what the service itself has, and the login ``pin_gh_token`` set. A tick or a worker started by
#: hand would otherwise carry its shell's switches (``PR_PUSH_STATIC_PREFLIGHT=off``, a guard waiver,
#: ``*_ALLOW_DANGEROUS``) into the pushes of other sessions.
KEPT_VARIABLES: Final = frozenset({
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "SSH_AUTH_SOCK",
    "GH_CONFIG_DIR", "GH_TOKEN"})

#: Make this process fit to push the request (its account, its session); a RuntimeError is a try without a result.
Prepare = Callable[[Request], None]


def settle(running: Result, outcome: Outcome, now: datetime, zone: str) -> Result:
    """The result a try's outcome makes of the ``running`` one. The wait for GitHub's rate limit is counted over tries
    in a row: a try that ended any other way ends that wait."""
    done = replace(running, state=outcome.state, updated_at=utc_stamp(now), reason=outcome.reason, pid=None,
                   pr=outcome.pr or running.pr)
    if outcome.limit is not None:
        return _wait(done, outcome.limit, now, zone)
    done = replace(done, limited_since=None)
    if outcome.state != "retry":
        return done
    if running.attempts >= MAX_ATTEMPTS:
        return replace(done, state="failed", reason=f"no result after {running.attempts} tries; the last: "
                                                    f"{outcome.reason}")
    return replace(done, next_after=utc_stamp(now + timedelta(seconds=RETRY_SECONDS)))


def _wait(done: Result, limit: rate_limit.Limit, now: datetime, zone: str) -> Result:
    since = parse_stamp(done.limited_since, done.id) if done.limited_since else now
    wall = since + timedelta(seconds=rate_limit.WALL_SECONDS)
    if now >= wall:
        return replace(done, state="failed", reason=(
            f"GitHub's rate limit has refused every try since {local(since, zone)}, "
            f"{rate_limit.WALL_SECONDS // 3600} h ago; the last: {limit.line}"))
    due = min(rate_limit.due(limit, now), wall)
    return replace(done, state=REQUEUED, attempts=max(0, done.attempts - 1), next_after=utc_stamp(due),
                   limited_since=utc_stamp(since),
                   reason=f"queued again for {local(due, zone)}, after GitHub's rate limit: {limit.line}")


def with_refill(outcome: Outcome, tools: Tools, folder: Path) -> Outcome:
    """A limit whose output named no end gets that of the bucket GitHub reads as empty. The call counts against none."""
    if outcome.limit is None or outcome.limit.ends is not None:
        return outcome
    done = tools.run(["gh", "api", "rate_limit"], folder, None)
    try:
        if done.code != 0:
            raise ValueError(f"exit {done.code}: {done.out.strip()[-300:]}")
        if (ends := rate_limit.empty_bucket_refill(done.out)) is not None:
            return replace(outcome, limit=replace(outcome.limit, ends=ends))
        why = "shows room in both buckets, as under a secondary limit"
    except ValueError as exc:
        why = f"gave no answer ({exc})"
    unknown = (f"{outcome.limit.line}; its end is unknown, so the wait is the plain {rate_limit.NO_REFILL_SECONDS} s: "
               f"`gh api rate_limit` {why}")
    return replace(outcome, limit=replace(outcome.limit, line=unknown))


def take_identity(request: Request, env: MutableMapping[str, str]) -> None:
    """Push as the session that submitted, so ``pr-ownership.py`` reads the push as its own and not as a stranger's,
    with :data:`KEPT_VARIABLES` alone of the rest."""
    for name in set(env) - KEPT_VARIABLES:
        del env[name]
    env.update(request.identity)


def _start(spool: Spool, request: Request, tools: Tools) -> Result | None:
    """The ``running`` result of this try, written before anything is pushed; None when the request ended or is not due
    yet: on a slow host two ticks may each start a worker for it, and the second one finds the first one's result."""
    before, clock = read_result(spool, request.id), tools.clock()
    early = before is not None and before.next_after and parse_stamp(before.next_after, before.id) > clock
    if early or (before is not None and before.final):
        return None
    now = utc_stamp(clock)
    running = Result(request.id, "running", (before.attempts if before else 0) + 1, now,
                     pr=before.pr if before else request.pr, log=str(spool.log_path(request.id)), pid=os.getpid(),
                     limited_since=before.limited_since if before else None,
                     started_at=before.started_at if before else now)
    write_result(spool, running)
    return running


def _replacement(spool: Spool, request: Request) -> Outcome | None:
    """The end of a request whose session submitted another commit of the branch later: that one is its last word."""
    later = [entry.request for entry in entries(spool) if entry.request is not None
             and (entry.request.branch, entry.request.owner_session) == (request.branch, request.owner_session)
             and entry.request.created_at > request.created_at
             and entry.request.expected_head != request.expected_head]
    if not later:
        return None
    last = max(later, key=lambda one: one.created_at)
    return Outcome(REPLACED, f"the same session submitted {last.expected_head} later, as {last.id}")


def _try(spool: Spool, request: Request, tools: Tools, prepare: Prepare) -> Outcome:
    if (replaced := _replacement(spool, request)) is not None:
        return replaced
    log = spool.log_path(request.id)
    try:
        prepare(request)
    except RuntimeError as exc:
        return Outcome("retry", str(exc))
    return with_refill(process(request, tools, log), tools, log.parent)


def _surviving(spool: Spool, branch: str, now: datetime) -> str:
    """The push of ``branch`` that outlived its worker, whichever request it belongs to; empty when none does."""
    for entry in entries(spool):
        if entry.request is not None and entry.request.branch == branch:
            if push := survivor(spool.log_path(entry.id), now):
                return f"the push of {entry.id} ({push})"
    return ""


def work(spool: Spool, request_path: Path, tools: Tools, zone: str, prepare: Prepare) -> int:
    """Make one try of the request at ``request_path``; 0 once its result is written, or when it is not its turn."""
    request = read_request(request_path)
    with try_lock(branch_lock(spool, request.branch)) as got:
        if got and (push := _surviving(spool, request.branch, tools.clock())):
            print(f"{request.id}: {push} outlived its worker; nothing is started beside it")
            return 0
        running = _start(spool, request, tools) if got else None
        if running is None:
            return 0
        if running.attempts > MAX_ATTEMPTS:  # each earlier worker died before it could record a result
            outcome = Outcome("retry", "the worker died during the push")
            running = replace(running, attempts=MAX_ATTEMPTS)
        else:
            outcome = _try(spool, request, tools, prepare)
        now = tools.clock()
        result = settle(running, outcome, now, zone)
        if result.state == "pushed":
            result = replace(result, head=request.expected_head)
        write_result(spool, result)
        line = outcome_line(request, result, now, zone)
        append_outcome(spool, request, line)
        print(line)
    return 0
