#!/usr/bin/env python3
"""Which pushes to a branch were MINE? The record `pr-ownership.py` reads.

CLAUDE.md's PR Merge Discipline "Anti-Treadmill Harness" (Rule 7) reads a
branch's last commit date and calls the PR attended if it is younger than an
hour. That reading CANNOT SAY WHOSE COMMIT IT WAS: every agent in this fleet
commits as the same operator identity (``repo.github``'s owner), so neither
the author nor the committer field separates one session's own subagent from
a peer's.

Measured on a fleet PR (QTP #8704, 2026-09-09): a session's own subagent
pushed to the branch, the idleness reading came back ``8m``, and the PR was
reported as "owned by a live session" and therefore not takeable. It was the
session's own work reflected back at it — which makes a session refuse to
act on a PR it already owns, and hides a runaway loop from itself (that PR
reached TEN review rounds, each of the session's own pushes resetting the
clock).

Author identity cannot settle it, so the record comes from THE PUSH PATH:
``pr-push.sh`` hands ``git push --porcelain`` output and a pre-push ref
snapshot to :func:`record_push_result`, so an entry exists ONLY for a ref the
push actually MOVED, in the repository git actually pushed to. This module
never writes on the READ path — a record written by its own reader proves
nothing about who pushed. What a push DID is read in ``pr_push_evidence``;
what a stored entry is allowed to CLAIM is enforced in ``pr_push_store``.

The mechanism is OPT-IN per consumer: ``pr_push.record_dir`` in
``.hstack.yaml`` (``None`` — the default — means no push records are kept,
same shape as ``scratch.ramdisk_mb = 0``). A consumer that never sets it gets
an ordinary ``git push`` with nothing recorded; one that does gets the
attribution contract below. Every failure to record is NAMED, never
swallowed silently — but never turned into a script failure either: by the
time any of them can fire, ``git push`` (in ``pr-push.sh``) has already
succeeded, so an unconfigured consumer, an unidentifiable session, and an
unreadable ``.hstack.yaml`` all print a WARNING and exit 0, the same
direction as an unrecorded push reading UNKNOWN rather than FOREIGN later.

Three states, and only three:

``OWN``      the branch's current head SHA is recorded as this session's push.
             The idleness clock says nothing about a peer; the PR is already
             yours.
``FOREIGN``  a record exists and names a different session (or the head SHA is
             not one this session pushed). The clock is meaningful — apply the
             1h rule.
``UNKNOWN``  no record, an unreadable or MALFORMED record, one past the TTL, an
             unidentifiable session, or a consumer that has not configured
             ``pr_push.record_dir``. FAIL TOWARD THE SAFE READING: treat as
             FOREIGN, and say the record is ABSENT rather than implying it is
             foreign by evidence.
"""

from __future__ import annotations

import json
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

# The sibling modules — config resolution, what a push DID, and validated
# reads — live beside this one and are imported, not re-derived: see each
# one's docstring for the HIGHs that came from re-implementing its logic here.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pr_push_config import (  # noqa: E402
    RECORD_FILE_NAME as _RECORD_FILE_NAME,
    SESSION_ENV as _SESSION_ENV,
    SOCKET_ENV as _SOCKET_ENV,
    ConfigUnavailableError,
    configured_record_dir,
    session_id,
)
from pr_push_evidence import (  # noqa: E402
    read_snapshot,
    remote_branch_sha,
    resolve_pushed_refs,
)
from pr_push_store import (  # noqa: E402
    SHA_RE as _SHA_RE,
    matching_entries as _matching_entries,
    read_entries as _read_entries,
    recorded_at as _recorded_at,
)

#: A record older than this cannot claim OWN. Same 6h as the
#: ``pr-writer-lease`` TTL: past it, the session that pushed is no longer
#: presumed to exist, so its push must not keep a PR out of the takeover rule.
RECORD_TTL_SECONDS: Final = 6 * 60 * 60

OWN: Final = "OWN"
FOREIGN: Final = "FOREIGN"
UNKNOWN: Final = "UNKNOWN"


class PushRecordError(RuntimeError):
    """Raised when a record cannot be WRITTEN. Never raised by a read."""


