"""Atomic writes of files that other processes read: temporary file, fsync, rename.

A plain ``path.write_text(...)`` or ``open(path, "w")`` truncates the file first and then fills it. A reader in another
process (a scheduler tick, a board, a janitor, a second agent) that opens it in between reads an empty or half-written
file, and a crash, a SIGTERM or a full disk in between leaves it that way for good. These helpers write the whole
content to a temporary sibling in the SAME folder (so the rename never crosses a filesystem), flush and fsync it, then
``os.replace`` it over the target and fsync the folder: a reader sees the old file or the new one, never a part of
either.

The ``partial_write`` rule of ``scripts/check_added_lines.py`` names this module as the compliant form.

    from atomic_write import atomic_write_json, atomic_write_text
    atomic_write_text(state_dir / "cursor.txt", "42\\n")
    atomic_write_json(cache_dir / "board.json", {"rows": rows})
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

#: Mode handed to ``os.open`` for a NEW file: the process umask applies, as it would for ``open(path, "w")``. An
#: existing file keeps its own mode.
NEW_FILE_MODE = 0o666


class AtomicWriteError(OSError):
    """An atomic write failed; the message names the target and the step."""


def _open_temporary(temporary: Path, target: Path) -> int:
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, NEW_FILE_MODE)
    try:
        os.fchmod(descriptor, target.stat().st_mode & 0o7777)
    except FileNotFoundError:  # why: a target that does not exist yet has no mode to keep
        return descriptor
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _fsync_folder(folder: Path) -> None:
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Replace ``path`` with ``data`` so no reader ever sees a partial file.

    The parent folder must exist: a missing one is a configuration defect the caller names, not something to create
    silently here. Two writers may run at once: each has its own temporary file, and the last rename wins. A
    symbolic link is followed, as a plain write follows it: the file it points at is replaced, the link stays."""
    target = Path(os.path.realpath(path))
    temporary = target.with_name(f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    step = "create the temporary file"
    try:
        descriptor = _open_temporary(temporary, target)
        with os.fdopen(descriptor, "wb") as handle:
            step = "write and fsync the temporary file"
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        step = "rename the temporary file over the target"
        os.replace(temporary, target)
        step = "fsync the folder"
        _fsync_folder(target.parent)
    except OSError as error:
        temporary.unlink(missing_ok=True)
        raise AtomicWriteError(
            f"atomic write of {target} failed to {step} ({temporary.name}): {type(error).__name__}: {error}; the "
            "target is unchanged unless the rename already ran"
        ) from error


def atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Replace ``path`` with ``text``; see :func:`atomic_write_bytes`."""
    atomic_write_bytes(path, text.encode(encoding))


def atomic_write_json(path: Path, document: object, *, indent: int | None = 2, sort_keys: bool = True) -> None:
    """Replace ``path`` with ``document`` as JSON plus a final newline; NaN and infinities are refused."""
    atomic_write_text(path, json.dumps(document, indent=indent, sort_keys=sort_keys, allow_nan=False) + "\n")
