"""This machine's writer leases as holds on GitHub (``_pwl_hold_refs.py``): what the ref of a pull request must say."""

from __future__ import annotations

import contextlib
import os
import re
import socket
import uuid
from collections.abc import Mapping
from pathlib import Path

from codex_own_pr import _pwl_config as lease_config
from codex_own_pr import _pwl_store as lease_store
from codex_own_pr._pwl_hold_refs import SHARED_MARK, ClaimError, Hold, Holds

#: A renewed lease is shared again once this part of its time to live has passed since the shared beat.
RENEW_PART = 0.25
#: How often one change is decided again when the ref moved meanwhile.
TRIES = 3


def store_id() -> str:
    """The name of this machine's lease store, made once: a host name changes with the network."""
    path = Path(f"{lease_config._base_dir()}.id")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_name(f"{path.name}.{uuid.uuid4().hex}")
        fresh.write_text(uuid.uuid4().hex + "\n", encoding="utf-8")
        with contextlib.suppress(FileExistsError):  # another process was first: its name stands
            os.link(fresh, path)
        fresh.unlink()
    name = path.read_text(encoding="utf-8").strip()
    if not name:
        raise ClaimError(f"{path} is empty: delete it, and the next lease command names this lease store again")
    return name


def local_leases(origin: str, pr: int | None = None) -> dict[int, Hold]:
    """This machine's live writer leases of ``origin`` (of one ``pr``). One that cannot be read raises: never "none"."""
    found: dict[int, Hold] = {}
    for path in sorted(Path(lease_config._base_dir()).glob(f"*/pr-{pr or '*'}.lock")):
        number = path.name.removeprefix("pr-").removesuffix(".lock")
        lease = lease_config._read_lease_json(lease_config._metadata_path(str(path)))
        if lease is None or not number.isdigit() or not lease_store._lease_is_live(lease):
            continue
        if lease_config._canonical_origin_url(str(lease.get("origin_url") or "")) != origin:
            continue
        holder = f"{lease.get('owner', '?')} ({lease.get('engine', '?')}, {lease.get('holder_kind', '?')})"
        found[int(number)] = Hold("lease", holder, socket.gethostname(), float(lease.get("acquired_at") or 0),
                                  lease_store._lease_heartbeat_at(lease), lease_store._lease_ttl(lease), store_id())
    return found


def _wanted(shared: Hold | None, local: Hold | None, now: float) -> Hold | None:
    """What the ref should say, given what it says and what this machine's store says."""
    lease = shared if shared is not None and shared.kind == "lease" else None
    if local is None:
        if lease is not None:
            return None if lease.store == store_id() else lease
        return shared if shared is not None and shared.live(now) else None
    if lease is None or not lease.live(now):
        return local
    if lease.store != local.store:
        return lease
    fresh = lease.since == local.since and local.beat - lease.beat <= RENEW_PART * local.ttl
    return lease if fresh else local


def share(holds: Holds, pr: int, listed: Mapping[str, str] | None = None) -> Hold | None:
    """Make the ref of ``pr`` say what this machine's lease store says NOW. ``listed`` is a listing made just before.

    Returns the live lease of another machine that stands there while this machine has one too, else None.
    """
    for _attempt in range(TRIES):
        rows = holds.listing() if listed is None else listed
        listed = None
        shared = holds.hold(rows.get(f"pr-{pr}"))
        local = local_leases(holds.origin, pr).get(pr)  # after the ref: a lease taken in between is in the store
        wanted = _wanted(shared, local, holds.now())
        if wanted == shared or holds.write(pr, shared, wanted) is not None:
            return wanted if local is not None and wanted is not None and wanted.store != local.store else None
    raise ClaimError(f"the hold of PR #{pr} changed {TRIES} times while it was written")


def share_all(holds: Holds) -> int:
    """Every pull request with a lease here or a ref on GitHub, and the mark that says so; how many leases are live.

    A lease here that GitHub cannot name, because another machine has a live one too, raises after all the others.
    """
    rows = holds.listing()
    leases = local_leases(holds.origin)
    listed = {int(name.removeprefix("pr-")) for name in rows if re.fullmatch(r"pr-\d+", name)}
    holds.fetch(rows[f"pr-{pr}"] for pr in sorted(listed))
    others = {pr: share(holds, pr, rows) for pr in sorted(listed | leases.keys())}
    twice = [f"PR #{pr}, where {other.text(holds.now())}" for pr, other in others.items() if other is not None]
    if twice:
        raise ClaimError(f"this machine and another one both have a live lease of {'; '.join(twice)}")
    if SHARED_MARK not in rows:
        holds.mark_shared()
    return len(leases)
