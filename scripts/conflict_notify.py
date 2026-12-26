#!/usr/bin/env python3
"""Make a PR's merge conflict visible: one PR comment per head, one room post to its owner. Zero AI.

Ported from a consumer's reference implementation (programme loseit-reference-2026-12, row b4a). GitHub runs no
``pull_request`` workflow on a PR that conflicts with its base, so a conflicting PR gets no CI, no ``quality`` and no
Agent Review, and its owner reads the silence as a review stall; there, three PRs sat conflicting 2-3 h in one day.

One run (a merge-janitor tick step from plan row b4b, or by hand with ``--dry-run``), in the janitor's clone:
  * lists every open PR with GitHub's mergeability (``conflict_notify_gh``); an UNKNOWN one is re-read once and,
    still UNKNOWN, left alone this run: never called conflicting;
  * for a CONFLICTING PR whose conflict is older than ``conflict_notify.min_age_minutes`` (15): the conflicting files
    and since when (``conflict_notify_git``), the owner and room member (``conflict_notify_owner``), then the notice
    comment (``conflict_notice``): created once, edited in place when its facts change, never re-posted; the room post
    goes once per head;
  * a MERGEABLE PR gets its conflicting notice, if any, edited to resolved; one with none is marked ``clear`` in the
    index, so its comments are read once, not every tick.
The comment is written (``pending``) before the room post, and a delivered room post is recorded in the index at once
(``room_head``): a later comment failure never re-sends it. The index (``--state``) otherwise only saves GitHub reads:
a lost index re-reads the PR's comments, so it can never cause a second notice. The room is the first
``check_platform.room_listeners`` entry (the programme-stall ping's own poster, ``programme_ping.room_poster``);
a repository that declares none still gets the comments, marked room ``off``. Every failure (GitHub, git, owner, room,
a timed-out subprocess) is named and exits 1 after the other PRs; a failed room post stays ``pending`` for next run.
A post the hub itself refuses for good (HTTP 4xx: a member or room that does not exist) is a wrong setting: it stays
``pending`` too and is reported once per run with the settings to correct, but it is not a failed run.
A call the gh quota floor refuses ends the sweep instead, exit 75 (deferred), and no run reads GitHub again before the
reset that refusal names (kept beside the index): every later PR and tick would only add refused calls. A run inside
that wait exits 75 too: its notices are still owed.
Exit 2: the settings, the room config or the janitor account are wrong, and nothing was written.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parent))

import conflict_notice as cn  # noqa: E402
import conflict_notify_config as ncfg  # noqa: E402
import conflict_notify_git as cgit  # noqa: E402
import conflict_notify_owner as cown  # noqa: E402
from conflict_notify_gh import (  # noqa: E402
    PR,
    GhCall,
    GhError,
    GhRefused,
    find_notice,
    open_prs,
    write_comment,
)

EXIT_CONFIG: Final = 2
#: Only a spent GitHub bucket stopped the run: a deferral. The merge janitor's tick reads it as one.
EXIT_DEFERRED: Final = 75
Room = Callable[[str, str], None]
Index = dict[str, dict[str, object]]


class RoomError(RuntimeError):
    """The room did not take a post; its cause is in the message."""


class RoomRefused(RoomError):
    """The hub refused a post for good (a wrong member, room or token): only a corrected setting delivers it."""


@dataclass
class Deps:
    """Everything a run touches outside this process, injectable for tests."""

    repo: str
    login: str  # the janitor's GitHub account: the notifier writes as no other
    gh: GhCall
    room: Room | None  # None: the repository declares no room; comments only, marked room ``off``
    conflict: Callable[[int, str, str, tuple[str, str] | None], cgit.Conflict]
    owner: Callable[[int], cown.Owner]
    prepare: Callable[[list[PR]], None]
    tz: str = ncfg.DEFAULT_TIMEZONE
    now: datetime = field(default_factory=lambda: datetime.now(UTC))
    sleep: Callable[[float], None] = time.sleep


# What one PR's handling, or the batch fetch, may raise: caught there and named, so the other PRs still run.
FETCH_FAILURES: Final = (cgit.GitUnreadableError, OSError, subprocess.SubprocessError)
PR_FAILURES: Final = (GhError, cown.OwnerError, ValueError, KeyError, *FETCH_FAILURES)


def digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


@dataclass
class Pass:
    deps: Deps
    index: Index
    min_age: timedelta
    dry_run: bool = False
    state: Path | None = None
    login: str = ""
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    refused: dict[str, list[str]] = field(default_factory=dict)  # the hub's refusal -> the PRs whose post it holds
    deferred: str = ""  # the refusal that ended the run, when a spent GitHub bucket was its cause

    def save(self) -> None:
        """Persist the index now (never in a dry run): a receipt must outlive a later failure in the run."""
        if self.state is not None and not self.dry_run:
            save_index(self.state, self.index)


def _delivered(run: Pass, pr: PR, previous: cn.Notice | None) -> bool:
    """This head's room post is done: its notice's head and room say so, or the receipt does."""
    if previous is not None and (previous.head, previous.room) == (pr.head, cn.ROOM_POSTED):
        return True
    return (run.index.get(str(pr.number)) or {}).get("room_head") == pr.head


def _room(run: Pass, notice: cn.Notice, pr: PR) -> cn.Notice:
    """The notice with its room state: a delivery is receipted at once, a failure kept pending and named."""
    if run.deps.room is None:
        return replace(notice, room=cn.ROOM_OFF)
    try:
        run.deps.room(notice.member, cn.room_text(notice, pr.number, pr.url, run.deps.now, run.deps.tz))
    except RoomRefused as exc:  # said once per pass by _report; the notice stays pending and is retried
        run.refused.setdefault(str(exc), []).append(f"#{pr.number} (to @{notice.member})")
        return replace(notice, room=cn.ROOM_PENDING)
    except (RoomError, OSError, subprocess.SubprocessError) as exc:  # named below and exit 1, never swallowed
        run.errors.append(f"PR #{pr.number}: room post to {notice.member} failed: {exc}")
        return replace(notice, room=cn.ROOM_PENDING)
    run.index.setdefault(str(pr.number), {})["room_head"] = pr.head
    run.save()
    run.lines.append(f"PR #{pr.number}: room post to @{notice.member}")
    return notice


def _write(run: Pass, pr: PR, comment_id: int | None, body: str) -> int:
    written = write_comment(run.deps.gh, run.deps.repo, pr.number, comment_id, body)
    run.lines.append(f"PR #{pr.number}: notice {'edited' if comment_id else 'posted'} (comment {written}, "
                     f"head {pr.head[:8]})")
    return written


def _publish(run: Pass, pr: PR, notice: cn.Notice, existing: tuple[int, cn.Notice, str] | None) -> tuple[int, str]:
    """(comment id, body written): the comment first, then the room post once per head, then its outcome."""
    comment_id, current = (existing[0], existing[2]) if existing else (None, None)
    if run.deps.room is not None and not _delivered(run, pr, existing[1] if existing else None):
        # THIS head's pending notice is written (posted or edited) before the room post; a failed write raises.
        pending = cn.render(replace(notice, room=cn.ROOM_PENDING), run.deps.tz)
        if current != pending:
            comment_id, current = _write(run, pr, comment_id, pending), pending
        notice = _room(run, notice, pr)
    body = cn.render(notice, run.deps.tz)
    if body != current or comment_id is None:
        comment_id = _write(run, pr, comment_id, body)
    return comment_id, body


def _known(entry: dict[str, object] | None, pr: PR) -> tuple[str, str] | None:
    """The cached (since, basis), only for this head AND this base: a retarget is a new conflict with a new onset."""
    if entry and entry.get("head") == pr.head and entry.get("base") == pr.base and "since" in entry:
        return str(entry["since"]), str(entry["basis"])
    return None


def _dry(run: Pass, pr: PR, notice: cn.Notice, existing: tuple[int, cn.Notice, str] | None) -> None:
    """Predict what ``_publish`` would do, with the same room decision, without writing or mutating anything."""
    delivered = _delivered(run, pr, existing[1] if existing else None)
    if existing and (run.deps.room is None or delivered) and existing[2] == cn.render(notice, run.deps.tz):
        run.lines.append(f"PR #{pr.number}: DRY RUN notice current for head {pr.head[:8]}")
        return
    line = f"PR #{pr.number}: DRY RUN would {'edit' if existing else 'post'} the notice"
    if run.deps.room is None:
        line += "; room off"
    elif delivered:
        line += "; room post already delivered for this head"
    else:
        line += f" and tell @{notice.member}:\n" + cn.room_text(notice, pr.number, pr.url, run.deps.now, run.deps.tz)
    run.lines.append(line)


def notify(run: Pass, pr: PR) -> None:
    entry = run.index.get(str(pr.number))
    found = run.deps.conflict(pr.number, pr.base, pr.head, _known(entry, pr))
    age = run.deps.now - datetime.fromisoformat(found.since)
    if age < run.min_age:
        young = cn.age_text(age.total_seconds())
        run.lines.append(f"PR #{pr.number}: conflicting {young}, under {run.min_age}; not yet")
        return
    owner = run.deps.owner(pr.number)
    room = cn.ROOM_POSTED if run.deps.room is not None else cn.ROOM_OFF
    notice = cn.Notice(cn.CONFLICTING, pr.head, pr.base, found.since, found.basis, found.files, owner.text,
                       owner.member, room)
    if entry and entry.get("sha") == digest(cn.render(notice, run.deps.tz)):
        run.lines.append(f"PR #{pr.number}: notice current for head {pr.head[:8]}")
        return
    existing = find_notice(run.deps.gh, run.deps.repo, pr.number, run.login)
    if run.dry_run:
        _dry(run, pr, notice, existing)
        return
    run.index[str(pr.number)] = {k: v for k, v in (entry or {}).items() if k != "clear"}
    run.save()  # no longer ``clear`` before any write: a crash past here still gets the notice resolved
    comment_id, body = _publish(run, pr, notice, existing)
    receipt = str(run.index[str(pr.number)].get("room_head", ""))
    run.index[str(pr.number)] = {"id": comment_id, "sha": digest(body), "head": pr.head, "since": found.since,
                                 "basis": found.basis, "base": pr.base, "room_head": receipt}


def resolve(run: Pass, pr: PR) -> None:
    existing = find_notice(run.deps.gh, run.deps.repo, pr.number, run.login)
    if existing and existing[1].state == cn.CONFLICTING:
        if run.dry_run:
            run.lines.append(f"PR #{pr.number}: DRY RUN would edit the notice to resolved")
            return
        done = replace(existing[1], state=cn.RESOLVED, resolved_at=run.deps.now.isoformat())
        write_comment(run.deps.gh, run.deps.repo, pr.number, existing[0], cn.render(done, run.deps.tz))
        run.lines.append(f"PR #{pr.number}: notice edited to resolved")
    run.index[str(pr.number)] = {"clear": True}  # read once: a new notice clears this mark before it is written


def _grade(run: Pass, pr: PR, fetched: bool) -> None:
    if pr.mergeable == "CONFLICTING" and not fetched:
        run.lines.append(f"PR #{pr.number}: conflicting, but the fetch failed; not graded this run")
    elif pr.mergeable == "CONFLICTING":
        notify(run, pr)
    elif pr.mergeable == "MERGEABLE" and not (run.index.get(str(pr.number)) or {}).get("clear"):
        resolve(run, pr)
    elif pr.mergeable not in ("MERGEABLE", "CONFLICTING"):
        run.lines.append(f"PR #{pr.number}: mergeability {pr.mergeable!r} still computing; not graded this run")


def _stop(run: Pass, why: str, refused: GhRefused) -> None:
    """End the run at a refused call: a spent bucket defers it, a quota nobody could read fails it."""
    if refused.spent:
        run.deferred = why
    else:
        run.errors.append(why)
    _hold(run, refused.reset)


def sweep(run: Pass, prs: list[PR], *, fetched: bool = True) -> None:
    """Every open PR, up to the first call the quota floor refuses.

    ``fetched`` False: the conflicting refs are stale, so no conflicting PR is graded.
    """
    for gone in sorted(set(run.index) - {str(p.number) for p in prs}):
        run.index.pop(gone)
        run.lines.append(f"PR #{gone}: no longer open; dropped from the index")
    for done, pr in enumerate(prs, start=1):
        try:
            _grade(run, pr, fetched)
        except GhRefused as exc:
            _stop(run, f"PR #{pr.number}: {exc}; stopped, {len(prs) - done} more PR(s) not read", exc)
            return
        except PR_FAILURES as exc:
            run.errors.append(f"PR #{pr.number}: {type(exc).__name__}: {exc}")


def load_index(path: Path) -> Index:
    if not path.exists():
        return {}
    raw: object = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: the notice index is not a JSON object; delete it to rebuild from the PR comments")
    return raw


def save_index(path: Path, index: Index) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(index, indent=1, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def hold_path(state: Path) -> Path:
    """Beside the index: until when the quota floor refuses this notifier's calls."""
    return state.with_suffix(".quota.json")


