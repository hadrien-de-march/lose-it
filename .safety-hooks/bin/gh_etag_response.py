#!/usr/bin/env python3
"""Bounded reads of gh_etag_cache.py's temporary response file (hstack#4224).

The child writes stdout straight to a private temporary file. Only an entry-sized
body prefix enters Python memory; the remainder is copied in fixed-size chunks.
Oversized HTTP headers are stripped but never retained as cache metadata.
"""

from __future__ import annotations

import re

from gh_etag_store import MAX_ENTRY_BYTES

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import BinaryIO

CHUNK_BYTES = 65536
MAX_HEADER_BYTES = 65536
_SEPARATOR = re.compile(rb"\r?\n\r?\n")


def _header_end(stream: BinaryIO, prefix: bytes) -> int | None:
    offset, chunk = 0, prefix
    while chunk:
        match = _SEPARATOR.search(chunk)
        if match:
            return offset + match.end()
        tail = chunk[-3:]
        offset += len(chunk) - len(tail)
        next_chunk = stream.read(CHUNK_BYTES)
        if not next_chunk:
            return None
        chunk = tail + next_chunk
    return None


def read_response(stream: BinaryIO) -> tuple[int, dict[bytes, bytes], bytes]:
    """Strip internal HTTP headers and read at most the entry limit plus one body byte."""
    stream.seek(0)
    prefix = stream.read(MAX_HEADER_BYTES)
    match = re.match(rb"HTTP/\S+ (\d{3})[^\n]*\n", prefix)
    end = _header_end(stream, prefix) if match else None
    headers: dict[bytes, bytes] = {}
    if end is not None and end <= MAX_HEADER_BYTES:
        for line in prefix[:end].splitlines()[1:]:
            name, sep, value = line.partition(b":")
            if sep:
                headers[name.lower()] = value.strip()
    stream.seek(end or 0)
    return int(match[1]) if match and end is not None else 0, headers, stream.read(MAX_ENTRY_BYTES + 1)


def copy_remaining(stream: BinaryIO, destination: BinaryIO) -> None:
    """Copy the remaining body without a response-sized allocation."""
    while chunk := stream.read(CHUNK_BYTES):
        destination.write(chunk)
