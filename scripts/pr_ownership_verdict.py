#!/usr/bin/env python3
"""May this PR be taken over? Two independent verdicts, both fail-closed.

``direct_takeover_verdict`` is the literal reading of CLAUDE.md's PR Merge
Discipline Rule 7: a branch is takeable the instant its last commit AND its
checked-out worktree (if any) are BOTH older than the configured threshold
(default one hour) — no asking first. It is a pure function of two ages, so
it is exactly as testable as the rule is precise.

``takeover_verdict`` is the richer claim-or-yield workflow ported from the
donor QTP `pr-ownership.py`: post a dated nudge, then require every signal —
a reply, a moved head, a force-push, a worktree write — to stay quiet past
the deadline before sanctioning a takeover. It exists because the direct
clock alone reads a session's own recent activity as "idle" the moment an
hour passes with no NEW commit, even while someone is actively iterating in
an editor with nothing yet pushed; asking first is strictly safer when there
is time to ask.

Both refuse to answer the OWN case: attribution ("this session's own last
push") always wins over either clock, because the clock is that session's
own echo (CLAUDE.md, "the clock measures FOREIGN activity ONLY").
"""

from __future__ import annotations

from pr_ownership_nudge import (
    NUDGE_MARKER,
    force_pushed_since,
    head_moved,
    latest_nudge,
    reply_since,
    thread_comments,
)
from pr_ownership_signals import Worktree, parse_iso
from pr_ownership_walk import local_blind_spot, worktree_touch_since

#: CLAUDE.md Rule 7: "the 1h clock is measured... BOTH must exceed 1h".
DEFAULT_IDLE_TAKEOVER_SECONDS = 60 * 60

#: A worktree touched within this window has a plausibly-live editor in it.
#: Used by `pr_ownership_signals.describe` for the human-readable report, and
#: as the fallback worktree-age threshold for the direct clock.
LIVE_MTIME_SECONDS = 90 * 60


def direct_takeover_verdict(
    commit_age_seconds: float,
    worktree_age_seconds: float | None,
    *,
    threshold_seconds: float = DEFAULT_IDLE_TAKEOVER_SECONDS,
) -> tuple[bool, str]:
    """CLAUDE.md Rule 7, literally: BOTH ages must exceed the threshold.

    ``worktree_age_seconds`` is ``None`` when no local worktree holds the
    branch — Rule 7 reads that as "nothing to check on the worktree side",
    not as an automatic pass: the commit-date reading alone still gates.
    """
    if commit_age_seconds <= threshold_seconds:
        return False, (
            f"the branch's last commit is {int(commit_age_seconds // 60)}m "
            f"old, under the {int(threshold_seconds // 60)}m idle-takeover "
            "threshold. The commit-date signal alone is enough to refuse."
        )
    if worktree_age_seconds is not None and worktree_age_seconds <= threshold_seconds:
        return False, (
            f"the worktree was written {int(worktree_age_seconds // 60)}m "
            f"ago, under the {int(threshold_seconds // 60)}m threshold, even "
            "though the last commit is old enough. BOTH signals must clear "
            "the threshold before a takeover is sanctioned."
        )
    return True, (
        f"the last commit is {int(commit_age_seconds // 60)}m old"
        + (
            f" and the worktree was last written {int(worktree_age_seconds // 60)}m ago"
            if worktree_age_seconds is not None
            else " and no local worktree holds the branch"
        )
        + f" — both clear the {int(threshold_seconds // 60)}m threshold."
    )


def _refuse_graceless_nudge(pr_number: int, nudge: dict[str, str], deadline: float) -> str | None:
    """Refuse a nudge whose deadline is not AFTER the moment it was posted."""
    posted_at = nudge.get("posted_at") or ""
    if not posted_at or deadline > parse_iso(posted_at):
        return None
    return (
        f"the nudge on PR #{pr_number} carries deadline {nudge['deadline']}, "
        f"which is not AFTER its posting time {posted_at} — it granted no "
        "grace period at all. Post a real one with `--nudge`."
    )


