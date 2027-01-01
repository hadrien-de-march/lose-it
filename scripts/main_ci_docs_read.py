"""The list of documents that tests read (``main_ci.docs_read_file``), as ``main_ci_policy`` uses it.

One row per line: ``<document or folder> [<test that reads it>]  # why``. A folder counts with everything below it. Only
the first word is used here; the test is for whoever reads the list.

A row that cannot be read may be the one that names the changed document, so nothing is skipped over: every problem
raises, and the caller runs the tests.

Guard test: tests/test_main_ci/test_main_ci_docs_read.py
"""

from __future__ import annotations

import re
from pathlib import Path

_DOCUMENT = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]*")


def documents(path: Path) -> tuple[str, ...]:
    """Every document and folder the list names; raises ``OSError`` or ``ValueError`` when one row is unreadable."""

    rows = (
        _document(path, number, line.split("#", 1)[0].split())
        for number, line in enumerate(_text(path).splitlines(), start=1)
    )
    found = tuple(document for document in rows if document)
    if not found:
        raise ValueError(f"{path}: names no document")
    return found


def _text(path: Path) -> str:
    raw = path.read_bytes()
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        row = raw.count(b"\n", 0, exc.start) + 1
        raise ValueError(f"{path}:{row}: not UTF-8: {exc}") from exc


def _document(path: Path, number: int, words: list[str]) -> str:
    if not words:
        return ""
    document = words[0].removesuffix("/")
    if len(words) > 2 or not _DOCUMENT.fullmatch(document) or {"", ".", ".."} & set(document.split("/")):
        raise ValueError(f"{path}:{number}: not a `<document or folder> [<test>]` row: {' '.join(words)!r}")
    return document


def is_read(read: tuple[str, ...], path: str) -> bool:
    """Whether a test reads ``path``, by its own row or by the row of a folder above it."""

    return any(path == document or path.startswith(f"{document}/") for document in read)
