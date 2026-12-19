"""Throw this host's copy away and take a fresh one from the holder.

Its own module because it is the one DESTRUCTIVE thing in this subsystem and the
one thing the tick loop must never do. `db-sync-agent.py` only ever moves bytes in
the direction the lease already sanctions; this discards a whole local copy, so it
is typed by a person, refused on the lease holder, and preceded by an export of
whatever is about to be lost.

It exists because the Postgres adapter names it: when a replication slot has been
invalidated and the WAL the replica needs is already recycled, no amount of
incremental syncing can catch up and a new base backup is the only route back.
That message advertised `--reseed` while argparse had never heard of it, so
following the stated remedy produced a usage error and left the replica stale
(round 1 of hstack#1774). A message promising a command is a promise about the
parser.
"""

from __future__ import annotations

import os
import sys

from db_sync_adapter import AdapterError, adapter_for
from db_sync_config import AgentConfig, DatasetConfig
from db_sync_plan import ACTION_PULL, ROLE_PRIMARY, unsanctioned_plan
from db_sync_plan import role_of as _role
from db_write_guard import read_lease_without_exiting

EXIT_DEGRADED = 1
EXIT_CONFIG = 2
# `--reseed` aimed at the lease HOLDER: refused, and distinct from a
# configuration error so a script can tell the two apart.
EXIT_NOT_PERMITTED = 3


def _configured_dataset(config: AgentConfig, dataset: str) -> DatasetConfig | None:
    """The configured entry named `dataset`, or None after saying which names ARE configured.

    Split from `_reseed_allowed` at the 30-line cap: the lookup is a
    configuration question, the rest of that function is a permission one.
    """
    match = next((entry for entry in config.datasets if entry.name == dataset), None)
    if match is None:
        known = ", ".join(entry.name for entry in config.datasets) or "none"
        print(
            f"db-sync-agent: {dataset!r} is not a configured dataset (configured: {known}).",
            file=sys.stderr,
        )
    return match


def _reseed_allowed(
    config: AgentConfig, dataset: str, host: str, now: float
) -> tuple[DatasetConfig | None, int]:
    """May this host throw its copy of `dataset` away? Returns the dataset or why not.

    Its own step because `reseed` reached the cap, and the two questions are
    genuinely separate: whether the command is ALLOWED, and what it then does.
    Refusing on the holder is the important one — re-seeding the authoritative
    copy from a replica is exactly the overwrite the direction rule exists to
    prevent, and unlike a tick this command is typed by a person who may not know
    which host they are on.
    """
    match = _configured_dataset(config, dataset)
    if match is None:
        return None, EXIT_CONFIG
    lease, untrusted = read_lease_without_exiting(dataset, dict(os.environ))
    if untrusted is not None:
        # Unknown is not "not the holder": re-seeding over what might be the
        # authoritative copy is the overwrite this refusal exists for.
        print(f"db-sync-agent: refusing to re-seed {dataset!r}: its lease cannot be trusted, so this "
              f"host cannot show it is NOT the holder. {untrusted}", file=sys.stderr)
        return None, EXIT_NOT_PERMITTED
    role = _role(lease, host, now)
    held_back = unsanctioned_plan(role, dataset)
    if held_back is not None:
        # An expired or unheld lease sanctions no direction, and a re-seed is a
        # pull that discards this copy -- the loss rounds 4 and 7 closed.
        print(f"db-sync-agent: refusing to re-seed {dataset!r}: {held_back.reason}", file=sys.stderr)
        return None, EXIT_NOT_PERMITTED
    if role == ROLE_PRIMARY:
        print(
            f"db-sync-agent: refusing to re-seed {dataset!r}: this host HOLDS the lease, so its "
            f"copy is the authoritative one. Re-seeding here would overwrite it from a replica. "
            f"Hand the lease over first, or run this on the host that does not hold it.",
            file=sys.stderr,
        )
        return None, EXIT_NOT_PERMITTED
    return match, 0


def reseed(config: AgentConfig, dataset: str, *, host: str, now: float) -> int:
    """Throw this host's copy away and take a fresh one from the holder.

    The one command the Postgres adapter names when a replication slot has been
    invalidated and the WAL the replica needs is already recycled — at which
    point no amount of incremental syncing can catch up and the only route back
    is a new base backup. The message advertised `--reseed` while argparse had
    never heard of it, so following the stated remedy produced a usage error and
    left the replica stale (round 1 of hstack#1774).

    THIS IS DESTRUCTIVE, so it is bounded three ways. It is never part of a tick:
    an operator types it. It REFUSES on the lease holder, because re-seeding the
    authoritative copy from a replica is precisely the overwrite the whole
    direction rule exists to prevent. And it exports the local divergence first,
    so even a copy that turns out to have mattered is recoverable afterwards.
    """
    match, refusal = _reseed_allowed(config, dataset, host, now)
    if match is None:
        return refusal
    try:
        adapter = adapter_for(match.engine, match.options, match.name)
        exported = adapter.export_divergence(dataset)
        print(f"db-sync-agent: this host's copy was exported to {exported}", file=sys.stderr)
        moved = adapter.seed(dataset, allow_full=True, direction=ACTION_PULL)
    except AdapterError as error:
        print(f"db-sync-agent: re-seeding {dataset!r} failed: {error.message}", file=sys.stderr)
        if error.stderr.strip():
            print(f"db-sync-agent: {error.stderr.strip()}", file=sys.stderr)
        return EXIT_DEGRADED
    print(
        f"db-sync-agent: {dataset!r} re-seeded from the holder "
        f"({moved.bytes_moved} bytes, now at {moved.position}).",
        file=sys.stderr,
    )
    return 0
