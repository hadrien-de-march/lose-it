"""The merge hold of a repository: what it is, where it lives, and the ONE reader every merge path uses.

A hold is an OPEN issue labelled ``merge-hold`` whose body carries one record line. An issue, because every session and
every server already reads issues with the login it has; because "no hold" is a plain empty list, where a missing git
ref or repository variable answers the same 404 as a login that may not read it; and because GitHub dates it, so its
longest possible life does not rest on what the text says. A commit status, which carries the writer lease, needs a
commit that stays put, and the head of the main branch does not. Only an account with triage rights can put the label.

* ``tested-only``: a pull request the gate accepts merges once the tests naming its changed files ran green on its head;
* ``closed``: nothing merges, except a pull request the hold names.

A hold can only add a wait: it is read after the gate accepted the merge, and never makes a refusal pass.

A hold always ends. It counts until its end time, and never past :data:`MAX_MINUTES` after GitHub created its issue.
An issue whose record cannot be read counts as ``closed`` for that long, then as ended.

When the listing cannot be read, :func:`read` does not raise, and it asks nothing of the host instead, so a server and
a laptop decide alike. GitHub limiting the account, or not answering after every retry, makes THIS try wait
(:attr:`Reading.unanswered`): the merge needs the same GitHub, and the next try reads again. An answer that waiting
cannot change (no permission, issues turned off, a listing of another shape) applies no hold and says so in
:attr:`Reading.warning`: refusing there would stop every merge for good.

Python 3.8 compatible: the merge gate may run it.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple  # noqa: UP035 -- the merge gate may run Python 3.8

from _gh_rest_etag_cache import RestUnavailable, Runner, get_page, run_gh
from gh_backoff import classify

LABEL = "merge-hold"
TESTED_ONLY = "tested-only"
CLOSED = "closed"
#: The longest one hold may last, per level. ``closed`` stops everybody, so it covers a changelog fold and the start of
#: a proof run; ``tested-only`` covers a repair of the main branch. The owner sets a new hold to go on.
MAX_MINUTES: Dict[str, int] = {TESTED_ONLY: 360, CLOSED: 60}
#: Exit status of a merge refused because a hold is live, in the reader and in the guarded merge.
HELD_EXIT = 16
#: What :func:`gh_backoff.classify` calls a GitHub that did not answer, as opposed to one that refused.
_NO_ANSWER = ("primary", "secondary", "transient")
_RECORD_RE = re.compile(r"^<!-- merge-hold:v1 (\{.*\}) -->\s*$", re.M)


@dataclass(frozen=True)
class Hold:
    """One live or ended hold. ``fault`` says why its record could not be read; empty for a sound one."""

    number: int
    level: str
    owner: str
    reason: str
    ends_at: datetime
    allow: Tuple[int, ...] = ()
    fault: str = ""

    def text(self) -> str:
        """The hold in one line: level, owner, reason, end time, issue."""
        if self.fault:
            return (f"issue #{self.number} is labelled {LABEL} and its record cannot be read ({self.fault}), so it "
                    f"counts as {CLOSED} until {paris(self.ends_at)}; close that issue if it is no hold")
        return (f"level {self.level}, set by {self.owner} until {paris(self.ends_at)}, reason: {self.reason} "
                f"(issue #{self.number})")


@dataclass(frozen=True)
class Reading:
    """The live holds, strictest first; or why they are not known: wait and read again, or go on and say so."""

    holds: Tuple[Hold, ...] = ()
    unanswered: str = ""
    warning: str = ""


def paris(moment: datetime) -> str:
    """``moment`` in Paris time; in UTC, said so, on a host without time zone data. With its year: the hold's issue
    carries this text, and the board judges no stated date without one (``issues_dated_due``)."""
    try:
        from zoneinfo import ZoneInfo
        return moment.astimezone(ZoneInfo("Europe/Paris")).strftime("%d %b %Y %H:%M Paris")
    except (ImportError, KeyError):  # why: no time zone data (ZoneInfoNotFoundError is a KeyError); the text says UTC
        return moment.astimezone(timezone.utc).strftime("%d %b %Y %H:%M UTC")


def endpoint(repo: str) -> str:
    return f"repos/{repo}/issues?labels={LABEL}&state=open&per_page=100"


def instant(text: object) -> datetime:
    """A ``...Z`` instant; anything else raises :class:`ValueError`."""
    return datetime.strptime(str(text), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def record_line(level: str, owner: str, reason: str, ends_at: datetime, allow: Tuple[int, ...]) -> str:
    """The body line :func:`parse` reads back. ``>`` is escaped, so no reason can close the comment."""
    record = {"level": level, "owner": owner, "reason": reason, "allow": list(allow),
              "ends_at": ends_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    text = json.dumps(record, sort_keys=True).replace(">", "\\u003e")
    return f"<!-- merge-hold:v1 {text} -->"


def _record(body: object) -> Tuple[str, str, str, datetime, Tuple[int, ...]]:
    found = _RECORD_RE.findall(str(body or "").replace("\r\n", "\n"))
    if len(found) != 1:
        raise ValueError(f"{len(found)} record lines, expected 1")
    record = json.loads(found[0])
    level, owner, reason = (record.get(key) for key in ("level", "owner", "reason"))
    if level not in (TESTED_ONLY, CLOSED):
        raise ValueError(f"unknown level {level!r}")
    if not isinstance(owner, str) or not owner or not isinstance(reason, str) or not reason:
        raise ValueError("no owner or no reason")
    allow = record.get("allow")
    if not isinstance(allow, list) or not all(type(number) is int for number in allow):
        raise ValueError(f"allow is {allow!r}, not a list of numbers")
    return level, owner, reason, instant(record.get("ends_at")), tuple(allow)


def parse(row: Dict[str, object]) -> Optional[Hold]:
    """The hold of one issue row; ``None`` for a pull request. A row GitHub did not number or date raises."""
    if "pull_request" in row:
        return None
    number, created = row.get("number"), instant(row.get("created_at"))
    if not isinstance(number, int):
        raise ValueError(f"an issue row numbered {number!r}")
    try:
        level, owner, reason, ends_at, allow = _record(row.get("body"))
    except ValueError as exc:
        return Hold(number, CLOSED, "unknown", "", created + timedelta(minutes=MAX_MINUTES[CLOSED]), (), str(exc))
    latest = created + timedelta(minutes=MAX_MINUTES[level])
    return Hold(number, level, owner, reason, min(ends_at, latest), allow)


def every_hold(body: str) -> List[Hold]:
    """Every open hold issue of one listing answer, ended ones included."""
    rows = json.loads(body)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("the issue listing is not a list of issues")
    return [hold for hold in map(parse, rows) if hold is not None]


def live(holds: List[Hold], now: datetime) -> Tuple[Hold, ...]:
    """The holds not ended at ``now``: ``closed`` first, then the oldest issue."""
    return tuple(sorted((hold for hold in holds if now < hold.ends_at), key=lambda h: (h.level != CLOSED, h.number)))


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def read(repo: str, run: Runner = run_gh, now: Optional[datetime] = None) -> Reading:
    """The live holds of ``repo``: ONE conditional REST read, which costs no quota while nothing changed.

    It has the time limit and the retries of every read of :mod:`_gh_rest_etag_cache`. The module text says what a
    listing that cannot be read means.
    """
    answers: List["subprocess.CompletedProcess[str]"] = []

    def kept(argv: List[str]) -> "subprocess.CompletedProcess[str]":
        answers.append(run(argv))
        return answers[-1]

    try:
        return Reading(live(every_hold(get_page(endpoint(repo), kept)[0]), now or utc_now()))
    except (RestUnavailable, ValueError) as exc:
        cause = " ".join(str(exc).split())[:300]
    if answers and classify(answers[-1], lambda: None)[0] in _NO_ANSWER:
        return Reading(unanswered=f"GitHub did not say whether merges of {repo} are held ({cause})")
    return Reading(warning=f"WARNING: the merge hold of {repo} cannot be read ({cause}), so NONE IS APPLIED. Look at "
                           f"the open issues labelled {LABEL} if a release is under way.")
