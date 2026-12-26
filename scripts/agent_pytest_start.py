#!/usr/bin/env python3
"""Start the run of ``gated-pytest.sh --remote``: its scratch tag, its dispatch, and what follows a lost dispatch.

Ported from the reference consumer's ``pytest_offload_start.py`` (loseit-reference-2026-12/n38), where ten dispatches of
one evening ran into their time limit, created no run, and each kept its slot for about 20 minutes.

A dispatch that failed, or got no answer in time, is LOST: its run is looked up by request id and followed when found.
"No run" counts only from a complete listing sent SETTLE_SECONDS or more after the request ended and read within
LOOKUP_SECONDS of it. The dispatch is then sent again on the same slot, or ``Reservation.sent`` is False, so
``give_back`` frees the slot at once. Without that proof the slot stays reserved. The rules one by one:
docs/agent-pytest-remote.md, "A test request that got no answer".
Guard tests: tests/test_agent_pytest_start.py
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agent_pytest_github import (
    GH_TIMEOUT_SECONDS,
    TITLE_WORD,
    WORKFLOW,
    CommandFailed,
    RemoteRefusal,
    Runner,
    checked,
    create_tag,
    say,
    send_tag,
)
from agent_pytest_slots import (
    SKEW_SECONDS,
    Lane,
    Owner,
    Reservation,
    confirm_claim,
    list_destination,
    request_runs,
    runs_in,
)
from agent_pytest_wait import DISCOVERY_POLL_SECONDS, recover_run

#: The listing's possible lag behind a new run, as in a reclaim's window: "no run" is not read earlier than this.
SETTLE_SECONDS = SKEW_SECONDS
#: The search ends here: the settle time, then room for three listings that each run into their own limit.
LOOKUP_SECONDS = SETTLE_SECONDS + 3 * (GH_TIMEOUT_SECONDS + DISCOVERY_POLL_SECONDS)
#: UNVALIDATED (donor): one request's dispatch is sent at most this many times.
DISPATCH_TRIES = 3
#: An error GitHub itself answered, as ``gh`` words it: ``gh: Server Error (HTTP 502)``.
GITHUB_ANSWERED = re.compile(r"\bHTTP \d{3}\b")


class NamesNoRun(RemoteRefusal):
    """GitHub accepted the dispatch and its answer names no run: one exists, or is about to."""


@dataclass(frozen=True)
class Timing:
    """The clocks of a start; ``too_late`` says why the request may no longer dispatch, empty while it may."""

    sleep: Callable[[float], None]
    clock: Callable[[], float]
    too_late: Callable[[], str]


def unanswered(exc: BaseException) -> bool:
    """The command never finished: it ran into its time limit, or this machine could not start it."""
    return isinstance(exc.__cause__, OSError | subprocess.TimeoutExpired)


def push_tag(run: Runner, root: Path, sha: str, tag: str) -> None:
    """Create the scratch tag and push it, ONCE more after a time-out unless origin's push URL lists it at ``sha``."""
    create_tag(run, root, sha, tag)
    try:
        send_tag(run, root, tag)
    except CommandFailed as exc:
        if not unanswered(exc):
            raise
        say(f"{exc}; looking for the tag on GitHub before a second try")
        if not _tag_landed(run, root, sha, tag):
            send_tag(run, root, tag)


def _tag_landed(run: Runner, root: Path, sha: str, tag: str) -> bool:
    """Whether origin's push URL lists the tag at ``sha``; False when unread, which is said: a second push is safe."""
    ref = f"refs/tags/{tag}"
    try:
        landed = f"{sha}\t{ref}" in list_destination(run, root, ref).splitlines()
    except RemoteRefusal as exc:
        say(f"whether the push of {tag} landed is unknown ({exc}); sending it again")
        return False
    say(f"{tag} {'is' if landed else 'is not'} on GitHub after the push that got no answer")
    return landed


def dispatch(run: Runner, root: Path, repo: str, ref: str, inputs: dict[str, str]) -> int:
    """Send ONE dispatch of ``WORKFLOW`` on ``ref``; the id of the run GitHub says it created."""
    argv = ["gh", "api", "--method", "POST", f"repos/{repo}/actions/workflows/{WORKFLOW}/dispatches",
            "-f", f"ref={ref}", "-F", "return_run_details=true"]
    for key, value in inputs.items():
        argv += ["-f", f"inputs[{key}]={value}"]
    out = checked(run, argv, root, f"dispatching {WORKFLOW} on {repo}@{ref}")
    try:
        run_id = json.loads(out)["workflow_run_id"]
    except (ValueError, KeyError, TypeError):
        run_id = None
    if type(run_id) is int and run_id > 0:
        return run_id
    raise NamesNoRun(f"the dispatch was accepted but its answer names no run ({out.strip()[-300:]!r}): cancel the "
                     f"run titled 'agent-pytest {inputs.get('request_id', '')}' at "
                     f"https://github.com/{repo}/actions/workflows/{WORKFLOW}")


