#!/usr/bin/env python3
"""Claim-or-yield: ask before taking an idle-looking PR over.

Detecting an owner (``pr_ownership_signals``) is only half the problem: a PR
whose holder has walked away is then blocked forever, because every later
session reads "someone owns this" and stands down. ``nudge_body`` posts a
dated claim-or-yield comment on the PR; the rest of this module reads that
comment back, plus everything on GitHub that could mean "the holder is still
here" — a reply, a moved head, a force-push landing back on the recorded
head. ``pr_ownership_verdict`` combines these with the worktree-write probe
in ``pr_ownership_walk`` into one takeover decision.

The record lives in the PR thread rather than on disk, deliberately: it must
be visible to the holder, survive this session, and be readable by a session
on another machine.
"""

from __future__ import annotations

import datetime
import json
import re
import sys
import time
from typing import Any

from pr_ownership_signals import OwnershipError, current_repo, gh, parse_iso

#: The marker a nudge leaves in the PR thread. Parsed back by
#: ``latest_nudge``, so it is a CONTRACT, not decoration: keep the three
#: fields and their spelling.
NUDGE_MARKER = "pr-ownership-nudge:"

#: The heading every nudge this tool posts opens with. Part of the CONTRACT
#: that separates a real nudge from a comment quoting one.
_NUDGE_HEADING = "## OWNERSHIP: claim-or-yield"

#: The marker's ONE legal shape. Positional, and `by` consumes the rest of the
#: line so free-text identity can never introduce a key.
_MARKER_RE = re.compile(
    NUDGE_MARKER
    + r"\s+pr=(?P<pr>\d+)"
    + r"\s+deadline=(?P<deadline>\S+)"
    + r"\s+head=(?P<head>[0-9a-fA-F]+)"
    + r"\s+by=(?P<by>.*)$"
)

#: Default grace between the nudge and the earliest takeover.
DEFAULT_NUDGE_MINUTES = 45

#: Timeline events that mean "somebody pushed". Only the FORCE-push kind is
#: listed: an ordinary push MOVES the head, and `head_moved` already sees it.
_FORCE_PUSH_EVENTS = frozenset({"head_ref_force_pushed"})


def nudge_body(pr_number: int, deadline: str, head: str, who: str) -> str:
    """The comment a nudge posts. The marker line is machine-read.

    ``head`` is recorded because commit DATES cannot detect a force-push to
    an older commit: the head moves while every ``committedDate`` stays
    before the nudge.
    """
    return (
        "## OWNERSHIP: claim-or-yield\n\n"
        f"**{NUDGE_MARKER} pr={pr_number} deadline={deadline} "
        f"head={head} by={who}**\n\n"
        "`pr-ownership.py` says this PR's branch is checked out in a "
        "worktree, so somebody may be mid-task on it. Rather than either "
        "clobbering your work or leaving the PR blocked indefinitely, this is "
        "an explicit ask.\n\n"
        "- **Still driving it?** Reply here, or just push, and the asker stays "
        "off it.\n"
        f"- **Nothing by {deadline}** — no push, no write in the worktree, no "
        "reply — and it may be taken over and driven to merge.\n\n"
        "A live holder always wins; this only exists so an ABANDONED PR stops "
        "reading as an owned one."
    )


def _nudge_line(body: str) -> str | None:
    """The marker line IF this comment is a nudge, else None.

    "Contains the marker" is not "is a nudge": a holder replying while
    QUOTING the nudge must not be read as a NEW nudge inheriting the OLD
    deadline, and must still count as a reply. A real nudge is one this tool
    posted: it opens with the heading and its marker line is not quoted.
    """
    if not body.lstrip().startswith(_NUDGE_HEADING):
        return None
    for line in body.splitlines():
        if NUDGE_MARKER in line and not line.lstrip().startswith(">"):
            return line
    return None


