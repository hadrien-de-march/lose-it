"""The Postgres adapter: streaming replication, and a demote that tells the truth.

Shaped for a modest database (a few hundred MB, PG 16, `wal_level=replica`), and written
against a round trip actually run on two throwaway clusters rather than against
the documentation. Two things that measurement changed are called out below,
because both are places where the obvious implementation is wrong.

`pg_rewind` IS THE EXCEPTION, NOT THE DEMOTE PATH. Measured 2026-08-29: after an
ordinary promote the WAL covering the divergence point was already recycled --
the NORMAL state of a running primary. So `demote` ASKS whether a rewind is
possible and re-seeds when it is not.

THE SLOT IS BOUNDED, AND ITS INVALIDATION IS NORMAL: an unbounded slot fills a
primary whose peer is away for two weeks. Its invalidation is `REPLICA_STALE`, an
expected state with a one-command remedy.

EVERY REFUSAL NAMES BOTH NUMBERS: free disk against 3x the database; server
version and extensions against the peer's. A mismatch allowed through surfaces as
corruption weeks later.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from collections.abc import Mapping  # noqa: E402

from db_sync_postgres_roles import PostgresRoleChanges  # noqa: E402

from db_sync_adapter import (  # noqa: E402
    AdapterError,
    Transfer,
    register,
    require_option,
)

# Three times the cluster, because a base backup needs room for the copy plus
# the WAL that accumulates while it runs plus somewhere to stand afterwards.
DISK_HEADROOM_FACTOR = 3
STATE_REPLICA_STALE = "REPLICA_STALE"
# What a base backup copies: every database in the cluster, plus the WAL the replica keeps.
CLUSTER_BYTES_SQL = (
    "SELECT (SELECT sum(pg_database_size(oid)) FROM pg_database)::bigint"
    " + pg_size_bytes(current_setting('max_wal_size'))"
)


@dataclass
class PostgresAdapter(PostgresRoleChanges):
    """One Postgres dataset, its local cluster, and its peer's connection.

    `peer_conninfo` is a libpq string, so over the tailnet it names the peer's
    host and in a test it names a second local cluster. Same code either way —
    the same reason the SQLite adapter's peer is a path.
    """

    dataset: str
    data_dir: Path
    local_conninfo: str
    peer_conninfo: str
    slot_name: str = "hstack_peer"
    max_slot_wal_keep_size: str = "8GB"
    engine: str = "postgres"
    calls: list[str] = field(default_factory=list)

    @property
    def seeded(self) -> bool:
        """A cluster exists on disk here: `PG_VERSION` is written by initdb and by a base backup."""
        return (self.data_dir / "PG_VERSION").is_file()

    # --- asking the servers -------------------------------------------------

    def _query(self, conninfo: str, sql: str, *, what: str) -> str:
        self.calls.append(what)
        return self._run(["psql", conninfo, "-tAc", sql], what=what, timeout=120)

    def _server_version(self, conninfo: str) -> str:
        return self._query(conninfo, "SHOW server_version", what=f"server_version({conninfo})")

    def _extensions(self, conninfo: str) -> set[str]:
        raw = self._query(
            conninfo,
            "SELECT extname FROM pg_extension ORDER BY extname",
            what=f"extensions({conninfo})",
        )
        return {line.strip() for line in raw.splitlines() if line.strip()}

    def _database_bytes(self, conninfo: str) -> int:
        # Sizing ONE database named after the dataset undercounted the rest, and failed
        # every tick when no database had that name (review of hstack#1774, round 10).
        raw = self._query(conninfo, CLUSTER_BYTES_SQL, what=f"cluster_size({conninfo})")
        try:
            return int(raw)
        except ValueError as error:
            raise AdapterError(
                f"the peer reported a database size this run cannot read ({raw!r}); refusing to "
                f"decide whether there is room for a seed from a number it did not understand.",
                stderr=raw,
            ) from error

    # --- the refusals C5 names ----------------------------------------------

    def _local_version(self, running: bool) -> str:
        """This host's major.minor: from its server when one runs, else from its BINARIES.

        A seed runs on a fresh host (no cluster) or right after the local server
        was stopped (demote, `--reseed`), so asking the local SERVER failed on
        every real seed path (round 3 of hstack#1774). The binaries are what the
        base backup will be started with, so they are the right thing to compare.
        """
        if running:
            return self._server_version(self.local_conninfo)
        raw = self._run(["postgres", "-V"], what="this host's postgres binaries version", timeout=60)
        return raw.split()[-1] if raw.split() else raw

    def require_parity(self) -> str:
        """Same major version, same extensions, or refuse — naming both sides.

        A silent mismatch does not fail at seed time; it surfaces as corruption
        weeks later, when nobody is looking at this. Returns what was NOT
        checked, so the caller can say so: with no local server there are no
        installed extensions to compare, and the base backup brings the peer's.
        """
        running = self._local_server_running()
        here, there = self._local_version(running), self._server_version(self.peer_conninfo)
        if here.split(".")[0] != there.split(".")[0]:
            raise AdapterError(
                f"server versions differ: this host is {here}, the peer is {there}. A base "
                f"backup between different major versions does not fail at seed time — it "
                f"surfaces as corruption later. Match them and re-run."
            )
        if not running:
            return ("extension parity not checked: no local server is running, and the base backup "
                    "brings the peer's extensions with it")
        mine, theirs = self._extensions(self.local_conninfo), self._extensions(self.peer_conninfo)
        if mine != theirs:
            raise AdapterError(
                f"installed extensions differ: only here {sorted(mine - theirs)}, only on the "
                f"peer {sorted(theirs - mine)}. A replica missing an extension the primary uses "
                f"fails when a query first needs it, not when it is seeded."
            )
        return ""

    def require_headroom(self) -> None:
        """Free disk against 3x the measured cluster, both numbers named."""
        size = self._database_bytes(self.peer_conninfo)
        # The nearest directory that EXISTS: on a fresh host the data dir's parent
        # may not yet, and a bare FileNotFoundError crashed the tick (round 6).
        where = next((p for p in (self.data_dir, *self.data_dir.parents) if p.exists()), Path("/"))
        try:
            free = shutil.disk_usage(where).free
        except OSError as error:
            raise AdapterError(f"could not measure free disk at {where}: {error}", stderr=str(error)) from error
        needed = size * DISK_HEADROOM_FACTOR
        if free < needed:
            raise AdapterError(
                f"not enough room to seed {self.dataset!r}: the cluster is "
                f"{size / 1e9:.1f} GB, a seed needs about {needed / 1e9:.1f} GB (3x, for the "
                f"copy plus the WAL that accumulates during it plus room to stand afterwards), "
                f"and {where} has {free / 1e9:.1f} GB free."
            )

    # --- the interface ------------------------------------------------------

    def position(self, dataset: str) -> str:
        """The primary's write LSN, or this replica's replay LSN; compared for equality."""
        in_recovery = self._query(
            self.local_conninfo, "SELECT pg_is_in_recovery()", what="is_in_recovery"
        )
        if in_recovery == "t":
            return self._query(
                self.local_conninfo, "SELECT pg_last_wal_replay_lsn()", what="replay_lsn"
            )
        return self._query(self.local_conninfo, "SELECT pg_current_wal_lsn()", what="current_lsn")

    def lag(self) -> tuple[int, float]:
        """(bytes behind, seconds behind) of the STANDBY, asked of whichever side is primary.

        `pg_current_wal_lsn()` fails on a server in recovery, so asking it of the
        PEER from the primary -- where the peer is the standby -- degraded every
        healthy holder tick (review of hstack#1774, round 2). The primary knows
        its standby's replay position itself, in `pg_stat_replication`.
        """
        in_recovery = self._query(self.local_conninfo, "SELECT pg_is_in_recovery()", what="is_in_recovery")
        raw = self._replica_lag_row() if in_recovery == "t" else self._primary_lag_row()
        return self._parse_lag(raw)

    def _replica_lag_row(self) -> str:
        """This host is the standby: the peer's write LSN against this host's replay LSN."""
        primary = self._query(self.peer_conninfo, "SELECT pg_current_wal_lsn()", what="peer_lsn")
        replay = self._query(self.local_conninfo, "SELECT pg_last_wal_replay_lsn()", what="replay_lsn")
        return self._query(
            self.local_conninfo,
            f"SELECT pg_wal_lsn_diff('{primary}','{replay}'), "
            f"COALESCE(EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp()), 0)",
            what="lag",
        )

    def _primary_lag_row(self) -> str:
        """This host is the primary: its own write LSN against the standby's, from `pg_stat_replication`."""
        raw = self._query(
            self.local_conninfo,
            "SELECT pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn), "
            "COALESCE(EXTRACT(EPOCH FROM replay_lag), 0) FROM pg_stat_replication "
            "ORDER BY replay_lsn NULLS FIRST LIMIT 1",
            what="standby_lag",
        )
        if raw == "":
            raise AdapterError(
                f"no standby is streaming from this primary for {self.dataset!r} "
                f"(pg_stat_replication is empty): the peer is down or unreachable, so its lag "
                f"cannot be reported."
            )
        return raw

    @staticmethod
    def _parse_lag(raw: str) -> tuple[int, float]:
        parts = raw.split("|")
        if len(parts) != 2:
            raise AdapterError(f"could not read the lag from {raw!r}", stderr=raw)
        try:
            return int(float(parts[0])), float(parts[1])
        except ValueError as error:
            # A replica before its first replay has a NULL replay LSN, rendered
            # as an empty field. Letting ValueError escape crashed the tick
            # instead of degrading it (round 1 of hstack#1774).
            raise AdapterError(
                f"the servers reported a lag this run cannot read ({raw!r}); a replica that has "
                f"not replayed anything yet reports a null LSN, which is a state to report, not "
                f"a number to parse.",
                stderr=raw,
            ) from error

    @staticmethod
    def _refuse_seed(dataset: str, data_dir: Path, *, allow_full: bool, direction: str) -> None:
        """The two refusals before a base backup: a PUSH seed, and a full copy not allowed.

        A push seed is a holder with no cluster; Postgres seeds only by the
        replica pulling, so running it would pull FROM THE REPLICA over the lease
        (round 3 of hstack#1774). The allowance is the caller's to give (round 2).
        """
        if direction != "pull":
            raise AdapterError(
                f"{dataset!r}: this host HOLDS the lease but has no cluster on disk, and a Postgres "
                f"seed only ever pulls a base backup into the replica. Restore or initdb this "
                f"host's primary cluster at {data_dir}, or hand the lease to the host that has "
                f"the data and let this one seed as its replica."
            )
        if not allow_full:
            raise AdapterError(
                f"a full base backup of {dataset!r} was refused: the seed was not explicitly "
                f"allowed (a metered host refuses full copies). Run it on a connection that can "
                f"afford it, or allow the seed."
            )

    def seed(self, dataset: str, *, allow_full: bool, direction: str = "pull") -> Transfer:
        """`pg_basebackup` from the peer, after every refusal (the caller decides; the adapter enforces)."""
        self._refuse_seed(dataset, self.data_dir, allow_full=allow_full, direction=direction)
        unchecked = self.require_parity()
        self.require_headroom()
        moved_aside = self._prepare_reseed(dataset)
        self._create_bounded_slot()
        self._run(
            ["pg_basebackup", "-d", self.peer_conninfo, "-D", str(self.data_dir),
             "-X", "stream", "-S", self.slot_name, "-R"],
            what=f"pg_basebackup of {dataset!r}",
        )
        # The PEER's position: the local server is not running after a seed (it
        # never was, or it was stopped for this), so asking it failed AFTER the
        # backup had landed and the next retry moved the fresh copy aside again.
        at = self._query(self.peer_conninfo, "SELECT pg_current_wal_lsn()", what="peer_lsn")
        notes = [f"the local server is not running -- start it with: pg_ctl -D {self.data_dir} start"]
        if moved_aside is not None:
            notes.insert(0, f"the previous copy is at {moved_aside}")
        if unchecked:
            notes.append(unchecked)
        moved = self._database_bytes(self.peer_conninfo)
        return Transfer(moved, f"base-backup@{at}", "base backup; " + "; ".join(notes))

    def _create_bounded_slot(self) -> None:
        """Bounded, and created on the PEER: the primary must not be filled by a replica that went away."""
        self.calls.append("create_slot")
        # An INACTIVE slot of this name is the one a lost replica left behind --
        # `wal_status='lost'` is exactly the case `--reseed` exists for -- and
        # creating over it fails. An ACTIVE one is somebody streaming; that is
        # left alone and the create below then fails loudly.
        self._run(
            ["psql", self.peer_conninfo, "-tAc",
             f"SELECT pg_drop_replication_slot(slot_name) FROM pg_replication_slots "
             f"WHERE slot_name = '{self.slot_name}' AND NOT active"],
            what=f"dropping the stale replication slot {self.slot_name!r}",
            timeout=120,
        )
        self._run(
            ["psql", self.peer_conninfo, "-tAc",
             f"ALTER SYSTEM SET max_slot_wal_keep_size = '{self.max_slot_wal_keep_size}'"],
            what="bounding the replication slot",
            timeout=120,
        )
        # RELOADED before the slot exists: `ALTER SYSTEM` changes nothing until
        # the server re-reads it, so a slot created in between is born unbounded
        # on a default server (round 1 of hstack#1774).
        self._run(["psql", self.peer_conninfo, "-tAc", "SELECT pg_reload_conf()"],
             what="reloading so the slot bound is in effect", timeout=120)
        self._run(
            ["psql", self.peer_conninfo, "-tAc",
             f"SELECT pg_create_physical_replication_slot('{self.slot_name}', true)"],
            what=f"creating replication slot {self.slot_name!r}",
            timeout=120,
        )

    def estimate_bytes(self, dataset: str, *, direction: str, seeding: bool) -> int | None:
        """A base backup costs the peer's cluster size; a sync costs the lag.

        A measurement that FAILS is raised, not turned into ``None`` (which means
        "unknowable"): the agent records it and a metered host refuses (round 3).
        """
        if seeding:
            return self._database_bytes(self.peer_conninfo)
        behind, _ = self.lag()
        return max(0, behind)

    def sync(self, dataset: str, *, direction: str) -> Transfer:
        """Replication runs itself; this REPORTS on it, and never pushes.

        A replica does not push and a primary does not pull — Postgres streaming
        replication is one-directional by construction, so the agent's direction
        is checked against reality rather than acted on.
        """
        if direction == "push":
            # The HOLDER's tick: a report, not a refusal. A Postgres holder is
            # the primary, which does not push because the standby pulls, so
            # there is nothing to drive and something to observe. Refusing
            # degraded every normal primary tick (round 1 of hstack#1774).
            behind, seconds = self.lag()
            return Transfer(0, self.position(dataset), f"primary; peer {behind}B / {seconds:.0f}s behind")
        state = self._slot_state()
        if state == STATE_REPLICA_STALE:
            raise AdapterError(
                f"{STATE_REPLICA_STALE}: the replication slot {self.slot_name!r} was invalidated "
                f"by max_slot_wal_keep_size={self.max_slot_wal_keep_size}, which is the bound "
                f"working as intended after a long absence. This is expected, not damage. "
                f"Re-seed with: db-sync-agent.py --reseed {dataset}"
            )
        behind, seconds = self.lag()
        # ZERO bytes moved: streaming happens in the background and this tick
        # moved nothing itself. Charging "bytes behind" would bill a transfer that
        # did not happen here (round 1 of hstack#1774).
        return Transfer(0, self.position(dataset), f"replica; {behind}B / {seconds:.0f}s behind")

    def _slot_state(self) -> str:
        """`wal_status`, because `conflicting` is NULL for a PHYSICAL slot.

        Reading `conflicting` labelled every lost slot as streaming — the one
        state this bound exists to surface. A MISSING slot is stale too.
        """
        raw = self._query(
            self.peer_conninfo,
            f"SELECT coalesce(wal_status,'unknown') FROM pg_replication_slots "
            f"WHERE slot_name = '{self.slot_name}'",
            what="slot_state",
        )
        status = raw.strip()
        if status == "":
            return STATE_REPLICA_STALE
        return STATE_REPLICA_STALE if status in {"lost", "unreserved"} else "streaming"

    def quiesce(self, dataset: str) -> None:
        """Stop accepting writes before a handoff, so the peer can catch up exactly."""
        self._run(
            ["psql", self.local_conninfo, "-tAc", "ALTER SYSTEM SET default_transaction_read_only = on"],
            what="quiescing writes",
            timeout=120,
        )
        self._run(["psql", self.local_conninfo, "-tAc", "SELECT pg_reload_conf()"],
             what="reloading after quiesce", timeout=120)


def _build(dataset: str, options: Mapping[str, object]) -> PostgresAdapter:
    """Registered so a dataset naming `postgres` resolves to this adapter (round 1 of hstack#1774)."""
    return PostgresAdapter(
        dataset=dataset,
        data_dir=Path(require_option(options, "data_dir", "postgres")).expanduser(),
        local_conninfo=require_option(options, "local_conninfo", "postgres"),
        peer_conninfo=require_option(options, "peer_conninfo", "postgres"),
        slot_name=str(options.get("slot_name", "hstack_peer")),
        max_slot_wal_keep_size=str(options.get("max_slot_wal_keep_size", "8GB")),
    )


register("postgres", _build)
