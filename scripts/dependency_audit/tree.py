"""The files of the audited tree, read from a git ref without a checkout, or from a folder."""

from __future__ import annotations

import datetime as dt
import os
import subprocess
from pathlib import Path

from .model import AuditError

#: Installed packages and tool folders, never a declaration of this repository.
SKIPPED_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "site-packages", "__pycache__", ".tox", ".next"})
_GIT_SECONDS = 120


class Tree:
    """One audited tree: ``files``, relative to its root and sorted, and their text."""

    def __init__(self, root: Path, ref: str | None = None) -> None:
        self.root = root
        self.ref = ref
        found = self._git_files() if ref else self._folder_files()
        self.files = sorted(path for path in found if not SKIPPED_DIRS.intersection(path.split("/")[:-1]))

    def read(self, path: str) -> str:
        """The text of one file of the tree."""
        try:
            if self.ref:
                return self._git("show", f"{self.ref}:{path}")
            return (self.root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise AuditError(f"{self.root / path}: cannot be read: {exc}") from exc

    def commit(self) -> tuple[str, dt.date] | None:
        """The commit that was read and the UTC day it was made; nothing for a folder's files."""
        if not self.ref:
            return None
        sha, seconds = self._git("log", "-1", "--format=%h %ct", self.ref).split()
        return sha, dt.datetime.fromtimestamp(int(seconds), dt.UTC).date()

    def _git_files(self) -> list[str]:
        listing = self._git("ls-tree", "-r", "-z", "--name-only", "--full-tree", str(self.ref))
        return [path for path in listing.split("\0") if path]

    def _folder_files(self) -> list[str]:
        if not self.root.is_dir():
            raise AuditError(f"{self.root}: is not a folder")
        found = []
        for folder, dirs, names in os.walk(self.root):
            dirs[:] = [name for name in dirs if name not in SKIPPED_DIRS]
            found += [(Path(folder) / name).relative_to(self.root).as_posix() for name in names]
        return found

    def _git(self, *args: str) -> str:
        command = ["git", "-C", str(self.root), *args]
        try:
            done = subprocess.run(command, capture_output=True, timeout=_GIT_SECONDS, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AuditError(f"{' '.join(command)}: {exc}") from exc
        if done.returncode != 0:
            said = done.stderr.decode("utf-8", "replace").strip()
            raise AuditError(f"{' '.join(command)}: exit {done.returncode}: {said}")
        return done.stdout.decode("utf-8")