class UnattributableSessionError(PushRecordError):
    """The push itself is not in question -- only WHO to credit it to.

    Raised instead of the plain ``PushRecordError`` specifically when
    ``session_id()`` returns ``None``, so a caller (the CLI, on behalf of
    ``pr-push.sh``) can tell "this session cannot be identified" apart from
    every other write failure. The distinction matters because by the time
    this is raised, ``git push`` has ALREADY SUCCEEDED: a codex daemon or
    any other caller that never set ``HSTACK_SESSION_ID`` and has no Claude
    messaging socket must not have a successful push reported back to it as
    a script failure (agent-review MEDIUM) -- the record is still correctly
    refused, only the EXIT CODE differs.
    """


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


def _resolved_record_path(
    path: Path | None, env: dict[str, str] | None, start: Path | None
) -> Path | None:
    if path is not None:
        return path
    record_dir = configured_record_dir(env, start)
    return record_dir / _RECORD_FILE_NAME if record_dir is not None else None


def _validated_push_fields(repo: str, branch: str, sha: str) -> tuple[str, str, str]:
    """The three keys, or a loud refusal naming the one that is unusable."""
    for name, value in (("repo", repo), ("branch", branch), ("sha", sha)):
        if not value.strip():
            raise PushRecordError(
                f"refusing to record a push with an empty {name}: "
                f"repo={repo!r} branch={branch!r} sha={sha!r}. An entry that "
                "cannot be matched back to a branch is worse than none — it "
                "looks like a record while proving nothing."
            )
    if not _SHA_RE.match(sha.strip()):
        raise PushRecordError(
            f"refusing to record sha={sha!r} for {repo}@{branch}: not a FULL "
            "40-character hex object name. Object names are compared exactly, "
            "so an abbreviation could only ever mis-match — or, compared by "
            "prefix, claim every head that starts with it."
        )
    return repo.strip(), branch.strip(), sha.strip()


def _unconfigured_record_error() -> PushRecordError:
    return PushRecordError(
        "refusing to record a push: `pr_push.record_dir` is not "
        "configured in .hstack.yaml and no HSTACK_PR_PUSH_RECORD_DIR "
        "override is set. Configure the knob to opt in, or call this "
        "only after checking `configured_record_dir()`."
    )


def _unattributable_error(repo: str, branch: str) -> UnattributableSessionError:
    return UnattributableSessionError(
        f"cannot identify this session ({_SESSION_ENV} unset and "
        f"{_SOCKET_ENV} unset or empty), so a push to {repo}@{branch} "
        f"cannot be attributed. Set {_SESSION_ENV} to a stable per-session "
        "value. Refusing to write an unattributable record: it would read "
        "as a PEER's push forever."
    )


def record_push(
    *,
    repo: str,
    branch: str,
    sha: str,
    path: Path | None = None,
    env: dict[str, str] | None = None,
    now: float | None = None,
    start: Path | None = None,
) -> dict[str, object]:
    """Append one push to the record. Called BY THE PUSH, never by a reader.

    ``path=None`` resolves ``pr_push.record_dir``; a caller reaching this
    function unconfigured is a caller bug (the CLI checks first and no-ops
    instead), so that case is refused loudly rather than silently swallowed.
    """
    repo, branch, sha = _validated_push_fields(repo, branch, sha)
    target = _resolved_record_path(path, env, start)
    if target is None:
        raise _unconfigured_record_error()
    who = session_id(env)
    if who is None:
        raise _unattributable_error(repo, branch)
    entry: dict[str, object] = {
        "repo": repo,
        "branch": branch,
        "sha": sha,
        "session_id": who,
        "recorded_at": time.time() if now is None else now,
    }
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def record_push_result(
    *,
    porcelain: str,
    refs_before: str,
    repo_root: Path,
    path: Path | None = None,
    env: dict[str, str] | None = None,
    now: float | None = None,
    remote_reader: Callable[[str, str], str | None] | None = None,
) -> list[dict[str, object]]:
    """Record every branch a push PROVABLY updated. Possibly none.

    Three readings must agree — git's own porcelain report, the pre-push ref
    snapshot, and what the destination now HOLDS — and nothing about the
    command line is consulted at all. That is what retired dry-run detection:
    three review rounds could not enumerate every spelling git accepts
    (``-n``, ``-vn``, ``--dry``, ``--push-option -- -n``), and none of them
    matter, because a dry run leaves the remote where it was and so cannot
    match. See ``pr_push_evidence``.
    """
    read = remote_reader or (
        lambda url, branch: remote_branch_sha(url, branch, repo_root=repo_root)
    )
    pushed = resolve_pushed_refs(
        porcelain, snapshot=read_snapshot(refs_before), remote_reader=read
    )
    return [
        record_push(
            repo=ref.repo, branch=ref.branch, sha=ref.sha, path=path, env=env, now=now
        )
        for ref in pushed
    ]


