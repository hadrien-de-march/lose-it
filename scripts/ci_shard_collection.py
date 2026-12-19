#!/usr/bin/env python3
"""The per-run SHARED pytest collection behind ``ci_shard_durations.py collect-store|collect-load``.

Every shard of a lane used to run its own ``pytest --collect-only`` (the donor
measured ~40 s solo, 60-180 s under pool contention, once per shard per run). A
producer job collects ONCE and stores the node ids; shards load them.

PER-RUN ONLY, never a content-keyed cross-run cache: a stale hit would silently
drop newly added test files from a green run — corruption, not a slowdown.

ALL-OR-NOTHING. ``store`` refuses (writes nothing) on an empty listing, a pytest
error/interrupted marker, a missing "N tests collected" summary or a count that
disagrees with the node ids received: a broken module makes pytest exit 2 with a
PARTIAL listing, and storing that as complete would green every shard while
dropping the module's tests. The file ends with ``# COLLECTION-COMPLETE <n>``;
``load`` prints NOTHING to stdout unless the whole file validates, so a truncated
file can never half-feed a shard's balance.

Donor: lose-it ``scripts/ci_shard_durations.py`` (its collect-store /
collect-load subcommands), split out under the 400-line file cap.

Guard test: tests/test_ci_shard_durations.py
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

TERMINATOR = "# COLLECTION-COMPLETE"
#: pytest's collect-only summary, e.g. "4529/13963 tests collected (9434 deselected) in 37.15s".
_COLLECTED_SUMMARY = re.compile(r"(\d+)(?:/\d+)? tests? collected")
#: STRUCTURAL markers of a partial collection. Not a blanket "error" substring:
#: node ids legitimately contain it (``test_fails_loud_on_error_envelope``).
_ERROR_MARKER = re.compile(
    r"^=+ ERRORS =+$|ERROR collecting|^!!!+.*Interrupted|tests? collected.*\b\d+ errors?\b"
)
#: Exit codes of ``load`` (the donor's, kept so its callers' checks still hold).
LOAD_MISSING = 2
LOAD_CORRUPT = 3


class PublishConflict(Exception):
    """A DIFFERENT artifact is already published at the path; it is never replaced."""


def publish_once(path: Path, text: str, what: str) -> bool:
    """Publish ``text`` at ``path`` exactly once; ``False`` when an identical copy is already there.

    THE ONE PUBLICATION RULE for every per-run artifact the shards of a lane
    read: the durations snapshot (``ci_shard_durations.py``) and the shared
    collection (``store`` below). Shard 1 reading one version and shard 2 a
    replacement split the suite and drop a file (review HIGH on #2246, rounds 1
    and 4). Duration SLICES are the one deliberate exception: each has a single
    writer and is frozen into the snapshot before any shard reads it.

    ``os.link`` of a fully written temp file is the atomic "create only if
    absent" -- no check-then-replace window for a concurrent publisher. A
    byte-identical republish (a retried producer step) is a no-op; anything else
    raises :class:`PublishConflict` naming ``what`` and the path.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.link(tmp, path)
    except FileExistsError:
        if path.read_text(encoding="utf-8") == text:
            return False
        raise PublishConflict(
            f"{path}: a different {what} is already published for this run and lane; it is never replaced "
            "(every shard must read the same one)"
        ) from None
    finally:
        tmp.unlink()
    return True


class CollectionRefused(Exception):
    """The raw collection cannot be stored as complete; the message says why."""


def atomic_write_text(path: Path, text: str) -> None:
    """Write via a ``.tmp-<pid>`` sibling + rename: a reader sees old or new, never half."""

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp-{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def validated_node_ids(raw: str) -> list[str]:
    """The node-id lines of raw ``pytest --collect-only -q`` output, or :class:`CollectionRefused`."""

    lines = [line for line in raw.splitlines() if "::" in line]
    if not lines:
        raise CollectionRefused("no '::' node-id lines on stdin -- collection empty or pytest output drifted")
    error_line = next((line for line in raw.splitlines() if _ERROR_MARKER.search(line)), None)
    if error_line is not None:
        raise CollectionRefused(
            f"pytest output carries an error/interrupted marker ({error_line.strip()[:120]!r}) -- the "
            "collection is partial"
        )
    summary = _COLLECTED_SUMMARY.search(raw)
    if summary is None:
        raise CollectionRefused("no 'N tests collected' summary in the pytest output -- cannot validate completeness")
    declared = int(summary.group(1))
    if declared != len(lines):
        raise CollectionRefused(
            f"pytest declared {declared} collected tests but {len(lines)} node-id lines arrived -- truncated stream?"
        )
    return lines


def store(raw: str, out: Path) -> int:
    """``collect-store``: validate ``raw`` and PUBLISH it once with its terminator; 1 = refused or conflict."""

    try:
        lines = validated_node_ids(raw)
    except CollectionRefused as exc:
        print(f"ci_shard_durations collect-store: {exc}. File NOT written; shards will collect locally.",
              file=sys.stderr)
        return 1
    try:
        fresh = publish_once(out, "\n".join(lines) + f"\n{TERMINATOR} {len(lines)}\n", "collection")
    except PublishConflict as exc:
        print(f"ci_shard_durations collect-store: {exc}. Collection NOT replaced.", file=sys.stderr)
        return 1
    verb = "->" if fresh else "already published, identical ->"
    print(f"Stored {len(lines)} collected tests {verb} {out}")
    return 0


def _body_or_reason(content: str) -> tuple[list[str], str]:
    lines = content.splitlines()
    if not lines or not lines[-1].startswith(TERMINATOR):
        return [], f"has no '{TERMINATOR} <count>' terminator -- truncated write?"
    try:
        declared = int(lines[-1].removeprefix(TERMINATOR).strip())
    except ValueError:
        return [], f"has a malformed terminator {lines[-1]!r}"
    body = lines[:-1]
    if len(body) != declared or any("::" not in line for line in body):
        return [], f"declares {declared} tests but holds {len(body)} valid node-id lines -- corrupt"
    return body, ""


def load(path: Path) -> int:
    """``collect-load``: print the node ids ONLY if the whole file validates."""

    if not path.is_file():
        print(f"ci_shard_durations collect-load: no shared collection at {path} -- caller must collect locally.",
              file=sys.stderr)
        return LOAD_MISSING
    body, reason = _body_or_reason(path.read_text(encoding="utf-8"))
    if reason:
        print(f"ci_shard_durations collect-load: {path} {reason}. Refusing; caller must collect locally.",
              file=sys.stderr)
        return LOAD_CORRUPT
    sys.stdout.write("\n".join(body) + "\n")
    return 0