def start_run(lane: Lane, held: Reservation, send: Callable[[], int], timing: Timing) -> tuple[int, float]:
    """The id of this request's run and the clock time its dispatch was sent, from which the start deadline counts.
    ``send`` sends one dispatch. While ``held.sent`` is True only a finished run frees the slot. What follows a lost
    dispatch: module docstring."""
    owner = held.owner
    for tries_left in range(DISPATCH_TRIES - 1, -1, -1):
        sent_at, held.sent = timing.clock(), True
        try:
            return send(), sent_at
        except NamesNoRun as missing:
            return recover_run(lane, owner, missing, timing.sleep, timing.clock), sent_at
        except RemoteRefusal as exc:
            lost = exc
        found = run_of_lost_dispatch(lane, owner, lost, timing)
        if found is not None:
            return found, sent_at
        held.sent = False  # proven: no run exists, so the slot is free to give back or to send from again
        ended = _not_again(lane, held, lost, tries_left, timing)
        if ended:
            raise RemoteRefusal(f"request {owner.request_id}: {_cause(lost)}; no run of it exists, by a complete run "
                                f"listing sent {SETTLE_SECONDS} s or more after it; {ended}. The dispatch: {lost}"
                                ) from lost
        say(f"request {owner.request_id}: its dispatch created no run; sending it again on {held.ref}")
    raise AssertionError("the last try returns or raises")


def _not_again(lane: Lane, held: Reservation, lost: RemoteRefusal, tries_left: int, timing: Timing) -> str:
    """Why the lost dispatch is not sent again, empty when it is. The time is read last: the claim's reads take some."""
    if answered(lost):
        return "not sent again: the same request would get the same answer"
    if not tries_left:
        return f"given up after {DISPATCH_TRIES} tries"
    try:
        confirm_claim(lane, held.ref, held.owner)
    except RemoteRefusal as exc:
        return f"not sent again: {exc}"
    late = timing.too_late()
    return f"not sent again: {late}" if late else ""


def answered(lost: RemoteRefusal) -> bool:
    """GitHub itself answered the lost dispatch with an error."""
    return not unanswered(lost) and GITHUB_ANSWERED.search(str(lost)) is not None


def _cause(lost: RemoteRefusal) -> str:
    if answered(lost):
        return "GitHub refused the dispatch"
    if isinstance(lost.__cause__, subprocess.TimeoutExpired):
        return "the dispatch ran into its time limit on this machine (not a missing runner)"
    return "the dispatch failed on this machine or its network (not a missing runner)"


def run_of_lost_dispatch(lane: Lane, owner: Owner, lost: RemoteRefusal, timing: Timing) -> int | None:
    """The run of a dispatch that ended with ``lost``, found by request id however late; None once it is PROVEN that
    there is none (module docstring); raises when LOOKUP_SECONDS pass without that proof. A failed listing is said."""
    began, unread = timing.clock(), "none was sent late enough"
    say(f"{lost}; looking for its run by request id")
    while (sent := timing.clock() - began) < LOOKUP_SECONDS:
        try:
            found = listed_run(lane, owner)
        except (RemoteRefusal, ValueError, KeyError, TypeError) as exc:
            unread = f"{type(exc).__name__}: {exc}"
            say(f"WARNING: request {owner.request_id} in {lane.repo}: the run listing sent {sent:.0f} s after its lost "
                f"dispatch could not be used, {timing.clock() - began:.0f} s after it ({unread})")
        else:
            if found is not None:
                say(f"found run {found} by its request id instead")
                return found
            read = timing.clock() - began
            if sent >= SETTLE_SECONDS and read <= LOOKUP_SECONDS:
                return None
            if read > LOOKUP_SECONDS:
                unread = f"the last one was read {read:.0f} s after it, too late to count"
        left = LOOKUP_SECONDS - (timing.clock() - began)
        if left > 0:
            timing.sleep(min(DISCOVERY_POLL_SECONDS, left))
    raise RemoteRefusal(f"{lost}; whether it created a run is unknown: no complete run listing could be read "
                        f"{SETTLE_SECONDS} to {LOOKUP_SECONDS} s after it ({unread})") from lost


def listed_run(lane: Lane, owner: Owner) -> int | None:
    """The run of ``owner``'s request in ONE complete listing, None when it holds none; raises when it cannot say: a
    fresh run is listed under the workflow's own name until GitHub renders the title that names its request."""
    runs = runs_in(lane, *owner.window(), owner.request_id)
    mine = request_runs(runs, owner.request_id)
    if mine:
        return int(str(mine[0]["id"]))
    unnamed = [run.get("id") for run in runs if str(run.get("display_title", "")).split()[:1] != [TITLE_WORD]]
    if unnamed:
        raise RemoteRefusal(f"runs {unnamed} name no request yet: one of them may be request {owner.request_id}'s")
    return None