def _unknown(
    reason: str, session: str | None = None, stamped: float | None = None
) -> Attribution:
    """UNKNOWN, with the safe-reading sentence appended in ONE place."""
    return Attribution(
        state=UNKNOWN,
        reason=f"{reason} Reading as FOREIGN, which is the safe direction.",
        session_id=session,
        recorded_at=stamped,
    )


def _unidentifiable_reason() -> str:
    return (
        f"this session cannot name itself ({_SESSION_ENV} and "
        f"{_SOCKET_ENV} are both unset/empty), so it cannot recognise its "
        "own push — but no record says a peer pushed."
    )


def _unconfigured_reason(repo: str, branch: str) -> str:
    return (
        "`pr_push.record_dir` is not configured in .hstack.yaml, so no "
        f"push of {repo}@{branch} could ever have been recorded. The record "
        "is ABSENT, not evidence of a peer."
    )


def _absent_reason(repo: str, branch: str, head: str, target: Path) -> str:
    return (
        f"no push of {repo}@{branch} at {head or '(no head sha)'} is "
        f"recorded in {target}. The record is ABSENT (a fresh session, a "
        "push made outside pr-push.sh, or a head this session never pushed), "
        "not evidence of a peer."
    )


def attribute(
    *,
    repo: str,
    branch: str,
    head_sha: str,
    path: Path | None = None,
    env: dict[str, str] | None = None,
    now: float | None = None,
    ttl_seconds: float = RECORD_TTL_SECONDS,
    start: Path | None = None,
) -> Attribution:
    """OWN / FOREIGN / UNKNOWN for the branch's CURRENT head SHA.

    Never raises: an unreadable, absent or malformed record is a verdict
    (UNKNOWN with the cause named), not an exception, because the caller's
    whole question is "may I act", and a crash answers it with silence. This
    INCLUDES a config-resolution failure (`hstack` not importable in this
    interpreter, or a malformed `.hstack.yaml`) — `pr-ownership.py` (the
    reader this feeds) relies on that contract exactly as much as it relies
    on an unreadable record file being UNKNOWN rather than a crash.
    """
    try:
        target = _resolved_record_path(path, env, start)
    except ConfigUnavailableError as exc:
        return _unknown(f"{exc}. This is an UNREADABLE record, not evidence of a peer.")
    moment = time.time() if now is None else now
    me = session_id(env)
    if me is None:
        return _unknown(_unidentifiable_reason())
    if target is None:
        return _unknown(_unconfigured_reason(repo, branch))
    entries, failure = _read_entries(target)
    if failure is not None:
        return _unknown(f"{failure}. This is an UNREADABLE record, not evidence of a peer.")
    head = head_sha.strip()
    matches = _matching_entries(entries, repo, branch, head) if _SHA_RE.match(head) else []
    if not matches:
        return _unknown(_absent_reason(repo, branch, head, target))
    return _verdict_for(max(matches, key=_recorded_at), me, moment, ttl_seconds, f"{repo}@{branch} at {head}")


def _verdict_for(
    entry: dict[str, object],
    me: str,
    moment: float,
    ttl_seconds: float,
    subject: str,
) -> Attribution:
    """OWN or FOREIGN for the newest matching entry — or UNKNOWN if stale."""
    stamped = _recorded_at(entry)
    who = str(entry["session_id"])
    age = moment - stamped
    if age > ttl_seconds:
        return _unknown(
            f"the newest recorded push of {subject} is {int(age // 60)}m old, "
            f"past the {int(ttl_seconds // 60)}m record TTL, so it no longer "
            "proves a live owner either way.",
            session=who,
            stamped=stamped,
        )
    if who == me:
        return _own(subject, who, age, stamped)
    return _foreign(subject, who, me, age, stamped)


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


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    # Imported HERE, not at module scope: `pr_push_cli` imports this module for
    # the write and read entry points, so a top-level import would be circular.
    from pr_push_cli import main

    raise SystemExit(main())