def _refuse_unusable_markers(
    pr_number: int,
    found: dict[str, str] | None,
    unusable: list[tuple[str, str, str]],
) -> None:
    """Refuse when a marker we cannot ACT ON is the latest word on the PR.

    A marker we cannot act on is not a nudge, but it is not nothing either.
    Each entry carries the REASON it is unusable — one does not parse, the
    other parses and names a DIFFERENT PR.
    """
    if not unusable:
        return
    newest_bad = max(unusable, key=lambda item: item[0])
    if found is None:
        raise OwnershipError(
            f"PR #{pr_number} carries {len(unusable)} {NUDGE_MARKER} line(s) "
            f"this tool cannot act on and NO valid nudge: {newest_bad[1]!r} "
            f"({newest_bad[2]}). A marker that cannot be read strictly is not "
            "read loosely — post a real one with `--nudge`."
        )
    # `>=`, not `>`: GitHub timestamps are SECOND-resolution, so a holder
    # answering immediately lands on the SAME second as the nudge.
    if newest_bad[0] >= (found.get("posted_at") or ""):
        raise OwnershipError(
            f"PR #{pr_number} carries a {NUDGE_MARKER} line at or NEWER than "
            f"the valid nudge which this tool cannot act on: "
            f"{newest_bad[1]!r} (at {newest_bad[0]}, {newest_bad[2]}). "
            "Somebody said something here and it is not actionable — "
            "refusing rather than stepping past it."
        )


def _read_marker_comment(
    comment: dict[str, str], pr_number: int
) -> tuple[dict[str, str] | None, tuple[str, str, str] | None]:
    """Classify ONE comment: a nudge for THIS PR, an unusable marker, or neither.

    Returns `(nudge_fields, unusable_entry)` with at most one side populated.
    """
    line = _nudge_line(comment.get("body", ""))
    if line is None:
        return None, None
    created = comment.get("createdAt", "")
    # STRICT and positional, `by` consumes the remainder — a key cannot be
    # introduced by anything downstream of it (e.g. via `--by`).
    matched = _MARKER_RE.search(line.replace("*", ""))
    if matched is None:
        return None, (created, line.strip(), "does not match the marker contract")
    fields = matched.groupdict()
    # The marker names the PR it was written FOR. Two PRs can share one head
    # SHA, so `head=` alone does not identify the PR.
    if int(fields["pr"]) != pr_number:
        return None, (created, line.strip(), f"names PR #{fields['pr']}, not #{pr_number}")
    fields["posted_at"] = created
    return fields, None


def latest_nudge(
    pr_number: int, repo: str, comments: list[dict[str, str]] | None = None
) -> dict[str, str] | None:
    """The most recent nudge marker in the thread, or None."""
    thread = _thread(pr_number, repo, "comments") if comments is None else comments
    found: dict[str, str] | None = None
    unusable: list[tuple[str, str, str]] = []
    for comment in thread:
        fields, bad = _read_marker_comment(comment, pr_number)
        if bad is not None:
            unusable.append(bad)
        elif fields is not None:
            found = fields  # later comments win
    _refuse_unusable_markers(pr_number, found, unusable)
    return found


def _thread(pr_number: int, repo: str, field: str) -> list[dict[str, str]]:
    """One `gh pr view --json <field>` list. Fails loud via :func:`gh`."""
    args = ["pr", "view", str(pr_number), "--json", field]
    if repo:
        args += ["--repo", repo]
    return json.loads(gh(args)).get(field, [])


def thread_comments(pr_number: int, repo: str) -> list[dict[str, str]]:
    return _thread(pr_number, repo, "comments")


def reply_since(
    pr_number: int, repo: str, posted: float, comments: list[dict[str, str]]
) -> str | None:
    """A reply — from ANYONE — is a live human or agent in the thread."""
    for comment in comments:
        created = comment.get("createdAt", "")
        if not created or _nudge_line(comment.get("body", "")) is not None:
            continue
        if parse_iso(created) >= posted:
            return (
                f"somebody replied on PR #{pr_number} at {created}, after the "
                "nudge. That is an answer; settle it with them."
            )
    return None


def head_moved(pr_number: int, repo: str, recorded: str) -> str | None:
    """Has the PR head moved since the nudge? The loudest 'still mine'.

    Compares the HEAD SHA, not commit dates: a force-push onto an older
    commit moves the head while every ``committedDate`` stays before the
    nudge.
    """
    args = ["pr", "view", str(pr_number), "--json", "headRefOid"]
    if repo:
        args += ["--repo", repo]
    current = json.loads(gh(args)).get("headRefOid", "")
    if not current:
        return (
            f"PR #{pr_number} reports no head SHA, so whether it moved since "
            "the nudge is UNKNOWN. Unknown is not free."
        )
    if current != recorded:
        return (
            f"PR #{pr_number}'s head moved {recorded[:9]} -> {current[:9]} "
            "since the nudge. The holder is working; stay off it."
        )
    return None


