"""The SQLite adapter: a consistent snapshot, moved so it can never land torn.

One database file per dataset, plus optional sibling directories that are DATA
and not database (the dataset's `sidecars`). Both move under the same lease and
by the same atomicity rule, because a half-synced sidecar is as wrong as a
half-synced database and nothing downstream can tell them apart. The file name
and the sidecars come from the dataset's `options`; this canonical asset names
no consumer's layout (round 2 of hstack#1774).

WHY `VACUUM INTO` AND NOT A FILE COPY: a live database has a WAL, so the bytes on
disk are not the database until a checkpoint. A copy opens, reads, and silently
lacks the most recent writes. `VACUUM INTO` asks SQLite for a consistent snapshot.

WHY THE LANDING IS A RENAME: `rename(2)` within a filesystem is atomic, so a
reader sees the old file or the new one, never a fragment. Every write here --
the database and every sidecar file -- stages beside its target and renames.

WHY `position` IS A HASH AND A MTIME: "caught up" has to be a FACT. The hash says
the contents match; the source mtime says which side they came from.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from stat import S_ISREG

_HERE = Path(__file__).resolve().parent
import sys  # noqa: E402

if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from collections.abc import Mapping  # noqa: E402

from db_sync_adapter import (  # noqa: E402
    AdapterError,
    Transfer,
    register,
    require_option,
)
from db_sync_landing import (  # noqa: E402
    atomic_place,
    land_database,
    landing_lock,
    staged_file,
    sweep_orphans,
)
from db_sync_sqlite_export import SqliteDivergenceExport  # noqa: E402

READ_ONLY_MODE = 0o444
WRITABLE_MODE = 0o644


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()



def _sidecar_files(directory: Path) -> list[Path]:
    """Every file under *directory*, RAISING on a directory it cannot list.

    `Path.rglob` swallows `PermissionError`: an unlistable directory yields
    nothing, so the estimate under-counted silently (review of the
    Main-CI-red fix for hstack#1774 round 3). `os.walk` with an `onerror`
    that raises is the walk that cannot skip. A sidecar that does not exist
    yet has no files, exactly as before.
    """
    if not directory.exists():
        return []

    def refuse(error: OSError) -> None:
        raise AdapterError(f"could not list {error.filename}: {error}", stderr=str(error)) from error

    return [
        Path(parent) / name
        for parent, _dirs, files in os.walk(directory, onerror=refuse)
        for name in files
    ]

@dataclass
class SqliteAdapter(SqliteDivergenceExport):
    """One SQLite dataset, and where its peer's copy lives.

    ``peer_root`` is a PATH, not a hostname. Over the tailnet it is an
    rsync/sshfs target; in a test it is another directory. Keeping it a path is
    what lets the round trip be proven without two machines — and it is not a
    test-only affordance, because the real transport writes to a path too.
    """

    local_root: Path
    peer_root: Path
    db_name: str
    sidecars: tuple[str, ...] = ()
    engine: str = "sqlite"

    @property
    def seeded(self) -> bool:
        """BOTH copies exist on disk: the first full copy has happened, in either direction.

        A laptop whose root is empty -- or a holder whose peer root is -- is not
        seeded, so the planner routes it through the seed branch and a metered
        host refuses the full copy there (round 2 of hstack#1774).
        """
        return self._db(self.local_root).is_file() and self._db(self.peer_root).is_file()

    def _db(self, root: Path) -> Path:
        return root / self.db_name

    # --- snapshot ----------------------------------------------------------

    def _snapshot(self, source: Path, into: Path) -> None:
        """A CONSISTENT copy of ``source``, via SQLite rather than the filesystem."""
        if not source.exists():
            raise AdapterError(f"no SQLite database at {source}; nothing to snapshot.")
        into.parent.mkdir(parents=True, exist_ok=True)
        if into.exists():
            into.unlink()
        try:
            with sqlite3.connect(f"file:{source}?mode=ro", uri=True) as connection:
                connection.execute("VACUUM INTO ?", (str(into),))
        except sqlite3.Error as error:
            raise AdapterError(
                f"could not take a consistent snapshot of {source}: {error}. A plain file copy "
                f"is NOT a substitute — a live database's WAL means the bytes on disk are not "
                f"the database.",
                stderr=str(error),
            ) from error

    def position(self, dataset: str) -> str:
        """Content hash plus source mtime, so "caught up" is a fact."""
        database = self._db(self.local_root)
        if not database.exists():
            return "absent"
        with staged_file(database, ".position-snapshot") as staged:
            self._snapshot(database, staged)
            return f"{_hash_file(staged)}:{int(database.stat().st_mtime)}"

    # --- transfer ----------------------------------------------------------

    def _roots(self, direction: str) -> tuple[Path, Path]:
        if direction == "push":
            return self.local_root, self.peer_root
        if direction == "pull":
            return self.peer_root, self.local_root
        raise AdapterError(f"unknown sync direction {direction!r}; expected 'push' or 'pull'.")

    def estimate_bytes(self, dataset: str, *, direction: str, seeding: bool) -> int | None:
        """The database plus the DECLARED sidecars -- what a transfer moves, not the whole root.

        Summing every file under the root counted unrelated files, so a root
        bigger than the hourly budget could never fit (round 5 of hstack#1774).
        A source root that does not exist yet reports 0: a first run is not a skip.
        """
        source_root, _ = self._roots(direction)
        if not source_root.exists():
            return 0
        total = 0
        moved = [self._db(source_root)] + [
            item for name in self.sidecars for item in _sidecar_files(source_root / name)
        ]
        for item in moved:
            # ONE lstat per item, inside the handler: `is_file()` swallows some
            # errors and raises others depending on the Python version, so an
            # unreadable file escaped as a bare PermissionError on 3.12.
            try:
                info = item.lstat()
            except FileNotFoundError:
                continue
            except OSError as error:
                # RAISED, not skipped: skipping under-counted silently, the
                # same swallowed measurement as round 3 of hstack#1774.
                raise AdapterError(f"could not size {item}: {error}", stderr=str(error)) from error
            if S_ISREG(info.st_mode):
                total += info.st_size
        return total

    def sync(self, dataset: str, *, direction: str) -> Transfer:
        """One landing into the target, holding its lock for the whole of it (round 8)."""
        source_root, target_root = self._roots(direction)
        with landing_lock(self._db(target_root)) as since:
            sweep_orphans(self._db(target_root), [target_root / name for name in self.sidecars], since)
            return self._sync_locked(source_root, target_root)

    def _sync_locked(self, source_root: Path, target_root: Path) -> Transfer:
        source_db = self._db(source_root)
        target_db = self._db(target_root)
        with staged_file(target_db, ".incoming") as staged:
            self._snapshot(source_db, staged)
            digest = _hash_file(staged)
            if target_db.exists() and _hash_file(target_db) == digest:
                moved = self._sync_sidecars(source_root, target_root)
                return Transfer(moved, f"{digest}:{int(source_db.stat().st_mtime)}", "database unchanged")
            size = staged.stat().st_size
            land_database(staged, target_db)
        size += self._sync_sidecars(source_root, target_root)
        return Transfer(size, f"{digest}:{int(source_db.stat().st_mtime)}")

    def _sync_sidecars(self, source_root: Path, target_root: Path) -> int:
        """Sibling directories that are DATA, file by file, each landed atomically.

        Not `shutil.copytree`: it writes in place, so a kill leaves a fragment
        under the name the app reads — the same failure the database's rename
        exists to prevent, and there is no reason a scrape should be held to a
        weaker rule than a row.
        """
        moved = 0
        for name in self.sidecars:
            source = source_root / name
            if not source.is_dir():
                continue
            self._remove_target_only(source, target_root / name)
            for item in sorted(source.rglob("*")):
                if not item.is_file():
                    continue
                relative = item.relative_to(source)
                target = target_root / name / relative
                # WRAPPED, and wrapped from the HASH rather than from the copy.
                # The adapter contract is that only `AdapterError` leaves an
                # adapter, and the agent catches only that — so a permissions or
                # disk failure here crashed the tick before it could write any
                # degraded status, which is the one thing the status file exists
                # to prevent (round 1 of hstack#1774). An unreadable source file
                # and an unwritable target directory are the SAME class of
                # failure as a failed copy, so reading and creating live inside
                # the wrapper too; a guard that starts one line late converts
                # exactly the failures it was added for back into a crash.
                try:
                    if target.exists() and _hash_file(target) == _hash_file(item):
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with staged_file(target, ".incoming") as staged:
                        shutil.copyfile(item, staged)
                        atomic_place(staged, target)
                    moved += item.stat().st_size
                except OSError as error:
                    raise AdapterError(
                        f"could not carry the sidecar file {item} across to {target}: {error}",
                        stderr=str(error),
                    ) from error
        return moved

    def _remove_target_only(self, source: Path, target: Path) -> None:
        """Files the source no longer has must not survive on the target.

        A one-way copy leaves a deleted scrape present on the replica forever,
        and nothing downstream can tell it from a live one. Deletions are part of
        the state being replicated, not an absence of state.
        """
        if not target.is_dir():
            return
        for item in sorted(target.rglob("*"), reverse=True):
            if item.name.endswith(".incoming"):
                continue
            relative = item.relative_to(target)
            if (source / relative).exists():
                continue
            try:
                if item.is_file():
                    item.unlink()
                elif item.is_dir() and not any(item.iterdir()):
                    item.rmdir()
            except OSError as error:
                raise AdapterError(
                    f"could not remove {item}, which the source no longer has: {error}",
                    stderr=str(error),
                ) from error

    def seed(self, dataset: str, *, allow_full: bool, direction: str = "push") -> Transfer:
        if not allow_full:
            raise AdapterError(
                f"a full seed of {dataset!r} was refused: this host is metered and the seed was "
                f"not explicitly allowed."
            )
        transfer = self.sync(dataset, direction=direction or "push")
        return Transfer(transfer.bytes_moved, transfer.position, "full seed")

    # --- role -------------------------------------------------------------

    def quiesce(self, dataset: str) -> None:
        """There is no server to stop, so the durable refusal IS the file mode."""
        self.demote(dataset)

    def promote(self, dataset: str) -> None:
        self._chmod(WRITABLE_MODE, "promote")

    def demote(self, dataset: str) -> None:
        """Read-only ON DISK, not merely in a JSON field.

        The app's guard needs something mechanical to trip on. A role recorded
        only in status is a role a process that never read the status will
        happily ignore.
        """
        self._chmod(READ_ONLY_MODE, "demote")

    def _chmod(self, mode: int, what: str) -> None:
        database = self._db(self.local_root)
        if not database.exists():
            raise AdapterError(f"cannot {what}: no database at {database}.")
        try:
            database.chmod(mode)
        except OSError as error:
            raise AdapterError(f"could not {what} {database}: {error}", stderr=str(error)) from error


def _build(dataset: str, options: Mapping[str, object]) -> SqliteAdapter:
    """Registered so a dataset naming `sqlite` resolves to this adapter (round 1 of hstack#1774)."""
    return SqliteAdapter(
        local_root=Path(require_option(options, "local_root", "sqlite")).expanduser(),
        peer_root=Path(require_option(options, "peer_root", "sqlite")).expanduser(),
        db_name=require_option(options, "db_name", "sqlite"),
        sidecars=_sidecars(options),
    )


def _sidecars(options: Mapping[str, object]) -> tuple[str, ...]:
    """`sidecars`: a list of directory names, or absent for none -- anything else is refused."""
    value = options.get("sidecars", [])
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        raise AdapterError(
            f"the sqlite adapter's `sidecars` option must be a list of directory names (got "
            f"{value!r}). Omit it when the dataset has none."
        )
    return tuple(value)


register("sqlite", _build)
