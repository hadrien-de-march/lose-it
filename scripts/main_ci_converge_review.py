#!/usr/bin/env python3
"""The REVIEW/ACK contract over the outcome ledger — the token half.

Split out of ``scripts/main_ci_converge_outcomes.py`` on the 400-line file cap
(agent-review MEDIUM, #7650): that module owns the raw append-only ledger
(``record_outcome``, ``outstanding``, the primitives every writer/reader
shares); this one owns the READER-FACING contract built on top of it — a
single locked read that answers both "what do I show?" and "is any of it a
PROVEN red?", and the token an ``ack`` must quote back to prove it is
answering the SAME review it displayed.

ONE READ, ONE ANSWER (agent-review HIGH, #7650). Displaying the outstanding
set and classifying it as verified-RED used to be two SEPARATE reads. A red
outcome landing between them was displayed but not classified, so ``report``
returned the generic "unconverged" code instead of the RED one and
a merge wrapper gating on it merely WARNED past a proven-broken main instead of
blocking the next untested waiver merge. Both answers now come from a single
locked read (:func:`review_outstanding`), so no outcome can be in one and not
the other.

ACK IS A CLAIM ABOUT WHAT YOU SAW, AND IT CARRIES A TOKEN (same HIGH).
:func:`review_outstanding` stamps the id set it just displayed with a fresh
token and returns it; :func:`acknowledge` requires that token and REFUSES if
the stored snapshot no longer matches. So if a second reader reviewed a
different set between your ``report`` and your ``ack``, your token is stale
and you are told to re-read — where the previous design would have silently
acked outcomes you never saw.

AN OUTCOME IS RE-CHECKED AGAINST LATER EVIDENCE (operator ruling 2026-09-03).
An ack was the ONLY way an outcome ever stopped being outstanding, so
"unacknowledged" was read as "currently red" forever: measured 2026-09-03, an
entry from 2026-09-01T21:42:43Z still blocked every waiver merge although a
later COMPLETED full run covering all 24 SHAs it named had since concluded.
So every review now asks ``scripts/main_ci_converge_supersede.py`` whether a
later completed run has SPOKEN for each entry, and applies the answer under
the SAME lock and in ONE atomic rewrite: superseded-by-success is
auto-acknowledged; superseded-by-failure acknowledges the stale entry and
appends a ``superseded_red`` naming the CURRENT red SHA, so the block persists
without describing SHAs a run has already spoken past. ``report``/``ensure``
apply it; :func:`peek_outstanding` — what ``status`` reads — only SAYS what
would happen, because it must not write.
"""

from __future__ import annotations

import dataclasses
import json
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from main_ci_converge_outcomes import (  # noqa: E402 — same bootstrap
    _sha_names,
    describe_outcome,
    now_iso,
    outcome_lock,
    read_outcome_lines,
)
from main_ci_converge_resolve import (  # noqa: E402 — same bootstrap
    resolve_supersessions,
)
from main_ci_converge_supersede import (  # noqa: E402 — same bootstrap
    SUPERSEDED_RED,
    SupersedeProbe,
    Supersession,
)
from main_ci_lock import write_lines_atomically  # noqa: E402 — sys.path bootstrap
from main_ci_slot import log  # noqa: E402 — same bootstrap


def _reported_snapshot_path(path: Path) -> Path:
    """Sidecar naming the ids the last ``report`` (or ``ensure``) actually SHOWED."""
    return path.with_name(path.name + ".reported_ids.json")


def _write_reported_snapshot(
    path: Path, entries: Sequence[dict[str, object]]
) -> str:
    """Record exactly which outstanding ids were just displayed, and to WHOM.

    Returns a fresh TOKEN naming this particular review. ``acknowledge``
    requires it, which is what makes "ack outcomes you never saw"
    inexpressible rather than merely unlikely: a second reader reviewing a
    different set overwrites this snapshot with a DIFFERENT token, so the
    first reader's ack no longer matches and is refused instead of silently
    clearing somebody else's set (agent-review HIGH, #7650).

    The token is per-REVIEW, not per-entry: what an operator is claiming when
    they ack is "I read that report", and the report is the unit they saw.
    """
    token = uuid.uuid4().hex
    ids = [str(e["id"]) for e in entries if "id" in e]
    snapshot = _reported_snapshot_path(path)
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    write_lines_atomically(
        snapshot, [json.dumps({"token": token, "ids": ids}, sort_keys=True)]
    )
    return token


