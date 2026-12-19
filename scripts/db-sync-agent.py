#!/usr/bin/env python3
"""Replicate each dataset whenever there is a link, and say so when there is not.

One tick per host: read this host's datasets from `.hstack.yaml`, read the lease
for each, and drive its adapter in the direction the lease already sanctions.
Push if this host holds it, pull if it does not, and never the other way — that
refusal is the whole safety property and it lives in `db_sync_plan.py`, decided
before anything is moved.

WHAT THIS AGENT WILL NOT DO
---------------------------
Promote, demote, or force-take. Ever. It only moves bytes in the direction the
lease already permits; every role change is `db-lease.py`'s job and a human's
decision. The adapter interface carries those verbs because C2's flows need
them — a test asserts that a whole tick never calls one.

CONNECTIVITY IS DISCOVERED BY TRYING
------------------------------------
There is no reachability probe here on purpose. A tailnet peer can answer a ping
while the Postgres port is shut, so the only truth that matters is whether the
transfer worked: an attempt that fails backs the dataset off (30 s to 15 min,
jittered) and a success resets it. That also means a link failure and an engine
failure arrive through the same door, which is why the error a tick records is
the adapter's own message and stderr, verbatim.

STATUS IS THE PRODUCT
---------------------
`status.json` carries, per dataset, the role, the epoch, the last successful
sync, the bytes moved, the lag, the current backoff and the last error verbatim.
A silent failing agent is worse than no agent, so a tick that could not do its
job still writes a status saying which dataset, in which direction, through which
adapter, and what the underlying command said.

Runs one tick and exits. The LaunchAgent schedules it; nothing here sleeps, which
is also what lets the whole loop be tested without a clock.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

# IMPORTED FOR THEIR SIDE EFFECT, and imported WITHOUT a net. Each engine
# registers itself on import, and the agent never imported either — so a dataset
# naming `sqlite` or `postgres` was reported as an unknown engine while the
# adapter sat in the same directory (round 1 of hstack#1774).
#
# The first fix wrapped these in `except ImportError` on the theory that a host
# without `psql` should still replicate its SQLite datasets. That theory is wrong
# twice over. Neither adapter imports a database driver — both shell out to the
# CLI at call time — so a missing `psql` cannot raise here at all; and an
# ImportError that IS raised means a shipped module is broken or the interpreter
# is too old, which the swallow then reported as "unknown engine": a broken
# install wearing a typo's error message, and the exact silent-skip this module
# refuses everywhere else.
import db_sync_postgres  # noqa: E402,F401  (registers the "postgres" engine)
import db_sync_sqlite  # noqa: E402,F401  (registers the "sqlite" engine)
from db_lease_predicates import epoch_of  # noqa: E402
from db_lease_state import (  # noqa: E402
    Lease,
    read_host_id,
)
from db_sync_adapter import Adapter, AdapterError, Transfer, adapter_for  # noqa: E402
from db_sync_config import (  # noqa: E402
    AgentConfig,
    DatasetConfig,
    load_config,
)
from db_sync_plan import (  # noqa: E402
    ACTION_PULL,
    ACTION_PUSH,
    ACTION_SEED,
    ACTION_SKIP,
    ROLE_PRIMARY,
    Backoff,
    Budget,
    MeasurementFailed,
    Plan,
    plan_dataset,
    unsanctioned_plan,
)
from db_sync_plan import role_of as _role  # noqa: E402
from db_sync_reseed import reseed  # noqa: E402
from db_sync_status import (  # noqa: E402
    _carry,
    _prior,
    _read_state,
    _report_degraded,
    _restore,
    _skip_state,
    status_path,
    write_status,
)
from db_write_guard import read_lease_without_exiting  # noqa: E402

EXIT_DEGRADED = 1


def _transfer(adapter: Adapter, plan: Plan, dataset: str) -> Transfer:
    """Move the bytes the plan names: a seed or an incremental sync. Raises `AdapterError`.

    Split from `_perform` at the 30-line cap: this picks the adapter call,
    `_perform` records its outcome.
    """
    if plan.action == ACTION_SEED:
        return adapter.seed(dataset, allow_full=plan.allow_full_seed, direction=plan.direction)
    return adapter.sync(dataset, direction=plan.action)


def _perform(
    *,
    adapter: Adapter,
    plan: Plan,
    dataset: str,
    budget: Budget,
    backoff: Backoff,
    now: float,
) -> dict[str, object]:
    """Carry out a plan that says to move bytes, and record what happened.

    Split from `tick_dataset` at the seam that was already there — that function
    DECIDES and this one ACTS — when the two together passed the 30-line cap.
    """
    try:
        moved = _transfer(adapter, plan, dataset)
    except AdapterError as error:
        # The attempt IS the reachability probe, so a lost link lands here too.
        # Both are recorded the same way, because from here they are the same
        # event: the transfer did not happen, and the reason is what the adapter
        # said, verbatim.
        return {
            "state": "degraded",
            "error": error.message,
            "stderr": error.stderr,
            "direction": plan.action,
            **_carry(budget, backoff.after_failure(now)),
        }
    return {
        "state": "ok",
        "direction": plan.action,
        "bytes_moved": moved.bytes_moved,
        "position": moved.position,
        "detail": moved.detail,
        "last_success_at": now,
        **_carry(budget.rolled(now).spend(moved.bytes_moved), backoff.after_success()),
    }


def _estimate(adapter: Adapter, dataset: str, is_holder: bool, seeded: bool) -> int | None:
    """What the next transfer would cost; None when the engine honestly cannot say.

    A measurement that FAILED is raised as `MeasurementFailed`, carrying the
    adapter's reason. It used to become None and vanish: the transfer was
    admitted and nothing recorded that the bound was skipped (round 3 of
    hstack#1774). The planner now records it, and a metered host refuses on it.
    """
    try:
        wanted = adapter.estimate_bytes(
            dataset, direction=ACTION_PUSH if is_holder else ACTION_PULL, seeding=not seeded
        )
    except AdapterError as error:
        detail = f"{error.message} ({error.stderr})" if error.stderr else error.message
        raise MeasurementFailed(detail) from error
    return wanted if isinstance(wanted, int) else None


def _plan_for(
    adapter: Adapter,
    config: DatasetConfig,
    role: str,
    metered: bool,
    allow_seed_on_metered: bool,
    budget: Budget,
    backoff: Backoff,
    now: float,
) -> Plan:
    """Ask the planner what to do, with a lazy way to size the next transfer.

    Its own step because `tick_dataset` reached the cap. The estimate is PASSED
    AS A CALLABLE, not a value: sizing a Postgres transfer is a query, and a
    dataset inside its backoff must not touch its engine to answer a question
    the planner will not reach.
    """
    is_holder = role == ROLE_PRIMARY
    seeded = adapter.seeded
    return plan_dataset(
        dataset=config.name,
        is_holder=is_holder,
        seeded=seeded,
        metered=metered,
        allow_seed_on_metered=allow_seed_on_metered,
        budget=budget,
        backoff=backoff,
        now=now,
        estimate=lambda: _estimate(adapter, config.name, is_holder, seeded),
    )


def tick_dataset(
    *,
    config: DatasetConfig,
    lease: Lease | None,
    host: str,
    metered: bool,
    allow_seed_on_metered: bool,
    budget: Budget,
    backoff: Backoff,
    now: float,
    prior: dict[str, object] | None = None,
) -> dict[str, object]:
    """One dataset, one tick. Returns the status entry it produced.

    Every exit writes a status entry, including the refusals: rule 4 is that a
    DEGRADED state is visible without reading a log, and a path that returns
    early without recording why is the silent agent that rule exists to prevent.
    """
    role = _role(lease, host, now)
    entry = _initial_entry(role, lease, config, budget, backoff)
    adapter = _admit(entry, config, role)
    if adapter is None:
        return entry
    plan = _plan_for(
        adapter, config, role, metered, allow_seed_on_metered, budget, backoff, now
    )
    if _record_plan(entry, plan, config.name, budget, backoff, prior):
        return entry
    entry.update(
        _perform(
            adapter=adapter, plan=plan, dataset=config.name,
            budget=budget, backoff=backoff, now=now,
        )
    )
    return entry


def _initial_entry(
    role: str, lease: Lease | None, config: DatasetConfig, budget: Budget, backoff: Backoff
) -> dict[str, object]:
    """The status entry every exit of `tick_dataset` starts from.

    Split from `tick_dataset` at the 30-line cap. CARRIED FROM THE START, so
    every early return keeps the budget and backoff. Entries that dropped them
    were read back as zero: one expired or failed tick handed a metered dataset
    a fresh allowance (round 7 of hstack#1774).
    """
    return {
        "role": role, "epoch": epoch_of(lease), "engine": config.engine, **_carry(budget, backoff),
    }


def _admit(entry: dict[str, object], config: DatasetConfig, role: str) -> Adapter | None:
    """The dataset's adapter, or None after recording in ``entry`` why the tick stops here.

    Split from `tick_dataset` at the 30-line cap: these are the two refusals
    that come BEFORE any planning — an engine that cannot be opened, and a role
    the lease does not sanction — so nothing is sized, measured or moved.
    """
    try:
        adapter = adapter_for(config.engine, config.options, config.name)
    except AdapterError as error:
        entry.update(state="degraded", action=ACTION_SKIP, error=error.message, stderr=error.stderr)
        return None

    held_back = unsanctioned_plan(role, config.name)
    if held_back is not None:
        # BEFORE any planning: nothing is sized, measured or moved (rounds 4, 7).
        entry.update(state="degraded", action=held_back.action, reason=held_back.reason, error=held_back.reason)
        return None
    return adapter


def _record_plan(
    entry: dict[str, object], plan: Plan, dataset: str, budget: Budget, backoff: Backoff,
    prior: dict[str, object] | None,
) -> bool:
    """Write the plan into ``entry``; True when it is a skip and the tick is done.

    Split from `tick_dataset` at the 30-line cap (round 6 of hstack#1774): this
    RECORDS what the planner decided, `_perform` acts on it.
    """
    entry.update(action=plan.action, reason=plan.reason)
    if plan.estimate_error:
        entry["estimate_error"] = plan.estimate_error
        print(f"db-sync-agent: {dataset}: the budget could not size the next transfer: "
              f"{plan.estimate_error}", file=sys.stderr)
    if plan.action != ACTION_SKIP:
        return False
    entry.update(_skip_state(backoff, budget, prior or {}))
    if plan.stuck:
        entry.update(state="degraded", error=plan.reason)
    return True


def _untrusted_entry(dataset: DatasetConfig, reason: str, budget: Budget, backoff: Backoff) -> dict[str, object]:
    """The status entry for a dataset whose lease the reader refused: degraded, nothing moved."""
    return {
        "role": "unknown", "epoch": None, "engine": dataset.engine, "state": "degraded",
        "action": ACTION_SKIP, **_carry(budget, backoff),
        "error": f"the lease for {dataset.name!r} cannot be trusted, so no direction is sanctioned: {reason}",
    }


def run_tick(
    config: AgentConfig,
    *,
    host: str,
    now: float,
    state: dict[str, object],
    env: dict[str, str] | None = None,
) -> dict[str, object]:
    """Every dataset, once. Returns the whole status document."""
    entries: dict[str, object] = {}
    source = dict(os.environ) if env is None else env
    for dataset in config.datasets:
        prior = _prior(state, dataset.name)
        budget, backoff = _restore(prior, dataset)
        # ONE UNTRUSTED LEASE DEGRADES ITS OWN DATASET, not the tick. The CLI
        # reader exits on a record it cannot trust, so one edited lease aborted
        # every dataset before any status was written (round 2 of hstack#1774).
        lease, untrusted = read_lease_without_exiting(dataset.name, source)
        if untrusted is not None:
            entries[dataset.name] = _untrusted_entry(dataset, untrusted, budget, backoff)
            continue
        entries[dataset.name] = tick_dataset(
            config=dataset,
            lease=lease,
            host=host,
            prior=prior,
            metered=config.metered,
            allow_seed_on_metered=config.allow_seed_on_metered,
            budget=budget,
            backoff=backoff,
            now=now,
        )
    return _document(host, now, entries)


def _document(host: str, now: float, entries: dict[str, object]) -> dict[str, object]:
    """The status document for one tick: every entry, and which of them are degraded."""
    degraded = [
        name for name, entry in entries.items()
        if isinstance(entry, dict) and entry.get("state") == "degraded"
    ]
    return {"host": host, "generated_at": now, "degraded": degraded, "datasets": entries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=".hstack.yaml")
    parser.add_argument("--print-status", action="store_true", help="write status to stdout too")
    parser.add_argument(
        "--reseed",
        metavar="DATASET",
        help=(
            "discard this host's copy of DATASET and take a fresh full copy from the holder. "
            "The recovery a lost replication slot needs, and REFUSED on the holder itself."
        ),
    )
    args = parser.parse_args(argv)

    import yaml  # noqa: PLC0415 — only the entrypoint needs it; the loop is import-free.

    raw = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    config = load_config(raw.get("db_sync") if isinstance(raw, dict) else None)
    if args.reseed:
        return reseed(config, args.reseed, host=read_host_id(), now=time.time())
    path = status_path()
    document = run_tick(config, host=read_host_id(), now=time.time(), state=_read_state(path))
    write_status(path, document)
    if args.print_status:
        print(json.dumps(document, indent=2, sort_keys=True))
    degraded = document.get("degraded")
    if not (isinstance(degraded, list) and degraded):
        return 0
    _report_degraded(document, degraded, path)
    return EXIT_DEGRADED


if __name__ == "__main__":
    raise SystemExit(main())
