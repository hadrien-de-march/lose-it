#!/usr/bin/env python3
"""The collect JOURNAL: writing it, reading it, and resolving one left behind.

Split out of ``_ci_audit_collect`` when that module crossed the 400-line budget
(review of hstack#1604). The seam is a real responsibility, not a line count:
``--collect`` folds fragments into the audit, and everything here exists for the
case where it did not finish -- the record of intent, and the rules for reading
that record afterwards.

``_audit_digest`` lives here because the journal is what its value is compared
against, and having two modules hash the audit two different ways is exactly the
defect this file was carrying: text on one side, raw bytes on the other, so a
CRLF audit could never match itself.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
from pathlib import Path


# The fragment-name rule, loaded by PATH like every sibling in this tool.
# Imported rather than restated: a second copy of the pattern is a second
# thing to keep in step, and the point of validating here is precisely that
# the journal must name a FRAGMENT.
def _load_helpers() -> object:
    module_path = pathlib.Path(__file__).resolve().with_name("_ci_audit_helpers.py")
    suffix = hashlib.sha256(str(module_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"_ci_audit_helpers_{suffix}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_journal: could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FRAGMENT_NAME_RE = _load_helpers().FRAGMENT_NAME_RE

# The private name a fragment is moved to while it is being consumed:
# ``.<fragment name>.folding-<unique suffix>``, beside the fragment. Hidden,
# so ``--list`` never shows it as pending; NOT a tool artefact the walk
# skips, so one left behind by a crash is reported by ``--check`` rather
# than invisible -- and resolved by the next ``--collect`` (see
# ``_remove_folded_fragments``).

def _audit_digest(audit_path: Path) -> str:
    """The audit digest, taken the SAME way everywhere it is compared.

    ``read_text`` normalises CRLF to LF; ``read_bytes`` does not. The journal
    records digests of TEXT (``folded`` only ever exists as text), while both
    comparisons read raw BYTES -- so on a CRLF audit the two could never match:
    the concurrent-edit guard reported every collect as raced and aborted it,
    and the crash-recovery path could resolve neither state (review of
    hstack#1604).

    Text, because that is the form the folded document is built in and the form
    the journal already stores. A line-ending change alone is then not a
    content change, which is the right answer for a guard that asks whether the
    document it folded into is still the document it read.
    """
    return hashlib.sha256(
        audit_path.read_text(encoding="utf-8").encode("utf-8")
    ).hexdigest()


def _journal_presence(journal: Path) -> bool:
    """True when a journal is THERE to read; refuse anything that is not one.

    ``is_file()`` follows symlinks, so a DANGLING one answered "no journal"
    and a collect walked straight past an interrupted run record -- the one
    case the record exists for. A path that exists and is not a regular file
    is a broken state, and it now says so instead of reading as absence
    (review of hstack#1604). A symlink to a real journal is refused for the
    same reason the fragments directory refuses one: the recovery unlinks
    what it resolves, and following a link would unlink a file nobody named.
    """

    if journal.is_symlink():
        raise SystemExit(
            f"ci_audit_fragments: {journal} is a symlink, so it is refused rather than "
            "followed. The recovery unlinks the journal it resolves, and following a "
            "link would unlink a file nobody named. Inspect that path and remove it."
        )
    if journal.exists() and not journal.is_file():
        raise SystemExit(
            f"ci_audit_fragments: {journal} exists but is not a regular file, so an "
            "interrupted collect cannot be resolved from it. Inspect that path and "
            "remove it before collecting again."
        )
    return journal.is_file()


def _journal_path(audit_path: Path) -> Path:
    """Where the intent to consume fragments is recorded.

    Beside the AUDIT, not beside the fragments: an operator makes the
    fragments directory read-only, and a recovery record that cannot be
    written in exactly the case it is needed for is not a record.
    """

    return audit_path.with_name(f"{audit_path.name}.collect-journal.json")

def _write_journal(journal: Path, record: dict[str, str | dict[str, str]]) -> None:
    """Write the recovery journal, refusing to follow a symlink at its path.

    The journal path is derived from the audit path, so it is PREDICTABLE. A
    dangling symlink planted there made --collect create the symlink's target
    -- any path the collector can write -- fill it with the journal, consume
    the fragments, then unlink only the symlink and report success. O_NOFOLLOW
    fails on the symlink itself, so the run stops before a fragment is touched
    instead of writing through it (round-6 review).
    """

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
    try:
        descriptor = os.open(journal, flags, 0o666)
    except OSError as exc:
        raise SystemExit(
            f"ci_audit_fragments: cannot write the recovery journal {journal}: "
            f"{exc.strerror}. A symlink at that path is refused rather than "
            "followed; remove it and re-run --collect."
        ) from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(record))


def _read_journal(journal: Path) -> tuple[dict[str, str], str, str]:
    """``(fragment -> digest, after, before)`` from a collect journal.

    Fails loud rather than defaulting: the journal is the only record of what
    a previous run intended to delete, and a half-read one is not a licence
    to guess.
    """

    try:
        # O_NOFOLLOW on the READ as well. The write side refuses a symlink at
        # this path; a read that follows one accepts a journal somebody else
        # controls, and a journal is the list of fragments recovery deletes.
        # Refusing one end and trusting the other is not a contract
        # (round-15 review).
        descriptor = os.open(journal, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise SystemExit(
            f"ci_audit_fragments: cannot read the recovery journal {journal}: "
            f"{exc.strerror}. A symlink at that path is refused rather than "
            "followed; remove it and re-run --collect."
        ) from exc
    try:
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            record = json.loads(handle.read())
        bodies = {str(k): str(v) for k, v in dict(record["fragments"]).items()}
        return bodies, str(record["audit_sha256"]), str(record["audit_sha256_before"])
    except (ValueError, KeyError, TypeError) as exc:
        raise SystemExit(
            f"ci_audit_fragments: the collect journal {journal} is unreadable ({exc}). "
            "It records which fragments a previous run consumed; delete it only after "
            "checking whether those entries reached the audit."
        ) from exc


def _resolve_fragment_path(fragments_dir: Path, journal: Path, name: str) -> Path:
    """A journal entry as a path, refusing anything that escapes the directory.

    A journal is a FILE, and a file is not a capability: without this, a
    crafted one turned recovery into an arbitrary unlink (review of
    hstack#1604).
    """

    candidate = fragments_dir / name
    # Containment is not identity. A journal naming ``README.md`` passed
    # every check here -- it IS a direct child of the directory -- so
    # recovery claimed it by rename, deleted it, removed the journal and
    # reported success (agent-review HIGH on #1604). The journal is only
    # ever written from fragment names, so anything that is not one is a
    # journal this program did not write.
    if not FRAGMENT_NAME_RE.match(name):
        raise SystemExit(
            f"ci_audit_fragments: the collect journal names {name!r}, which is not a "
            "fragment filename (<slug>.<section>.md). Recovery deletes what it "
            "claims, so it refuses a journal it cannot have written. Inspect that "
            "journal and remove it."
        )
    if Path(name).name != name or candidate.parent != fragments_dir:
        raise SystemExit(
            f"ci_audit_fragments: the collect journal {journal} names {name!r}, which is "
            "not a plain filename inside the fragments directory. Refusing to delete "
            "anything on its word."
        )
    return candidate


def _remove_folded_fragments(
    fragments_dir: Path, journal: Path, recorded: dict[str, str]
) -> int:
    """Delete each leftover whose bytes are still the ones that were folded.

    A fragment EDITED between the fold and this pass is left alone: the same
    run (or the next one) then folds its new content, where deleting it would
    have thrown the edit away unread.

    Consumed by RENAME FIRST, never by a check followed by an unlink. That
    shape -- in each of the three tightenings it went through -- was two
    pathname operations, and an editor or a rebase that atomically replaced
    the fragment between them had the NEW inode deleted unread while the audit
    held the OLD body (round-29 review). ``_claim`` moves the inode out from
    under its name in one syscall; everything after that acts on a private
    name nothing else writes, so no window remains between "this is the inode
    that was folded" and "delete it". A replacement written after the claim
    is a brand-new file at the original name, never touched, seen next run.

    Private names an interrupted run left behind are settled the same way, so
    a crash between the claim and the delete self-heals instead of stranding
    a hidden file that the name check would then refuse without saying why.
    """

    removed = 0
    for name, expected in recorded.items():
        candidate = _resolve_fragment_path(fragments_dir, journal, name)
        claims = _leftover_claims(candidate)
        if candidate.is_file():
            claimed = _claim(candidate)
            if claimed is not None:
                claims.append(claimed)
        for private in claims:
            if _settle(private, candidate, expected):
                removed += 1
    return removed


# The claim primitives, loaded by PATH like every sibling in this tool.
def _load_reclaim() -> object:
    module_path = pathlib.Path(__file__).resolve().with_name("_ci_audit_reclaim.py")
    suffix = hashlib.sha256(str(module_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"_ci_audit_reclaim_{suffix}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_journal: could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_RECLAIM = _load_reclaim()
_leftover_claims = _RECLAIM._leftover_claims
_claim = _RECLAIM._claim
_settle = _RECLAIM._settle
_restore = _RECLAIM._restore
_refuse_unconsumed = _RECLAIM._refuse_unconsumed
_CLAIM_INFIX = _RECLAIM._CLAIM_INFIX


def _finish_interrupted_collect(audit_path: Path, fragments_dir: Path) -> None:
    """Complete a previous collect that was interrupted after the audit write.

    ``--collect`` writes the audit and THEN deletes what it consumed. A crash
    between the two leaves the entries folded and the fragments on disk, so
    the next run folded them a second time.

    Earlier attempts tried to RECOGNISE an already-folded body by looking for
    it in the document, and every version was wrong in a new way -- being
    wrong meant DELETING a fragment whose entry was never written. The
    document cannot answer the question: two identical rows are
    indistinguishable from one row folded twice (review of hstack#1604).

    So the answer is recorded. The journal holds the digest of the audit
    BEFORE the fold and AFTER it, and the current file says which state the
    interrupted run reached -- or, if it matches neither, that the audit was
    edited independently and no automatic answer is honest.
    """

    journal = _journal_path(audit_path)
    if not _journal_presence(journal):
        return
    recorded, after, before = _read_journal(journal)
    if not audit_path.is_file():
        return
    # Same digest as the guard and the journal. This path had the identical
    # CRLF mismatch and the review cited only the guard; fixing one and
    # leaving the other would have left recovery unable to resolve a
    # CRLF audit at all.
    actual = _audit_digest(audit_path)
    if actual not in (after, before):
        raise SystemExit(
            f"ci_audit_fragments: {audit_path} matches neither the before nor the after "
            f"state recorded in {journal}, so an interrupted collect cannot be resolved "
            "automatically. Check whether these fragments are already in the document -- "
            f"{', '.join(sorted(recorded))} -- then delete the journal."
        )
    if actual == after:
        removed = _remove_folded_fragments(fragments_dir, journal, recorded)
        print(
            f"ci_audit_fragments: completed an interrupted collect; "
            f"removed {removed} already-folded fragment(s)."
        )
        journal.unlink()
        return
    _discard_unfolded_journal(journal, fragments_dir, recorded)


def _discard_unfolded_journal(
    journal: Path, fragments_dir: Path, recorded: dict[str, str]
) -> None:
    """Drop a BEFORE-state journal, but only once its fragments are accounted for.

    Matching the before state means the interrupted run never wrote the audit,
    so the fragments should all still be on disk and the next collect folds
    them normally -- the journal is then just stale bookkeeping.

    Unless one of them is GONE. A rebase or a manual cleanup between the crash
    and this run removes a fragment whose entry was never folded, and deleting
    the journal then destroys the only record that the entry ever existed: the
    run exits 0 having quietly lost a deferral (review of hstack#1604). The
    journal is the evidence, so it is not discarded while it is still the only
    thing that knows.
    """
    # Resolved, not joined. `fragments_dir / name` answers about whatever the
    # name points at, so a journal naming `../../victim.txt` was "accounted
    # for" whenever that OUTSIDE file happened to exist -- and the journal, the
    # only record of the unfolded entry, was then deleted on its word (round-26
    # review). The resolver refuses any name that is not a plain filename in
    # this directory, which is the same rule the deletion path already applies.
    missing = sorted(
        name
        for name in recorded
        if not _resolve_fragment_path(fragments_dir, journal, name).is_file()
    )
    if missing:
        raise SystemExit(
            f"ci_audit_fragments: {journal} records fragment(s) that were never folded "
            f"and are no longer on disk -- {', '.join(missing)}. The audit matches the "
            "state BEFORE the fold, so those entries are in no document and the journal "
            "is the only record of them. Restore the fragment(s) from git and re-run "
            "--collect, or copy the entries into the audit by hand, then delete the "
            "journal. Refusing to discard the last evidence of an unfolded entry."
        )
    journal.unlink()
