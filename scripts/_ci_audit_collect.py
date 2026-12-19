#!/usr/bin/env python3
"""Running a ``--collect``: the lock, the journal, and the recovery.

Split out of ``ci_audit_fragments`` when that file crossed the 400-line
budget (review of hstack#1604). The entry point keeps argument parsing and
the read-only modes; everything that MUTATES the audit lives here, which is
also where every crash-safety concern ended up.

Loaded by path, like its siblings, so a spec-loaded import never aliases
another checkout's module.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import os
import pathlib
import stat
import sys
from collections.abc import Iterator
from pathlib import Path


def _load_sibling(stem: str) -> object:
    """Load a sibling internals module by path, not by a process-global name.

    Same reason as every other module here: a plain import would let the
    first checkout to run bind the global name, defeating the per-checkout
    isolation the suite pins.
    """

    module_path = pathlib.Path(__file__).resolve().with_name(f"{stem}.py")
    suffix = hashlib.sha256(str(module_path).encode("utf-8")).hexdigest()[:12]
    spec = importlib.util.spec_from_file_location(f"{stem}_{suffix}", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"_ci_audit_collect: could not load {module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HELPERS = _load_sibling("_ci_audit_helpers")
_FOLDING = _load_sibling("_ci_audit_folding")
# The journal layer: the record an interrupted collect leaves, and the rules for
# reading it. Loaded the same way as the other siblings so a spec-loaded import
# never aliases a second copy of it.
_JOURNAL = _load_sibling("_ci_audit_journal")
_audit_digest = _JOURNAL._audit_digest
_journal_path = _JOURNAL._journal_path
_journal_presence = _JOURNAL._journal_presence
_read_journal = _JOURNAL._read_journal
_write_journal = _JOURNAL._write_journal
_resolve_fragment_path = _JOURNAL._resolve_fragment_path
_remove_folded_fragments = _JOURNAL._remove_folded_fragments
_finish_interrupted_collect = _JOURNAL._finish_interrupted_collect
_discard_unfolded_journal = _JOURNAL._discard_unfolded_journal

_PRECONDITIONS = _load_sibling("_ci_audit_preconditions")
_require_fragments_dir = _PRECONDITIONS._require_fragments_dir
_require_audit_document = _PRECONDITIONS._require_audit_document
_require_audit_recoverable = _PRECONDITIONS._require_audit_recoverable
_refuse_malformed = _PRECONDITIONS._refuse_malformed
_report_malformed = _PRECONDITIONS._report_malformed
_reject_non_directory = _PRECONDITIONS._reject_non_directory

classify_fragment = _HELPERS.classify_fragment
fragment_paths = _HELPERS.fragment_paths
collect_into = _FOLDING.collect_into
group_fragments = _FOLDING.group_fragments
write_atomic = _FOLDING.write_atomic

@contextlib.contextmanager
def _collect_lock(audit_path: Path) -> Iterator[None]:
    """Serialise the read-modify-write-delete that ``--collect`` performs.

    It is four steps, not one: read the audit, fold the fragments in, write
    the audit, delete the fragments. Two collectors interleaving lose data
    outright -- A reads the audit, B folds and deletes ITS fragment, A writes
    its own snapshot back over B's result, and B's fragment is already gone.
    The atomic rename protects a single write from truncation; it cannot
    protect a sequence from another writer (review of hstack#1604).

    The lock is taken on a dedicated file BESIDE the audit, and that detail is
    load-bearing twice over.

    Not in the fragments directory: an operator makes that read-only, and a
    first attempt crashed on creating the lock there instead of reaching its
    own loud error.

    Not on the audit itself either, which was the second attempt. ``flock``
    is held on an INODE, and ``write_atomic`` finishes with a rename that
    replaces the audit's inode -- so a second collector arriving mid-run
    locked the NEW inode, sailed past a lock the first collector was still
    holding on the old one, and folded the same fragments twice (review of
    hstack#1604). This file is created once and never replaced, so its inode
    is stable for the whole critical section.
    """

    lock_path = audit_path.with_name(f"{audit_path.name}.collect-lock")
    # O_NOFOLLOW, because the ENTIRE point of a separate lock file is that its
    # inode is stable for the critical section. ``open("a")`` follows symlinks,
    # so a symlink at this path locks the inode it POINTS AT -- and if that is
    # the audit, ``write_atomic``'s rename replaces the locked inode and the
    # next collector locks the new one, which is exactly the double-fold this
    # separate file was introduced to stop (review of hstack#1604). A symlink
    # here fails with ELOOP and is reported, not followed.
    try:
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise SystemExit(
            f"ci-audit: refusing to take the collect lock at {lock_path}: {exc}. "
            "A symlink there would lock a different inode than the one this "
            "collector holds, letting a second collector fold the same "
            "fragments twice. Remove it and re-run."
        ) from exc
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise SystemExit(
                f"ci-audit: the collect lock at {lock_path} is not a regular "
                f"file (mode {mode:o}); refusing to serialise collectors on it."
            )
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)

def _collect(audit_path: Path, fragments_dir: Path) -> int:
    _require_fragments_dir(fragments_dir)
    # A JOURNAL is work too. Checking only for fragments left an interrupted
    # run's record unread whenever its fragments had since been removed by
    # hand, so the recovery -- including its refusal to act on a journal that
    # names paths outside this directory -- never ran at all.
    has_journal = _journal_presence(_journal_path(audit_path))
    # The document is required BEFORE the no-op return. It used to be checked
    # only once fragments were known to exist, so ``--collect`` against a repo
    # whose audit document had been deleted reported a clean no-op and exited
    # 0 -- the broken state hidden behind the very command that would have
    # named it, and automation reading the exit code told nothing was wrong
    # (review of hstack#1604).
    _require_audit_document(audit_path)
    if not fragment_paths(fragments_dir) and not has_journal:
        print(f"ci_audit_fragments: no fragments under {fragments_dir}; nothing to collect.")
        return 0
    with _collect_lock(audit_path):
        return _collect_locked(audit_path, fragments_dir)

def _digests(paths: list[Path]) -> dict[str, str]:
    """sha256 per fragment name, or a refusal naming one that vanished."""

    return _read_and_digest(paths)[0]


def _read_and_digest(paths: list[Path]) -> tuple[dict[str, str], dict[str, bytes]]:
    """Every fragment read ONCE: its digest and the bytes that produced it.

    Hashing and grouping used to read the file separately, which left an ABA
    window -- original bytes at the first hash, a replacement during grouping,
    the original restored before the second hash. The comparison passed while
    the REPLACEMENT was folded and journalled under the original digest, so the
    delete pass then matched and removed the fragment (agent-review HIGH on
    #1604). Returning the bytes closes it by construction rather than narrowing
    it: what is folded IS what was hashed.
    """

    digests: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    for path in paths:
        # `fragment_paths` reports non-regular entries ON PURPOSE, so that a
        # FIFO or a device named like a fragment is refused by name rather
        # than vanishing from the walk. This runs BEFORE classification, so it
        # was the first thing to touch such an entry -- and opening a FIFO
        # nobody writes to blocks forever, taking the whole --collect with it
        # instead of reporting a malformed fragment (round-27 review). The
        # same test classify_fragment applies, applied before the open.
        if path.is_symlink() or not path.is_file():
            raise SystemExit(
                f"ci_audit_fragments: {path.name} in {path.parent} is a symlink or is "
                "not a regular file (a directory, a FIFO, or a device), so it cannot "
                "be read as a fragment. Nothing was written. Remove it or replace it "
                "with the UTF-8 text file its name claims to be. A symlink is refused "
                "rather than followed: this pass READS the bytes that get folded, so "
                "following one would fold a file from outside this directory."
            )
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raise SystemExit(
                f"ci_audit_fragments: {path.name} disappeared from {path.parent} while "
                "it was being collected; nothing was written. Re-run --collect."
            ) from None
        sources[path.name] = raw
        digests[path.name] = hashlib.sha256(raw).hexdigest()
    return digests, sources


def _require_unchanged_while_read(paths: list[Path], before: dict[str, str]) -> dict[str, str]:
    """The digests, refusing if any fragment changed while it was being read.

    ``group_fragments`` reads each body, and the journal used to hash the files
    a SECOND time afterwards. An editor writing between those two reads made
    the journal describe bytes nobody folded: the audit carried the old body,
    the journal carried the new body's digest, and the deletion pass then
    matched that digest and removed the new content unread. The edit was gone,
    and the only record of it was the digest that had just authorised its
    deletion (review of hstack#1604).

    Nothing has been written at this point, so refusing is free and total.
    """

    after = _digests(paths)
    changed = sorted(name for name, digest in after.items() if before.get(name) != digest)
    if changed:
        raise SystemExit(
            f"ci_audit_fragments: {', '.join(changed)} changed while being read; nothing "
            "was written and no fragment was deleted. Re-run --collect to fold the "
            "current content."
        )
    return after


def _require_audit_unchanged(audit_path: Path, before: str) -> None:
    """Refuse to replace an audit that changed since it was read.

    ``folded`` is built from the bytes read at the top of the fold, and
    ``write_atomic`` then replaces the file WHOLESALE. An editor saving the
    audit, or a rebase rewriting it, between those two moments had its content
    silently discarded and the run still reported success -- the collect lock
    only serialises collectors, and neither an editor nor git takes it (review
    of hstack#1604).

    The same rule the fragments already get, applied to the file the fragments
    are folded INTO. Checked immediately before the rename, so the window this
    cannot see is the rename itself.
    """

    current = _audit_digest(audit_path)
    if current == before:
        return
    raise SystemExit(
        f"ci_audit_fragments: {audit_path} changed while its fragments were being "
        f"folded ({before[:12]} -> {current[:12]}); the audit was NOT overwritten and "
        "no fragment was deleted. Re-run --collect to fold into the current content."
    )


def _replace_audit_or_drop_journal(audit_path: Path, folded: str, before: str, journal: Path) -> None:
    """Replace the audit with ``folded``, removing the journal if that is refused."""

    try:
        _require_audit_unchanged(audit_path, before)
        write_atomic(
            audit_path,
            folded,
            verify_before_rename=lambda: _require_audit_unchanged(audit_path, before),
        )
    except SystemExit:
        # The journal describes a fold that is now NOT going to happen. Leaving
        # it would hand the next run a recovery record for a state nobody ever
        # wrote, whose digests match neither the audit on disk nor the fold.
        journal.unlink(missing_ok=True)
        raise


def _journalled_fold(
    audit_path: Path,
    fragments_dir: Path,
    paths: list[Path],
    grouped: dict[str, list[str]],
    recorded: dict[str, str],
) -> int:
    """Fold, write, delete -- with the journal written FIRST.

    The journal goes down before the audit, so an interruption at any point
    afterwards is resolvable: the recorded before/after digests say which
    state the run reached.
    """

    text = audit_path.read_text(encoding="utf-8")
    before = hashlib.sha256(text.encode("utf-8")).hexdigest()
    folded = collect_into(text, grouped, audit_path)
    journal = _journal_path(audit_path)
    _write_journal(
        journal,
        {
            "fragments": recorded,
            "audit_sha256": hashlib.sha256(folded.encode("utf-8")).hexdigest(),
            "audit_sha256_before": before,
        },
    )
    _replace_audit_or_drop_journal(audit_path, folded, before, journal)
    # The SAME rule the crash-recovery path already applies, which the ordinary
    # path did not: delete only a fragment whose bytes are still the ones that
    # were folded. ``consume_fragments(paths)`` unlinked unconditionally, so an
    # editor or a rebase that replaced a fragment during the collect had its
    # new content unlinked unread while the audit carried the OLD body -- the
    # edit permanently lost. A guarantee that holds only after a crash is not
    # the guarantee (review of hstack#1604).
    removed = _remove_folded_fragments(fragments_dir, journal, recorded)
    journal.unlink(missing_ok=True)
    return removed


def _collect_locked(audit_path: Path, fragments_dir: Path) -> int:
    """The collect itself, with the lock held.

    The fragments are listed AGAIN here, inside the lock. The listing outside
    it only decided whether there was any work at all; acting on that stale
    list would reintroduce the race one layer up, folding a fragment another
    collector has already folded and deleted.
    """
    _finish_interrupted_collect(audit_path, fragments_dir)
    paths = fragment_paths(fragments_dir)
    if not paths:
        print(f"ci_audit_fragments: no fragments under {fragments_dir}; nothing to collect.")
        return 0
    # Checked HERE: after recovery, and only once a fold is actually going to
    # happen. A run that crashed between replacing the audit and deleting its
    # fragments leaves the audit necessarily DIRTY, so gating any earlier
    # refused the very collect that heals it -- and nothing could clear it,
    # because every later run saw the same dirty file and refused again
    # (agent-review HIGH on #1604).
    #
    # Recovery is safe under a dirty audit because it does not trust the file:
    # it compares the digest against the two states the journal recorded and
    # refuses when it matches neither. This gate guards a NEW fold, which is
    # the operation with nothing to compare against. A repository that still
    # has fragments to fold onto an uncommitted audit is refused, correctly:
    # commit the recovered fold first, which is what the message says.
    _require_audit_recoverable(audit_path)
    before, sources = _read_and_digest(paths)
    grouped, malformed = group_fragments(paths, fragments_dir, sources)
    if malformed:
        _refuse_malformed(malformed, fragments_dir)
        return 1
    recorded = _require_unchanged_while_read(paths, before)
    removed = _journalled_fold(audit_path, fragments_dir, paths, grouped, recorded)
    return _report_collect_outcome(audit_path, fragments_dir, len(paths), len(recorded), removed)


def _report_collect_outcome(
    audit_path: Path, fragments_dir: Path, path_count: int, recorded_count: int, removed: int
) -> int:
    """Report what the fold consumed; 1 when any fragment is still pending."""

    # The deletion pass leaves behind any fragment that changed after it was
    # folded, and says so on stderr while asking for another collect. Reporting
    # 0 anyway told automation the queue was empty when it was not, so the
    # partial operation looked exactly like a complete one (review of #1604).
    #
    # The success line comes AFTER that check and states what was actually
    # consumed. Printed first, it claimed every fragment had been collected
    # and the error followed on another stream, so a reader scanning stdout --
    # or a log that interleaves the two -- saw a full success next to a
    # non-zero exit (round-28 review).
    # OBSERVED, not inferred from the count. ``removed`` counts inodes the
    # claim-and-compare pass deleted; it says nothing about the PATHNAME. An
    # editor that recreates a fragment immediately after the claim leaves
    # removed == len(recorded) with a replacement file still sitting there, so
    # the count-only test exited 0 on a non-empty queue -- the same
    # false-complete this block exists to prevent (agent-review MEDIUM on
    # #1604). Re-listing answers the question actually being asked: is anything
    # still pending?
    still_pending = [path.name for path in fragment_paths(fragments_dir)]
    if removed < recorded_count or still_pending:
        detail = (
            f"{recorded_count - removed} fragment(s) changed after being folded"
            if removed < recorded_count
            else f"{len(still_pending)} fragment(s) reappeared after being folded"
        )
        print(
            f"ci_audit_fragments: {detail} and are still pending "
            f"({', '.join(sorted(still_pending)) or 'none on disk'}); re-run --collect.",
            file=sys.stderr,
        )
        print(
            f"ci_audit_fragments: collected {removed} of {path_count} fragment(s) "
            f"into {audit_path.name}; the rest are listed above and still pending."
        )
        return 1
    print(
        f"ci_audit_fragments: collected {path_count} fragment(s) into "
        f"{audit_path.name}."
    )
    return 0
