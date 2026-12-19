"""The SQLite adapter's divergence export: everything this host holds, copied aside first.

A MIXIN split out of `db_sync_sqlite.py` when the WAL-safe landing (round 6 of
hstack#1774) took that file past the 400-line cap. Like the Postgres role
changes, the agent's tick never calls this: an export precedes a destructive
reconciliation that a human drives. It relies on the adapter for `local_root`,
`db_name`, `sidecars`, `_db` and `_snapshot`.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from db_sync_adapter import AdapterError, divergence_dir


class SqliteDivergenceExport:
    """The operator-driven half of the SQLite adapter. Never called by the agent."""

    def export_divergence(self, dataset: str) -> str:
        """Everything this host holds, copied aside BEFORE anything overwrites it.

        Also emits a regenerated `seed.sql`: a consumer that keeps its seed data
        in git gets a reviewable text diff instead of two SQLite files to compare
        by hand.
        """
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        destination = divergence_dir(dataset) / stamp
        destination.mkdir(parents=True, exist_ok=True)
        database = self._db(self.local_root)
        if database.exists():
            # SNAPSHOTTED, not copied. This module's own header says a plain copy
            # of a live database omits committed writes still in the WAL — and
            # then used `copyfile` in the one place where losing them is
            # unrecoverable: the export that must preserve the loser's writes
            # BEFORE a destructive reconciliation (round 1 of hstack#1774).
            self._snapshot(database, destination / self.db_name)
            self._dump_seed(database, destination / "seed.sql")
        for name in self.sidecars:
            source = self.local_root / name
            if not source.is_dir():
                continue
            try:
                shutil.copytree(source, destination / name, dirs_exist_ok=True)
            except OSError as error:
                raise AdapterError(
                    f"could not export the sidecar directory {source} to {destination}: {error}",
                    stderr=str(error),
                ) from error
        return str(destination)

    def _dump_seed(self, database: Path, into: Path) -> None:
        """`sqlite3 .dump`, whose absence is a warning and not a failure.

        The dump is a convenience on top of the copy that already happened; a
        host without the CLI must still be able to export its divergence, and
        refusing there would block a rejoin over a nicety.
        """
        try:
            result = subprocess.run(
                ["sqlite3", str(database), ".dump"],
                capture_output=True,
                text=True,
                timeout=300,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            self._dump_unavailable(into, f"sqlite3 could not be run: {error}")
            return
        if result.returncode != 0:
            self._dump_unavailable(
                into, f"sqlite3 .dump exited {result.returncode}: {result.stderr.strip()}"
            )
            return
        into.write_text(result.stdout, encoding="utf-8")

    def _dump_unavailable(self, into: Path, why: str) -> None:
        """Record the missing dump in the export AND on stderr, where the operator looks.

        `export_divergence` still succeeds -- the copy that matters happened.
        """
        marker = into.with_suffix(".sql.unavailable")
        marker.write_text(f"{why}\n", encoding="utf-8")
        print(
            f"db_sync_sqlite: seed.sql was NOT regenerated ({why}); the database copy in "
            f"{into.parent} is complete, but this export has no reviewable dump. See {marker}.",
            file=sys.stderr,
        )
