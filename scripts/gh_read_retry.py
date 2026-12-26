"""Ask GitHub a READ again when the network or GitHub itself dropped it, inside the same pass.

BEFORE: one ``gh pr view`` that met a TLS time-out or an HTTP 502 cost the merge janitor that pull request until its
next tick, and one ``gh pr list`` or ``gh repo view`` cost it the whole tick.

NOW :func:`ask` makes such a read again, up to two more times, 2 s then 5 s later, and returns the last answer as it is:
a read that stays dropped fails exactly where it failed before, with its cause, and is never read as an empty answer.

* Only a READ (``gh_backoff.is_read_call``): a merge, a comment, a label or a close whose answer was lost may have
  landed, so a write is sent once.
* Only a DROPPED one (:func:`dropped_by`). A refusal (a 4xx, a spent or throttled bucket, the quota floor) is an answer.
  ``gh_backoff.run_with_backoff`` waits up to four minutes for a throttled bucket; the janitor leaves that to its next
  tick, so this module keeps to dropped reads.
* Within an :class:`Allowance`: the seconds one process may spend on asking again, the repeated calls included. A new
  try takes its share before it starts, so tries that run side by side do not each count on the same seconds.

``$HSTACK_GH_BACKOFF_SCHEDULE`` replaces the pauses, as it does ``gh_backoff``'s.
"""

from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence

import gh_backoff

#: The pause before each new try; their count is how often one read is asked again.
PAUSES_SECONDS = (2.0, 5.0)
#: What a process that sets no allowance of its own may spend on asking again.
ALLOWANCE_SECONDS = 60.0
#: The longest one new try may run: a read GitHub answers takes a few seconds. UNVALIDATED.
TRY_SECONDS = 30.0
#: Dropped reads ``gh_backoff.transient_cause`` leaves alone: GitHub's own failure (HTTP 500, or the words its GraphQL
#: answers with) and a name that did not resolve.
_READ_DROPPED_RE = re.compile(r"\bhttp(?:/[\d.]+)? 500\b|something went wrong while executing your query|no such host")
#: An answer, whatever else its text quotes: a 4xx, a throttled or spent bucket, the quota floor's refusal.
_ANSWERED_RE = re.compile("|".join((r"\bhttp(?:/[\d.]+)? 4\d\d\b", "rate_limited", "quota floor", *map(
    re.escape, (*gh_backoff.SECONDARY_MARKERS, *gh_backoff.AMBIGUOUS_MARKERS, *gh_backoff.PRIMARY_MARKERS)))))

Completed = subprocess.CompletedProcess[str]
#: One try: ``None`` runs it under the caller's own bound, a number ends it after so many seconds.
Call = Callable[[float | None], Completed]


class Allowance:
    """Seconds left for asking again, shared by the threads of one process."""

    def __init__(self, seconds: float) -> None:
        self._left = seconds
        self._lock = threading.Lock()

    def left(self) -> float:
        with self._lock:
            return self._left

    def take(self, seconds: float) -> float:
        """At most ``seconds`` for one new try, gone for every other thread; what it does not use is given back."""
        with self._lock:
            taken = min(seconds, max(self._left, 0.0))
            self._left -= taken
            return taken

    def give_back(self, seconds: float) -> None:
        """What a new try left of its share; below zero for one that ran longer."""
        with self._lock:
            self._left += seconds

    def grant(self, seconds: float) -> None:
        """``seconds`` are left from now on, whatever was spent."""
        with self._lock:
            self._left = seconds


#: The allowance of this process; a pass that knows its own bound grants its own number first.
PROCESS = Allowance(ALLOWANCE_SECONDS)


def dropped_by(proc: Completed) -> str | None:
    """What dropped a failed read (``tls handshake timeout``, ``http 502``, ...), or ``None`` when it was answered."""
    text = (proc.stderr or "").lower()
    if proc.returncode == 0 or _ANSWERED_RE.search(text):
        return None
    found = _READ_DROPPED_RE.search(text)
    return found.group(0) if found else gh_backoff.transient_cause(proc)


def _say(text: str) -> None:
    print(f"gh-read-retry: {text}", file=sys.stderr, flush=True)


def _again(call: Call, pause: float, share: float, allowance: Allowance) -> Completed | None:
    """``call`` after ``pause``, ended when its ``share`` of the allowance is; the rest of the share goes back. ``None``
    when the pause lasted longer than asked, as on a busy machine, and left nothing for the call."""
    started = time.monotonic()
    try:
        time.sleep(pause)
        left = share - (time.monotonic() - started)
        return call(left) if left > 0 else None
    finally:
        allowance.give_back(share - (time.monotonic() - started))


def ask(argv: Sequence[str], call: Call, *, allowance: Allowance | None = None) -> Completed:
    """The answer of ``call``, which runs the ``gh`` command ``argv``; a dropped read is asked again.

    The last answer comes back as it is, so every caller keeps its own failure path. A new try that outlasts its share
    of the allowance is ended and the answer before it comes back: it says why the read failed.
    """
    limit, proc, what = allowance or PROCESS, call(None), " ".join(argv[:4])
    if not gh_backoff.is_read_call(argv):
        return proc
    for pause in gh_backoff.schedule(PAUSES_SECONDS):
        cause = dropped_by(proc)
        if cause is None:
            return proc
        share = limit.take(pause + TRY_SECONDS)
        if share <= pause:
            limit.give_back(share)
            _say(f"{what} was dropped ({cause}) and is not asked again: this process spent its time for that")
            return proc
        _say(f"{what} was dropped ({cause}); asked again in {pause:g} s")
        try:
            answer = _again(call, pause, share, limit)
        except subprocess.TimeoutExpired as exc:
            _say(f"{what}: the new try had no answer in {exc.timeout:.0f} s, all it had for that")
            return proc
        if answer is None:
            _say(f"{what} is not asked again after all: the pause took all {share:.3g} s it had for that")
            return proc
        proc = answer
    return proc