def _nudge_clock(pr_number: int, nudge: dict[str, str] | None, now: float) -> float | str:
    """The nudge's posting time, or the REASON there is nothing to act on."""
    if nudge is None:
        return (
            f"no {NUDGE_MARKER} comment on PR #{pr_number}. Ask first: "
            f"`pr-ownership.py {pr_number} --nudge`. Taking over an owned PR "
            "without asking is the thing this mode exists to replace."
        )
    deadline = parse_iso(nudge["deadline"])
    ungraced = _refuse_graceless_nudge(pr_number, nudge, deadline)
    if ungraced is not None:
        return ungraced
    if now < deadline:
        return (
            f"the nudge on PR #{pr_number} runs until {nudge['deadline']} "
            f"({int((deadline - now) // 60)}m left). Wait it out."
        )
    posted_raw = nudge.get("posted_at") or ""
    if not posted_raw:
        return (
            f"the nudge on PR #{pr_number} carries no posting time, so "
            "'since the nudge' cannot be evaluated. Re-nudge rather than "
            "reading past it."
        )
    return parse_iso(posted_raw)


def _recorded_head(pr_number: int, nudge: dict[str, str] | None) -> str:
    """"head:<sha>" when the nudge recorded one, else the refusal reason."""
    recorded = nudge.get("head", "") if nudge else ""
    if not recorded:
        return (
            f"the nudge on PR #{pr_number} predates head recording, so a "
            "force-push onto an older commit could have moved the head "
            "invisibly. Re-nudge (`--nudge`) rather than reading past it."
        )
    return f"head:{recorded}"


def _first_live_signal(
    pr_number: int,
    repo: str,
    recorded_head: str,
    holders: list[Worktree],
    posted: float,
    now: float,
    accept_remote_blindspot: bool,
    comments: list[dict[str, str]],
) -> str | None:
    """The first probe that says the holder is alive, or None if all are quiet.

    ORDER IS DELIBERATE: the two REMOTE probes run first because they work
    across machines and are cheapest to be certain about; the blind-spot
    check then guards the local probe.
    """
    for probe in (
        lambda: reply_since(pr_number, repo, posted, comments),
        lambda: head_moved(pr_number, repo, recorded_head),
        lambda: force_pushed_since(pr_number, repo, posted),
        lambda: local_blind_spot(holders, accept_remote_blindspot),
        lambda: worktree_touch_since(holders, posted, now),
    ):
        signal = probe()
        if signal is not None:
            return signal
    return None


def takeover_verdict(
    pr_number: int,
    repo: str,
    holders: list[Worktree],
    now: float,
    *,
    accept_remote_blindspot: bool = False,
) -> tuple[bool, str]:
    """May this PR be taken over via the claim-or-yield workflow?

    Refused unless EVERY probe is quiet. Each answers a different way the
    holder could still be alive, and any single one of them wins.
    """
    comments = thread_comments(pr_number, repo)
    nudge = latest_nudge(pr_number, repo, comments)
    clock = _nudge_clock(pr_number, nudge, now)
    if isinstance(clock, str):
        return False, clock
    posted = clock

    recorded_head = _recorded_head(pr_number, nudge)
    if not recorded_head.startswith("head:"):
        return False, recorded_head
    recorded_head = recorded_head[5:]

    signal = _first_live_signal(
        pr_number, repo, recorded_head, holders, posted, now, accept_remote_blindspot, comments
    )
    if signal is not None:
        return False, signal

    assert nudge is not None  # narrowed by `_nudge_clock` returning a float above
    return True, (
        f"the nudge on PR #{pr_number} expired at {nudge['deadline']} with no "
        "reply, no push and no worktree write since. Taking it over is "
        "sanctioned — say so on the PR before you start."
    )
