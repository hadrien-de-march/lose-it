"""The proof that the kept part of a transcript is still the file's: the hash of EVERY byte before the kept end.

A transcript is only appended to, as the runtime writes it, but a figure must not rest on that: a truncated or rewritten
file has to be read again in full. Hashing is far cheaper than decoding (one pass over the bytes, by pieces), and it is
skipped where it can prove nothing new:

* the file's size and change time (``ctime``) are those of the read that made the entry: nothing wrote to it since. A
  change time younger than ``SETTLED_NS`` at that read is not kept, because a second write could share its instant;
* this run already proved the same part of the same file: a run is one snapshot. What it keeps on that ground carries
  no change time, so the next run hashes the file again.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple, Protocol

from claude_usage_burn_cache_entry import Entry

#: The kept part is hashed by pieces of this size, never held whole.
CHUNK_BYTES = 1 << 20
#: A change time this recent at the read can be shared by a later write (a coarse file-system clock).
SETTLED_NS = 2_000_000_000


class Digest(Protocol):
    """A running hash: what this module and the entry builder use of a ``hashlib`` object."""

    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...
    def copy(self) -> Digest: ...


class Proof(NamedTuple):
    """``digest``: the running hash of the kept part, None when the file is the one that was read, byte for byte.
    ``stamp``: the change time an entry kept on this proof may carry, 0 for none."""

    digest: Digest | None
    stamp: int


@dataclass
class ReadStats:
    """What the scans of this run cost: transcripts read past a kept part, read in full, bytes read, bytes hashed."""

    reused: int = 0
    fresh: int = 0
    bytes_read: int = 0
    bytes_checked: int = 0

    def line(self) -> str:
        return (f"{self.reused} transcript read(s) past a kept part, {self.fresh} in full; "
                f"{self.bytes_read / 1e6:.1f} MB read, {self.bytes_checked / 1e6:.1f} MB of kept parts checked")


def settled(info: os.stat_result) -> int:
    """The change time an unchanged file can be recognised by, or 0 when it is too recent to tell. Taken BEFORE the
    file is read: a write during the read moves it, and the next read hashes."""
    return info.st_ctime_ns if time.time_ns() - info.st_ctime_ns > SETTLED_NS else 0


@dataclass
class Proofs:
    """The kept parts proved in this run: path -> (device, inode, kept end, running hash)."""

    stats: ReadStats = field(default_factory=ReadStats)
    known: dict[str, tuple[int, int, int, Digest]] = field(default_factory=dict)

    def unread(self, fd: int) -> Proof:
        """The proof a read from the first byte starts with."""
        return Proof(sha256(), settled(os.fstat(fd)))

    def remember(self, path: Path, entry: Entry, digest: Digest) -> None:
        self.known[str(path)] = (entry.dev, entry.ino, entry.consumed, digest.copy())

    def check(self, path: Path, fd: int, entry: Entry) -> Proof | None:
        """The proof that ``entry``'s kept part is still the file's; None when it is not."""
        info = os.fstat(fd)
        if entry.ctime_ns and (info.st_size, info.st_ctime_ns) == (entry.size, entry.ctime_ns):
            return Proof(None, entry.ctime_ns)
        known = self.known.get(str(path))
        if known is not None and known[:3] == (info.st_dev, info.st_ino, entry.consumed):
            return Proof(known[3].copy(), 0)
        digest = self.hash_kept(fd, entry.consumed)
        if digest.hexdigest() != entry.digest:
            return None
        self.remember(path, entry, digest)
        return Proof(digest, settled(info))

    def hash_kept(self, fd: int, end: int) -> Digest:
        """The hash of the first ``end`` bytes, or of what is left when the file shrinks meanwhile: that one matches no
        kept digest."""
        digest, at = sha256(), 0
        while at < end:
            piece = os.pread(fd, min(CHUNK_BYTES, end - at), at)
            if not piece:
                break
            digest.update(piece)
            at += len(piece)
        self.stats.bytes_checked += at
        return digest
