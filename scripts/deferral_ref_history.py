#!/usr/bin/env python3
"""Whether GitHub's OWN merge put a commit on the default branch -- observed.

The pull-request payload cannot answer this (hstack#1686). A squash GitHub
performed and a direct push whose branch was rewritten afterwards are the same
bytes there: a merge commit the pull request never had, beside a complete
commit list. Two rounds of reading ``committedViaWeb`` each decided some other
closure wrongly, so this module stops inferring from that payload and reads
the one record that says HOW the branch moved: the repository activity feed
(``GET /repos/{repo}/activity``), which logs every update of the default
branch's ref with the commit it moved to and an ``activity_type`` --
``pr_merge`` / ``merge_queue_merge`` when GitHub merged, ``push`` /
``force_push`` when somebody pushed.

Three answers, and the third is not folded into either of the others:

* the ref update that put the merge commit on the branch is a merge GitHub
  performed -- accounted for (``None``);
* it is a push, force-push or any other update -- a reason naming it;
* no update to that commit is in the readable history -- a reason saying the
  mechanism is UNOBSERVED. A merge commit that arrived inside a multi-commit
  push is never the ``after`` of any update, and history the feed no longer
  holds is not history that was a merge, so neither is guessed as clean.

A response this module cannot read raises ``AuditError`` (exit 2), the same
line the rest of the audit draws between "cannot tell" and a finding.

The feed is paged newest-first and read ONCE per repository and branch per
process, extended only as far back as the oldest closure asked about, so an
audit over N trackers costs the pages its oldest closure needs rather than N
separate walks of the same history.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import parse_qs, quote, urlparse

import deferral_tracker_probe as _probe
from deferral_audit_fields import AuditError

#: The ref updates GitHub itself performs when it merges a pull request.
MERGE_ACTIVITY_TYPES = frozenset({"pr_merge", "merge_queue_merge"})
ACTIVITY_PAGE_SIZE = 100
#: A refusal backstop, not a window: 20,000 ref updates is far beyond the
#: history of any repository this audit runs on.
_MAX_ACTIVITY_PAGES = 200
#: The feed and the ClosedEvent are stamped by different systems; an update a
#: few seconds AFTER the close instant is still the one that caused it.
_CLOSE_SKEW = timedelta(minutes=5)
#: How far before the close the causing update may lie. A merged pull request
#: closes its issue within seconds, so a day of older history read with no
#: match means there is none to find.
_UPDATE_LEAD = timedelta(days=1)
_INSTANT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@dataclass
class _History:
    """The part of one branch's activity feed read so far, newest first."""

    entries: list[tuple[str, str, datetime]] = field(default_factory=list)
    cursor: str | None = None
    exhausted: bool = False
    pages: int = 0


_HISTORIES: dict[tuple[str, str], _History] = {}


def reset_ref_history() -> None:
    """Forget every feed read so far (a test boundary; one audit is one process)."""

    _HISTORIES.clear()


def merge_ref_update_gap(
    repo: str, number: int, branch: str, oid: str, closed_at: str
) -> str | None:
    """Why the ref history does not show GitHub merging ``oid``; ``None`` if it does."""

    history = _HISTORIES.setdefault((repo, branch), _History())
    close = _instant(repo, number, "the ClosedEvent createdAt", closed_at)
    while True:
        arrival = _arrival(history, oid, close)
        if arrival is not None:
            return _verdict(branch, oid, arrival)
        if history.exhausted or _read_past(history, close):
            return (
                f"the {branch} branch's ref history holds no update to {oid[:12]} "
                f"at or before the close, so whether GitHub's merge put it there "
                f"is UNOBSERVED -- and this probe does not guess"
            )
        if history.pages >= _MAX_ACTIVITY_PAGES:
            return (
                f"the {branch} branch's ref history is longer than the "
                f"{_MAX_ACTIVITY_PAGES} pages this probe reads, so how {oid[:12]} "
                f"reached it is UNOBSERVED -- and this probe does not guess"
            )
        _read_next_page(repo, number, branch, history)