def _unresolvable_repo(pr_number: int, why: str) -> str:
    return (
        f"PR #{pr_number} was checked without --repo and this checkout's own "
        f"`owner/name` could not be resolved ({why}), so the force-push probe "
        "could not run. Whether the holder pushed is UNKNOWN, and unknown is "
        "not free — fix the above, or pass --repo."
    )


def force_pushed_since(pr_number: int, repo: str, posted: float) -> str | None:
    """A push that ENDED where it started is still a push.

    ``head_moved`` compares the head to the recorded SHA, which cannot see a
    holder pushing commit B and then force-pushing A back — the two SHAs are
    equal, but the holder was demonstrably at the keyboard. The timeline
    carries the EVENT, with a server timestamp, which survives the head
    returning to where it was.
    """
    resolved, why = (repo, "") if repo else current_repo()
    if resolved is None:
        return _unresolvable_repo(pr_number, why)
    try:
        pages = json.loads(
            gh(["api", "--paginate", "--slurp", f"repos/{resolved}/issues/{pr_number}/timeline"])
        )
    except OwnershipError as exc:
        return (
            f"cannot read PR #{pr_number}'s timeline ({exc}), so whether the "
            "holder force-pushed since the nudge is UNKNOWN. Unknown is not free."
        )
    created, unreadable = _newest_force_push(pages, posted)
    if unreadable is not None:
        return (
            f"PR #{pr_number}'s timeline came back readable but INCOMPLETE "
            f"({unreadable}), so whether the holder force-pushed since the "
            "nudge is UNKNOWN. Unknown is not free."
        )
    if created is None:
        return None
    return (
        f"PR #{pr_number} was FORCE-PUSHED at {created}, after the nudge, "
        "landing back on the recorded head. The head looks unchanged and the "
        "holder is working; stay off it."
    )


def _newest_force_push(pages: list[Any], posted: float) -> tuple[str | None, str | None]:
    """`(timestamp, None)`, `(None, None)` for no push, or `(None, why)`.

    A partial-but-successful timeline is the dangerous case: a page that is
    not a list, an event that is not a dict, or a recognised force-push event
    carrying no `created_at` must all read UNKNOWN, never "no push".
    """
    for page in pages:
        if not isinstance(page, list):
            return None, f"a timeline page is {type(page).__name__}, not a list"
        for event in page:
            if not isinstance(event, dict):
                return None, f"a timeline event is {type(event).__name__}, not an object"
            if event.get("event") not in _FORCE_PUSH_EVENTS:
                continue
            created = event.get("created_at", "")
            if not created:
                return None, "a force-push event carries no created_at"
            if parse_iso(created) >= posted:
                return str(created), None
    return None, None


def post_nudge(pr_number: int, repo: str, minutes: int, by: str) -> tuple[str, str]:
    """Post a nudge comment; return (deadline, head) it recorded.

    ``by`` is validated at the SOURCE (never containing ``=``/newline) so
    identity text can never forge a marker field downstream.
    """
    if "=" in by or "\n" in by:
        raise OwnershipError(
            f"--by {by!r} contains '=' or a newline. The marker is a single "
            "line of key=value fields, so identity text that looks like a "
            "field is refused at the source as well as parsed strictly at "
            "the sink."
        )
    head_args = ["pr", "view", str(pr_number), "--json", "headRefOid"]
    if repo:
        head_args += ["--repo", repo]
    head = json.loads(gh(head_args)).get("headRefOid", "")
    if not head:
        raise OwnershipError(
            f"PR #{pr_number} reports no head SHA; refusing to post a nudge "
            "that could never detect a force-push."
        )
    deadline = datetime.datetime.fromtimestamp(
        time.time() + minutes * 60, tz=datetime.UTC
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    who = by or "an unnamed session"
    gh_args = ["pr", "comment", str(pr_number), "--body", nudge_body(pr_number, deadline, head, who)]
    if repo:
        gh_args += ["--repo", repo]
    gh(gh_args)
    print(f"pr-ownership: nudged PR #{pr_number} — the holder has until {deadline} ({minutes}m).", file=sys.stderr)
    return deadline, head
