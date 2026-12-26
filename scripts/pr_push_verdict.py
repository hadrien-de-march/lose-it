"""What a recorded push says of the session that asks: its own push, another session's, or nothing.

``pr_push_record`` finds the newest record of a head; the reading of it is here, with every reason in words.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pr_push_config import SESSION_ENV as _SESSION_ENV
from pr_push_config import SOCKET_ENV as _SOCKET_ENV
from pr_push_identity import CLAUDE_SESSION_ENV as _CLAUDE_SESSION_ENV
from pr_push_identity import Signer, ran_at
from pr_push_store import recorded_at as _recorded_at

#: A record older than this cannot claim OWN. Same 6h as the
#: ``pr-writer-lease`` TTL: past it, the session that pushed is no longer
#: presumed to exist, so its push must not keep a PR out of the takeover rule.
RECORD_TTL_SECONDS: Final = 6 * 60 * 60

OWN: Final = "OWN"
FOREIGN: Final = "FOREIGN"
UNKNOWN: Final = "UNKNOWN"


@dataclass(frozen=True)
class Attribution:
    """The verdict, plus why — the reason is not decoration.

    A caller must be able to tell "no record exists" from "a record exists and
    it is someone else's": both mean *do not assume you own this*, but only the
    second one is EVIDENCE of a peer, and reporting the first as though it were
    the second is how a session invents an owner nobody has seen.
    """

    state: str
    reason: str
    session_id: str | None = None
    recorded_at: float | None = None

    @property
    def clock_measures_foreign_activity(self) -> bool:
        """Is the branch's last-commit age evidence about SOMEONE ELSE?

        True for FOREIGN and UNKNOWN (the safe reading), False for OWN — where
        the clock is this session's own echo and says nothing about a peer.
        """
        return self.state != OWN


def unknown(
    reason: str, session: str | None = None, stamped: float | None = None
) -> Attribution:
    """UNKNOWN, with the safe-reading sentence appended in ONE place."""
    return Attribution(
        state=UNKNOWN,
        reason=f"{reason} Reading as FOREIGN, which is the safe direction.",
        session_id=session,
        recorded_at=stamped,
    )


def unidentifiable_reason() -> str:
    """No name of this process is set."""
    return (
        f"this session cannot name itself ({_SESSION_ENV}, {_SOCKET_ENV} and "
        f"{_CLAUDE_SESSION_ENV} are all unset/empty), so it cannot recognise its "
        "own push — but no record says a peer pushed."
    )


def unconfigured_reason(repo: str, branch: str) -> str:
    """No push of this repository is ever recorded."""
    return (
        "`pr_push.record_dir` is not configured in .hstack.yaml, so no "
        f"push of {repo}@{branch} could ever have been recorded. The record "
        "is ABSENT, not evidence of a peer."
    )


def absent_reason(repo: str, branch: str, head: str, target: Path) -> str:
    """No record of this head."""
    return (
        f"no push of {repo}@{branch} at {head or '(no head sha)'} is "
        f"recorded in {target}. The record is ABSENT (a fresh session, a "
        "push made outside pr-push.sh, or a head this session never pushed), "
        "not evidence of a peer."
    )


def verdict_for(
    entry: dict[str, object],
    me: Signer,
    moment: float,
    ttl_seconds: float,
    subject: str,
) -> Attribution:
    """OWN or FOREIGN for the newest matching entry — or UNKNOWN if stale."""
    claude = entry.get("claude_session")
    if me.identity is None and not claude:
        return unknown(unidentifiable_reason())  # the record holds no name of the one kind this process has
    stamped = _recorded_at(entry)
    who = str(entry["session_id"])
    age = moment - stamped
    if claude and claude == me.claude_session:
        return _own(subject, who, age, stamped)  # the session that asks is the one that pushed, however long ago
    if age > ttl_seconds:
        return unknown(
            f"the newest recorded push of {subject} is {int(age // 60)}m old, "
            f"past the {int(ttl_seconds // 60)}m record TTL, so it no longer "
            "proves a live owner either way.",
            session=who,
            stamped=stamped,
        )
    if who == me.identity and (not (claude and me.claude_session) or ran_at(who, stamped)):
        return _own(subject, who, age, stamped)
    return _foreign(subject, who, me.name, age, stamped)


def _own(subject: str, who: str, age: float, stamped: float) -> Attribution:
    return Attribution(
        state=OWN,
        reason=(
            f"{subject} was pushed by THIS session ({who}) "
            f"{int(age // 60)}m ago. The branch's last-commit age is your own "
            "echo: it is NOT evidence that another session is attending this "
            "PR, and it does not make the PR someone else's. This PR is "
            "already yours — act on it."
        ),
        session_id=who,
        recorded_at=stamped,
    )


def _foreign(
    subject: str, who: str, me: str, age: float, stamped: float
) -> Attribution:
    return Attribution(
        state=FOREIGN,
        reason=(
            f"{subject} was pushed by session {who}, not this one ({me}), "
            f"{int(age // 60)}m ago. The 1h idleness clock is meaningful "
            "here — apply the takeover rule."
        ),
        session_id=who,
        recorded_at=stamped,
    )