def _hold(run: Pass, reset: datetime | None) -> None:
    """Keep the refusal's reset for the next runs; a refusal that names none, or a dry run, keeps nothing."""
    if reset is not None and run.state is not None and not run.dry_run:
        save_index(hold_path(run.state), {"quota": {"reset": reset.isoformat()}})


def held_until(state: Path, now: datetime) -> datetime | None:
    """The reset a refused run kept, while it is still ahead."""
    kept = load_index(hold_path(state)).get("quota")
    reset = datetime.fromisoformat(str(kept["reset"])) if kept else None
    return reset if reset is not None and now < reset else None


def _report(run: Pass, conflicting: int, total: int) -> int:
    print(f"conflict-notify: {conflicting} conflicting of {total} open PRs at {run.deps.now.isoformat()}")
    for line in run.lines:
        print(f"conflict-notify: {line}")
    for refusal, held in run.refused.items():  # a wrong setting, not a broken step: named, never exit 1
        print(f"conflict-notify: REFUSED room post for PR {', '.join(held)}: {refusal}", file=sys.stderr)
    return _exit(run)


def _exit(run: Pass) -> int:
    """What went wrong, on stderr, and the exit it means."""
    for error in run.errors:
        print(f"conflict-notify: ERROR {error}", file=sys.stderr)
    if run.deferred:
        print(f"conflict-notify: DEFERRED {run.deferred}", file=sys.stderr)
    return 1 if run.errors else EXIT_DEFERRED if run.deferred else 0


