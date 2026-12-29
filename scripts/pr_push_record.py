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
             A record may also hold the pusher's Claude session id
             (``claude_session``), which a restart keeps: that id is OWN at any
             age. The old name is OWN too, but between two different ids only
             for a process that already ran then, since the system uses a number
             again. See ``pr_push_identity``.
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
from pathlib import Path

# The sibling modules — config resolution, what a push DID, and validated
# reads — live beside this one and are imported, not re-derived: see each
# one's docstring for the HIGHs that came from re-implementing its logic here.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from pr_push_config import (  # noqa: E402
    RECORD_FILE_NAME as _RECORD_FILE_NAME,
)
from pr_push_config import (
    SESSION_ENV as _SESSION_ENV,
)
from pr_push_config import (
    SOCKET_ENV as _SOCKET_ENV,
)
from pr_push_config import (
    ConfigUnavailableError,
    configured_record_dir,
)
from pr_push_evidence import (  # noqa: E402
    read_snapshot,
    remote_branch_sha,
    resolve_pushed_refs,
)
from pr_push_identity import CLAUDE_SESSION_ENV as _CLAUDE_SESSION_ENV  # noqa: E402
from pr_push_identity import Signer, signer
from pr_push_store import (  # noqa: E402
    SHA_RE as _SHA_RE,
)
from pr_push_store import (
    matching_entries as _matching_entries,
)
from pr_push_store import (
    read_entries as _read_entries,
)
from pr_push_store import (
    recorded_at as _recorded_at,
)
from pr_push_verdict import (  # noqa: E402
    FOREIGN as FOREIGN,
)
from pr_push_verdict import (
    OWN as OWN,
)
from pr_push_verdict import (
    RECORD_TTL_SECONDS as RECORD_TTL_SECONDS,
)
from pr_push_verdict import (
    UNKNOWN as UNKNOWN,
)
from pr_push_verdict import (
    Attribution as Attribution,
)
from pr_push_verdict import (
    absent_reason,
    unconfigured_reason,
    unidentifiable_reason,
    unknown,
    verdict_for,
)


class PushRecordError(RuntimeError):
    """Raised when a record cannot be WRITTEN. Never raised by a read."""


class UnattributableSessionError(PushRecordError):
    """The push itself is not in question -- only WHO to credit it to.

    Raised instead of the plain ``PushRecordError`` specifically when
    ``signer()`` returns ``None``, so a caller (the CLI, on behalf of
    ``pr-push.sh``) can tell "this session cannot be identified" apart from
    every other write failure. The distinction matters because by the time
    this is raised, ``git push`` has ALREADY SUCCEEDED: a codex daemon or
    any other caller that never set ``HSTACK_SESSION_ID`` and is no Claude
    session must not have a successful push reported back to it as
    a script failure -- the record is still correctly
    refused, only the EXIT CODE differs.
    """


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
        f"cannot identify this session ({_SESSION_ENV}, {_SOCKET_ENV} and "
        f"{_CLAUDE_SESSION_ENV} unset or empty), so a push to {repo}@{branch} "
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
    worktree: Path | None = None,
) -> dict[str, object]:
    """Append one push to the record. Called BY THE PUSH, never by a reader.

    ``path=None`` resolves ``pr_push.record_dir``; a caller reaching this
    function unconfigured is a caller bug (the CLI checks first and no-ops
    instead), so that case is refused loudly rather than silently swallowed.

    ``worktree`` is the checkout the push was made from, kept as its physical
    path: the board reads there what a change cost. It says nothing about whose
    push it was, and no attribution reads it.
    """
    repo, branch, sha = _validated_push_fields(repo, branch, sha)
    target = _resolved_record_path(path, env, start)
    if target is None:
        raise _unconfigured_record_error()
    who: Signer | None = signer(env)
    if who is None:
        raise _unattributable_error(repo, branch)
    entry: dict[str, object] = {"repo": repo, "branch": branch, "sha": sha, "session_id": who.name,
                                "recorded_at": time.time() if now is None else now}
    if who.claude_session is not None:
        entry["claude_session"] = who.claude_session
    if worktree is not None:
        entry["worktree"] = str(worktree.resolve())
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
            repo=ref.repo, branch=ref.branch, sha=ref.sha, path=path, env=env, now=now, worktree=repo_root
        )
        for ref in pushed
    ]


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
        return unknown(f"{exc}. This is an UNREADABLE record, not evidence of a peer.")
    moment = time.time() if now is None else now
    me = signer(env)
    if me is None:
        return unknown(unidentifiable_reason())
    if target is None:
        return unknown(unconfigured_reason(repo, branch))
    entries, failure = _read_entries(target)
    if failure is not None:
        return unknown(f"{failure}. This is an UNREADABLE record, not evidence of a peer.")
    head = head_sha.strip()
    matches = _matching_entries(entries, repo, branch, head) if _SHA_RE.match(head) else []
    if not matches:
        return unknown(absent_reason(repo, branch, head, target))
    return verdict_for(max(matches, key=_recorded_at), me, moment, ttl_seconds, f"{repo}@{branch} at {head}")


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    # Imported HERE, not at module scope: `pr_push_cli` imports this module for
    # the write and read entry points, so a top-level import would be circular.
    from pr_push_cli import main

    raise SystemExit(main())