def _arrival(history: _History, oid: str, close: datetime) -> str | None:
    """The type of the newest update to ``oid`` no later than the close."""

    for after, activity_type, stamp in history.entries:
        if after == oid and stamp <= close + _CLOSE_SKEW:
            return activity_type
    return None


def _read_past(history: _History, close: datetime) -> bool:
    """Whether the read history already reaches back beyond any causing update."""

    return bool(history.entries) and history.entries[-1][2] < close - _UPDATE_LEAD


def _verdict(branch: str, oid: str, activity_type: str) -> str | None:
    if activity_type in MERGE_ACTIVITY_TYPES:
        return None
    return (
        f"the {branch} branch's ref history shows {oid[:12]} arrived by a "
        f"{activity_type!r} update, not a merge GitHub performed -- a direct "
        f"push, whatever the pull request's merged flag says"
    )


def _refuse(repo: str, number: int, what: str) -> AuditError:
    return AuditError(
        f"{repo}#{number}: the ref-history probe (`gh api repos/{repo}/activity`) "
        f"returned a response this script cannot read, so whether GitHub merged "
        f"the closing pull request is unknown: {what}"
    )


def _read_next_page(repo: str, number: int, branch: str, history: _History) -> None:
    path = (
        f"repos/{repo}/activity?ref={quote(f'refs/heads/{branch}', safe='')}"
        f"&per_page={ACTIVITY_PAGE_SIZE}"
    )
    if history.cursor is not None:
        path += f"&after={quote(history.cursor, safe='')}"
    head, body = _split_response(repo, number, _probe._gh(["api", "-i", path]))
    history.entries.extend(_decode_entries(repo, number, body))
    history.cursor = _next_cursor(repo, number, head)
    history.exhausted = history.cursor is None
    history.pages += 1


def _split_response(repo: str, number: int, raw: str) -> tuple[str, str]:
    """``gh api -i`` output as (headers, body); the cursor lives in the headers."""

    head, separator, body = raw.replace("\r\n", "\n").partition("\n\n")
    if not separator:
        raise _refuse(repo, number, "no blank line separates the headers from the body")
    return head, body


def _next_cursor(repo: str, number: int, head: str) -> str | None:
    """The ``after`` cursor of the ``rel="next"`` link, or ``None`` on the last page."""

    for line in head.split("\n"):
        name, _, value = line.partition(":")
        if name.strip().lower() != "link":
            continue
        for part in value.split(","):
            target, _, rel = part.partition(";")
            if 'rel="next"' not in rel:
                continue
            cursor = parse_qs(urlparse(target.strip().strip("<>")).query).get("after")
            if not cursor or not cursor[0]:
                raise _refuse(repo, number, f"the next link {target.strip()!r} carries no cursor")
            return cursor[0]
    return None


def _decode_entries(repo: str, number: int, body: str) -> list[tuple[str, str, datetime]]:
    try:
        items = json.loads(body)
    except ValueError as exc:
        raise _refuse(repo, number, f"the body is not JSON: {exc}") from exc
    if not isinstance(items, list):
        raise _refuse(repo, number, f"the body is {type(items).__name__}, expected a list")
    entries: list[tuple[str, str, datetime]] = []
    for item in items:
        if not isinstance(item, dict):
            raise _refuse(repo, number, f"an activity entry is {item!r}, expected an object")
        after, kind, stamp = item.get("after"), item.get("activity_type"), item.get("timestamp")
        if not isinstance(after, str) or not after or not isinstance(kind, str) or not kind:
            raise _refuse(repo, number, f"an activity entry has after={after!r}, activity_type={kind!r}")
        entries.append((after, kind, _instant(repo, number, "an activity timestamp", stamp)))
    return entries


def _instant(repo: str, number: int, what: str, value: object) -> datetime:
    """A canonical UTC instant, or a refusal: these values are COMPARED."""

    if isinstance(value, str):
        try:
            parsed = datetime.strptime(value, _INSTANT_FORMAT)
        except ValueError:
            pass
        else:
            if parsed.strftime(_INSTANT_FORMAT) == value:
                return parsed
    raise _refuse(repo, number, f"{what} is {value!r}, not a {_INSTANT_FORMAT} instant")