def execute(deps: Deps, state: Path, min_age: timedelta, *, dry_run: bool = False) -> int:
    held = held_until(state, deps.now)
    if held is not None:
        print(f"conflict-notify: the gh quota floor refused an earlier run; nothing read before its reset at "
              f"{held.isoformat()} (delete {hold_path(state)} to run now)")
        return EXIT_DEFERRED
    run = Pass(deps, load_index(state), min_age, dry_run, state)
    try:
        run.login, prs = open_prs(deps.gh, deps.repo, deps.sleep)
    except GhRefused as exc:
        _stop(run, f"the open PRs were not listed: {exc}", exc)
        return _exit(run)
    if run.login != deps.login:
        print(f"conflict-notify: ERROR gh runs as {run.login!r}, not the janitor account {deps.login!r} "
              "(repo.github_login) whose notices the board reads; nothing written", file=sys.stderr)
        return EXIT_CONFIG
    conflicting = [p for p in prs if p.mergeable == "CONFLICTING"]
    fetched = True
    try:
        deps.prepare(conflicting)
    except FETCH_FAILURES as exc:
        run.errors.append(f"fetching the conflicting heads and bases failed: {type(exc).__name__}: {exc}")
        fetched = False
    sweep(run, prs, fetched=fetched)
    run.save()
    return _report(run, len(conflicting), len(prs))


if __name__ == "__main__":
    from conflict_notify_cli import main

    sys.exit(main())