def _read_reported_snapshot(path: Path) -> tuple[str, set[str]] | None:
    """The token and ids from the last snapshot, or ``None`` when there is none.

    ``None`` means ONLY "absent": nobody has reviewed anything yet. A snapshot
    that exists but cannot be read, parsed, or has the wrong shape raises
    :class:`StaleReview` naming the file and the cause — reporting it as
    "absent" sent the operator to re-run ``report`` without saying that the
    file itself is broken (review MEDIUM on #2305). Either way ``acknowledge``
    acks nothing.
    """
    snapshot = _reported_snapshot_path(path)
    if not snapshot.exists():
        return None
    try:
        payload: object = json.loads(snapshot.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StaleReview(f"the review snapshot {snapshot} is unreadable ({exc}); nothing was acknowledged. "
                          "Fix or remove it, then re-run 'bash scripts/main-ci-batch-converge.sh report'.") from exc
    token = payload.get("token") if isinstance(payload, dict) else None
    ids = payload.get("ids") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not isinstance(ids, list):
        raise StaleReview(f"the review snapshot {snapshot} holds {payload!r}, not a {{token, ids}} review; "
                          "nothing was acknowledged. Re-run 'bash scripts/main-ci-batch-converge.sh report'.")
    return token, {str(i) for i in ids}


class StaleReview(RuntimeError):
    """The ack quoted a token that is not the snapshot's current one.

    Raised rather than returning a count, because "acked 0" and "refused to
    ack" are different facts and an operator acting on the first would think
    the ledger was already clear.
    """


def _require_matching_review(path: Path, token: str) -> set[str]:
    """The reviewed id set for *token*, or raise :class:`StaleReview`.

    Split out of :func:`acknowledge` (code-size cap, #7650 MEDIUM): this half
    is the VALIDATION — no snapshot, or a snapshot naming a DIFFERENT token,
    both mean the caller is not looking at the review it thinks it is.
    """
    snapshot = _read_reported_snapshot(path)
    if snapshot is None:
        raise StaleReview(
            f"no review snapshot beside {path} — nothing has been displayed to "
            "acknowledge. Run 'bash scripts/main-ci-batch-converge.sh report' "
            "first, then ack the token it prints."
        )
    current_token, reviewed = snapshot
    if current_token != token:
        raise StaleReview(
            f"this ack quotes review token {token}, but the current snapshot "
            f"beside {path} is {current_token} — somebody reviewed a DIFFERENT "
            "set of outcomes in between, so acking now would clear outcomes "
            "you never saw. Re-read with 'bash "
            "scripts/main-ci-batch-converge.sh report' and ack ITS token."
        )
    return reviewed


def _apply_acknowledgement(path: Path, reviewed: set[str]) -> int:
    """Mark every entry whose id is in *reviewed* acknowledged. Locked."""
    with outcome_lock(path):
        entries = read_outcome_lines(path)
        cleared = 0
        marked: list[dict[str, object]] = []
        for e in entries:
            if not e.get("acknowledged") and str(e.get("id")) in reviewed:
                marked.append({**e, "acknowledged": True, "acked_at": now_iso()})
                cleared += 1
            else:
                marked.append(e)
        if cleared:
            write_lines_atomically(path, [json.dumps(e, sort_keys=True) for e in marked])
    return cleared


def acknowledge(path: Path, token: str) -> int:
    """Mark as acted-on ONLY the outcomes the review named by *token* showed.

    ``marked = [{**e, "acknowledged": True, ...} for e in entries]`` used to
    acknowledge every entry PRESENT AT WRITE TIME, including outcomes a
    SECOND converger appended between the operator's ``report`` and this
    ``ack`` — an unseen RED landing in that window was silently marked
    handled and would never be surfaced again. Keying to the snapshot fixed
    that half; it did NOT fix the other half, because a second READER
    overwrites the snapshot and the first reader's ack then clears a set they
    never saw (agent-review HIGH, #7650).

    So the ack must name the review it is answering — see
    :func:`_require_matching_review` — and only then does
    :func:`_apply_acknowledgement` mutate the ledger.
    """
    reviewed = _require_matching_review(path, token)
    return _apply_acknowledgement(path, reviewed)


@dataclasses.dataclass(frozen=True)
class Review:
    """ONE locked read of the outstanding set — display, verdict and token.

    A single object because the two questions an outstanding set answers
    ("what do I show?" and "is any of it a PROVEN red?") were two separate
    reads of the ledger, and an outcome landing between them was shown but
    not classified: ``report`` then returned the generic unconverged code and
    a merge wrapper gating on it warned past a proven-broken main instead of
    blocking the next untested waiver merge (agent-review HIGH, #7650).

    Making them fields of one value read under one lock is what stops the two
    answers from ever disagreeing again — there is no longer a second read
    for anything to slip into. ``notes`` carries the SAME read's supersession
    findings, for the same reason.
    """

    entries: tuple[dict[str, object], ...]
    verified_red_shas: tuple[str, ...]
    token: str
    #: What supersession did, and every coverage question it could NOT answer.
    notes: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.entries)


def _red_shas(entries: Sequence[dict[str, object]]) -> list[str]:
    """Every SHA an outstanding entry proved RED, in order, deduplicated."""
    red: list[str] = []
    for entry in entries:
        for sha in _sha_names(entry, "verified_red"):
            if sha not in red:
                red.append(sha)
    return red


