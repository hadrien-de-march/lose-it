"""The conflict notice a PR carries while it conflicts with its base: its marker and its text.

Ported from a consumer's reference implementation (programme qtp-reference-2026-12, row b4a). One comment per PR,
edited in place, never re-posted (``conflict_notify.py`` writes it; the board's conflict row, plan row b4b, reads it).
The marker is JSON inside an HTML comment on the comment's first line, so both sides read the same facts: the head it
was written for, since when the head conflicts, the conflicting files, the owner and the room member told, and whether
the room post for this head is done (``posted``, ``pending``, or ``off`` when the repository declares no room).

A notice is READ under any ``<!-- <name>-conflict-notify {...} -->`` marker of the same JSON shape (row b4b), and always
WRITTEN under hstack's own: a consumer that ran its own notifier first (the reference consumer's marker names that
consumer) keeps its notice on each conflicting PR, which the next edit rewrites under hstack's marker, instead of
getting a second notice beside it.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Final
from zoneinfo import ZoneInfo

MARKER_PREFIX: Final = "<!-- hstack-conflict-notify "
#: The opening of every marker a notice is read under: hstack's own, or a consumer's legacy ``<name>-conflict-notify``.
MARKER_OPENING: Final = "<!-- (?:[a-z0-9]+-)?conflict-notify "
_OPENING_RE: Final = re.compile(rf"\A{MARKER_OPENING}")
_MARKER_RE: Final = re.compile(rf"\A{MARKER_OPENING}(\{{.*?\}}) -->", re.DOTALL)
CONFLICTING: Final = "conflicting"
RESOLVED: Final = "resolved"
ROOM_POSTED: Final = "posted"
ROOM_PENDING: Final = "pending"
ROOM_OFF: Final = "off"
NO_RUNS: Final = "no CI, quality or Agent Review runs until resolved"
#: Ends the basis of a conflict that only GitHub sees; the notice and the room post then ask for the merge alone.
MOVED: Final = "; git follows the moved files, GitHub does not: this merge needs no edits by hand"
#: The room's readability lint refuses a line over 200 characters; a post line is cut below it.
ROOM_LINE_LIMIT: Final = 190
_FIELDS: Final = ("state", "head", "base", "since", "since_basis", "owner", "member", "room", "resolved_at")


@dataclass(frozen=True)
class Notice:
    """The facts one notice states; ``state`` is CONFLICTING or RESOLVED."""

    state: str
    head: str
    base: str
    since: str
    since_basis: str
    files: tuple[str, ...]
    owner: str
    member: str
    room: str
    resolved_at: str = ""


def local(instant: str, tz: str) -> str:
    """``2026-12-07T13:05:00+00:00`` in ``Europe/Paris`` -> ``2026-12-07 14:05 Paris`` (the zone's last part)."""
    label = tz.rsplit("/", 1)[-1].replace("_", " ")
    return datetime.fromisoformat(instant).astimezone(ZoneInfo(tz)).strftime(f"%Y-%m-%d %H:%M {label}")


def age_text(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    return f"{minutes // 60} h {minutes % 60:02d}" if minutes >= 60 else f"{minutes} min"


def marker(notice: Notice) -> str:
    # ``>`` escaped so no file name can close the HTML comment early; still valid JSON.
    payload = json.dumps({**asdict(notice), "files": list(notice.files), "v": 1}, sort_keys=True)
    payload = payload.replace(">", "\\u003e")
    return f"{MARKER_PREFIX}{payload} -->"


def is_notice(body: str) -> bool:
    """The body opens with a conflict-notice marker, hstack's or a legacy one (it may still fail to parse)."""
    return _OPENING_RE.match(body) is not None


def parse(body: str) -> Notice | None:
    """The notice a comment body carries, or None when the body is not a conflict notice.

    A body that starts with the marker but does not parse raises ``ValueError``: a corrupt notice is named, never
    silently treated as absent (which would post a second notice beside it).
    """
    if not is_notice(body):
        return None
    hit = _MARKER_RE.match(body)
    if not hit:
        raise ValueError(f"conflict notice marker is unterminated: {body[:120]!r}")
    raw = json.loads(hit[1])
    if not isinstance(raw, dict) or raw.get("v") != 1:
        raise ValueError(f"conflict notice marker has an unknown version: {hit[1][:120]!r}")
    files = raw.get("files")
    if not isinstance(files, list):
        raise ValueError(f"conflict notice marker has no file list: {hit[1][:120]!r}")
    fields = {key: str(raw.get(key, "")) for key in _FIELDS}
    return Notice(files=tuple(str(name) for name in files), **fields)


_ROOM_TEXT: Final = {
    ROOM_PENDING: " **Room delivery pending: the notifier retries while it is still pending.**",
    ROOM_POSTED: " (room notification delivered)",
    ROOM_OFF: " (no room declared: nobody was messaged)",
}
FOOTER: Final = "_Merge janitor conflict notifier: this comment is edited in place, once per head._"


def render(notice: Notice, tz: str) -> str:
    """The whole comment body: the marker line, then the text a reader acts on."""
    if notice.state == RESOLVED:
        return (f"{marker(notice)}\n**Merge conflict with `{notice.base}` resolved** at "
                f"{local(notice.resolved_at, tz)} "
                f"(head `{notice.head[:8]}` conflicted since {local(notice.since, tz)}). The PR is mergeable again."
                f"\n\n{FOOTER}")
    files = "\n".join(f"- `{name}`" for name in notice.files) or "- (git named no file)"
    room = _ROOM_TEXT.get(notice.room, "")
    read, repair = f"`git merge-tree` of this head with `origin/{notice.base}`", "fix these files"
    if notice.since_basis.endswith(MOVED):
        read, repair = "moved on one side, edited on the other", "no file needs an edit by hand"
    return (f"{marker(notice)}\n**Merge conflict with `{notice.base}`: {NO_RUNS}.**\n\n"
            f"GitHub runs no `pull_request` workflow on a conflicting PR, so head `{notice.head[:8]}` gets no CI, "
            "no `quality` and no Agent Review verdict. A missing review here is this conflict, not a review stall.\n\n"
            f"- **Conflicting since:** {local(notice.since, tz)} ({notice.since_basis})\n"
            f"- **Owner:** {notice.owner} (room member `{notice.member}`){room}\n"
            f"- **Conflicting files** ({read}):\n{files}\n\n"
            f"Resolve: in the owner's worktree, merge `origin/{notice.base}` into the branch, {repair}, "
            f"push once.\n\n{FOOTER}")


def _cut(line: str) -> str:
    return line if len(line) <= ROOM_LINE_LIMIT else line[:ROOM_LINE_LIMIT - 3] + "..."


def room_text(notice: Notice, pr: int, url: str, now: datetime, tz: str) -> str:
    """The room post to the owner's member: a headline plus four short lines, each under the room's line limit; a fifth
    says so when the merge alone is enough."""
    age = age_text((now - datetime.fromisoformat(notice.since)).total_seconds())
    more = f" and {len(notice.files) - 5} more" if len(notice.files) > 5 else ""
    shown = ", ".join(notice.files[:5]) + more
    enough = notice.since_basis.endswith(MOVED)
    remedy = (f"Merging {notice.base} into the branch is enough: no file needs an edit by hand",) if enough else ()
    lines = (f"@{notice.member} PR #{pr} conflicts with {notice.base}: {NO_RUNS}",
             f"Since {local(notice.since, tz)} ({age})", *remedy, f"Files: {shown or '(git named no file)'}",
             f"Owner: {notice.owner}", url)
    return "\n".join(_cut(line) for line in lines)
