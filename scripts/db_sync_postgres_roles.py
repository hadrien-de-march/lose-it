"""Role changes for a Postgres pair: promote, demote, and the export before it.

A MIXIN rather than more methods on the adapter, because `db_sync_postgres.py`
crossed the 400-line cap and this is the boundary that file already documents:
**the agent never calls anything in here.** It moves bytes in the direction the
lease sanctions; promoting, demoting and exporting a divergence are role changes,
and a role change is a human decision driven by `db-lease.py`. Keeping them in a
separate class makes that claim structural instead of a comment — the tick loop
imports the adapter and gets these only because they travel with it.

The demote path carries the finding that mattered most. `pg_rewind` is NOT the
normal way back after an ordinary handoff: the WAL it needs is routinely already
recycled past the divergence point, so re-seeding is the expected outcome and not
the exception. A branch that only NAMED re-seeding while doing nothing left the
cluster unrejoined (round 1 of hstack#1774).
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from db_sync_adapter import AdapterError, divergence_dir, run_command

# What `pg_rewind` says when the WAL covering the divergence point is gone -- the
# ORDINARY state after a promote, answered by re-seeding. Anything else it says is
# not that answer, and is raised rather than read as "no".
_WAL_GONE = ("could not find previous WAL record", "could not open file")


class PostgresRoleChanges:
    """The operator-driven half of the Postgres adapter. Never called by the agent."""

    @staticmethod
    def _run(argv: list[str], *, what: str, timeout: int = 3600) -> str:
        """Every external command in BOTH halves goes through this one name.

        A method rather than a module-level import so there is a single seam: the
        two halves used to hold separate references to the same function, which
        means two places to patch and two chances for a caller to bypass the
        error contract.
        """
        return run_command(argv, what=what, timeout=timeout)

    def promote(self, dataset: str, *, force: bool = False) -> None:
        """Refuses unless the replica has caught up EXACTLY.

        "Nearly caught up" is the state in which a promote silently loses the
        rows still in flight, and it is indistinguishable from caught-up to
        anyone not looking at the LSNs.
        """
        if not force:
            behind, _seconds = self.lag()
            if behind != 0:
                raise AdapterError(
                    f"refusing to promote {dataset!r}: this replica is {behind} bytes behind the "
                    f"primary. Promoting now loses exactly those bytes. Wait for zero, or take "
                    f"the force path deliberately through db-lease.py, which records the "
                    f"divergence."
                )
        self._run(["pg_ctl", "-D", str(self.data_dir), "promote"], what=f"promoting {dataset!r}")

    def demote(self, dataset: str, *, divergence_recorded: bool = False) -> str:
        """Rewind if it is POSSIBLE; otherwise say so and re-seed.

        Asking first is the difference between a demote that explains itself and
        one that alarms an operator at the worst moment; see the module header.
        """
        if divergence_recorded:
            # Never rewind over an unexported divergence: the rewind is what
            # destroys the losing history, so the export has to have happened.
            raise AdapterError(
                f"{dataset!r} has a divergence record and no export yet. Run export_divergence "
                f"first — the rewind is what destroys the writes it would export."
            )
        # STOPPED FIRST: `pg_rewind` refuses a running target, and the re-seed
        # below moves the data directory aside, which a running server holds.
        self._stop_local_server()
        if self._can_rewind():
            self._run(
                ["pg_rewind", f"--target-pgdata={self.data_dir}",
                 f"--source-server={self.peer_conninfo}"],
                what=f"rewinding {dataset!r}",
            )
            return "rewound"
        # ...and then ACTUALLY re-seeds. This returned a sentence promising one
        # and did nothing, leaving the cluster unrejoined (round 1 of
        # hstack#1774). A message is not a remedy.
        self.seed(dataset, allow_full=True)
        return (
            f"{dataset!r} could not be rewound: this cluster no longer holds the WAL covering "
            f"the point at which it diverged, which is the ORDINARY state of a primary that has "
            f"been running — nothing retains that history for an unplanned rewind. It has been "
            f"RE-SEEDED from the new primary instead, which is not a fallback but the normal path."
        )

    def _can_rewind(self) -> bool:
        """Is the divergence point still on disk? Asked of `pg_rewind --dry-run`, never hoped.

        It compared the two timeline ids for EQUALITY, which is never true right
        after a promote -- the promote is what bumps the peer's timeline -- so the
        rewind branch was unreachable exactly when it could help (round 2 of
        hstack#1774). The dry run asks the one program that knows.
        """
        self.calls.append("can_rewind")
        try:
            self._run(
                ["pg_rewind", "--dry-run", f"--target-pgdata={self.data_dir}",
                 f"--source-server={self.peer_conninfo}"],
                what=f"asking whether {self.dataset!r} can be rewound",
            )
        except AdapterError as error:
            if any(sign in error.stderr for sign in _WAL_GONE):
                return False
            # A question that FAILED is not an answer: reading it as "no" made
            # `demote` blame WAL recycling for a connectivity or auth failure
            # (round 1 of hstack#1774).
            raise AdapterError(
                f"could not establish whether {self.dataset!r} can be rewound: {error.message}. "
                f"Refusing to choose between a rewind and a re-seed from an unanswered question.",
                stderr=error.stderr,
            ) from error
        return True

    def _local_server_running(self) -> bool:
        """Asked of `pg_ctl status`, the one question every seed path branches on.

        Exit 3 is "no server running" and exit 4 "no accessible data directory"
        (a fresh host) -- both answers, not failures. Anything else is raised:
        a server this host cannot even ask about is not one to act around.
        Every seed path used to ASSUME a running local server, and every one of
        them runs exactly when none is up (round 3 of hstack#1774).
        """
        try:
            self._run(["pg_ctl", "-D", str(self.data_dir), "status"], what="asking whether the local server runs",
                      timeout=60)
        except AdapterError as error:
            if "(exit 3)" in error.message or "(exit 4)" in error.message:
                return False
            raise
        return True

    def _stop_local_server(self) -> bool:
        """Stop this host's cluster if it runs; True when it had to be stopped."""
        if not self._local_server_running():
            return False
        self._run(["pg_ctl", "-D", str(self.data_dir), "stop", "-m", "fast"],
                  what="stopping the local server before its data directory is replaced", timeout=300)
        return True

    def _prepare_reseed(self, dataset: str) -> Path | None:
        """Make room for a base backup over an EXISTING cluster, keeping the old one.

        `pg_basebackup` refuses a non-empty target, so a re-seed (`--reseed`, or
        a demote that cannot rewind) into the running cluster's own data
        directory could never succeed (round 2 of hstack#1774). The server is
        stopped and the directory RENAMED aside -- never deleted: the export ran
        first, but the copy itself stays until a human removes it. Returns where
        it went, or None when there was no cluster to move.
        """
        if not (self.data_dir / "PG_VERSION").is_file():
            return None
        self._stop_local_server()
        aside = self.data_dir.with_name(f"{self.data_dir.name}.pre-reseed-{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
        try:
            self.data_dir.rename(aside)
        except OSError as error:
            raise AdapterError(
                f"could not move {self.data_dir} aside to {aside} before re-seeding {dataset!r}: {error}",
                stderr=str(error),
            ) from error
        return aside

    def export_divergence(self, dataset: str) -> str:
        """`pg_dump -Fc`, then VALIDATED, before anything destructive runs.

        A dump nobody validated is not a backup. `pg_restore -l` is the cheapest
        thing that reads the whole archive header and its table of contents, so a
        truncated or unreadable dump is caught here rather than on the day it is
        needed.
        """
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        path = divergence_dir(dataset) / f"{stamp}.dump"
        self._run(["pg_dump", "-d", self.local_conninfo, "-Fc", "-f", str(path)],
             what=f"dumping {dataset!r} before it is overwritten")
        self._run(["pg_restore", "-l", str(path)], what="validating the divergence dump", timeout=600)
        return str(path)