def review_outstanding(path: Path, repo_root: Path) -> Review:
    """Read the outstanding set ONCE, re-check it, classify it, snapshot it.

    The re-check is what stops an outcome outliving the fact it describes: an
    entry every SHA of which a LATER completed run has covered is acknowledged
    here, and a failing superseding run leaves a replacement naming ITS head
    (see :class:`Resolution`). Both land in the SAME atomic rewrite, under the
    SAME lock as the read, so no reader can see a half-applied pass.

    ALWAYS snapshots (even when the set is empty), so a subsequent
    ``acknowledge`` acks exactly what this review showed and nothing a second
    converger appends afterward.
    """
    with outcome_lock(path):
        resolution = resolve_supersessions(read_outcome_lines(path), repo_root)
        if resolution.changed:
            write_lines_atomically(
                path, [json.dumps(entry, sort_keys=True) for entry in resolution.ledger]
            )
        entries = list(resolution.remaining)
        token = _write_reported_snapshot(path, entries)
    return Review(tuple(entries), tuple(_red_shas(entries)), token, resolution.notes)


def _announce_entry(entry: dict[str, object]) -> None:
    """One outstanding outcome, and — for a replaced block — what proved it."""
    log(f"  {describe_outcome(entry)}")
    if str(entry.get("outcome")) != SUPERSEDED_RED:
        return
    shas = ", ".join(_sha_names(entry, "verified_red")) or "<unnamed>"
    log(f"    main is RED on {shas} per run {entry.get('run_id', '<unknown>')} — FIX FORWARD.")
    log("    A merge gate that blocks on this red may also block the fix-forward PR that")
    log("    repairs it; ack this review once the fix is merged.")


def announce(review: Review, path: Path) -> None:
    """Say, LOUDLY, what a detached converger concluded and nobody has answered.

    Deliberately OUTSIDE the ledger lock: this is narration, and holding an
    exclusive lock across it would make a slow terminal block a converger's
    append.
    """
    for note in review.notes:
        log(f"main_ci_converge_supersede — {note}")
    if not review.entries:
        return
    log(f"ERROR main_ci_converge_outcome_unacknowledged — {len(review.entries)} in {path}:")
    for entry in review.entries:
        _announce_entry(entry)
    log("  A DETACHED converger reached these terminal states and NOBODY has answered them.")
    log("  A verified RED means an untested waiver merge is broken on main: fix forward now,")
    log("  or request a revert (CLAUDE.md forbids auto-reverts of merged work).")
    log("  Once you have ACTED on them, ack THIS review by its token:")
    log(f"    bash scripts/main-ci-batch-converge.sh ack --token {review.token}")


def report_outstanding(path: Path, repo_root: Path) -> int:
    """Review, announce, and return how many are outstanding.

    The convenience spelling for callers that only need the COUNT and do not
    branch on redness. Anything that must distinguish a proven RED calls
    :func:`review_outstanding` and reads the same object both ways — see the
    HIGH in :class:`Review`.
    """
    review = review_outstanding(path, repo_root)
    announce(review, path)
    return len(review)


@dataclasses.dataclass(frozen=True)
class Peeked:
    """One outstanding outcome as a READ-ONLY caller sees it.

    ``would_be_superseded_by`` is deliberately conditional: ``status`` must
    not write, so it reports the judgement WITHOUT applying it. Saying "would
    be superseded by run N" is the difference between a reader who knows one
    ``report`` clears the block and one who thinks main is still red.
    """

    entry: dict[str, object]
    would_be_superseded_by: Supersession | None
    notes: tuple[str, ...]


def peek_outstanding(path: Path, repo_root: Path) -> tuple[Peeked, ...]:
    """The outstanding set, WITHOUT snapshotting or minting a review token.

    For READ-ONLY callers. :func:`review_outstanding` is a write: it stamps a
    fresh token over the reported-ids snapshot, which is what an ``ack`` must
    quote back, and it now APPLIES supersessions as well. So any command that
    merely LOOKS — ``status``, a monitor, a dashboard poll — must not go
    through it.

    ``cmd_status`` did, via ``report_outstanding``. It is documented
    "Read-only" and was not: every ``status`` call rotated the token, so a
    monitor polling ``status`` between an operator's ``report`` and their
    ``ack`` invalidated the token and the ack was refused. Repeated polling
    could keep an outstanding verdict permanently un-acknowledgeable — and an
    unacknowledgeable RED blocks every subsequent waiver merge, which is the
    deadlock the outcome ledger exists to avoid rather than cause.

    Observed twice live on 2026-08-29 while clearing the batch ledger
    (agent-review MEDIUM #7737, deferred from #7650).

    The supersession judgement runs OUTSIDE the lock here: it is pure reading
    (a ``gh`` listing and local ``git`` ancestry), nothing is written from it,
    and holding the ledger lock across those calls would make a poll of a
    read-only command delay a converger's append.
    """
    with outcome_lock(path):
        entries = [
            entry
            for entry in read_outcome_lines(path)
            if not entry.get("acknowledged")
        ]
    probe = SupersedeProbe()
    peeked: list[Peeked] = []
    for entry in entries:
        verdict = probe.judge(entry, repo_root)
        peeked.append(Peeked(entry, verdict.superseded_by, verdict.notes))
    return tuple(peeked)
