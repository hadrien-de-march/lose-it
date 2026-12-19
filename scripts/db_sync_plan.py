"""What the agent will DO for one dataset this tick, decided before it acts.

Split from the agent for the reason the lease's state model is split from its
CLI: this file answers "what is permitted right now", the agent answers "carry it
out". Everything here is a pure function of the lease, the budget, the backoff
state and the clock, so the whole safety argument — a replica never pushes, a
metered host never seeds, an exhausted budget moves nothing — is decidable in a
test with no database, no network and no sleeping.

THE RULE THIS FILE EXISTS FOR
-----------------------------
**Never sync against the lease.** A host that does not hold the lease must never
push, ever, whatever the peer looks like. It is stated as a decision rather than
as an ``if`` inside the transfer path because a rule buried at the point of use
is a rule that gets a second, subtly different copy the next time somebody adds a
caller. There is one place that turns a role into a direction, and it is
:func:`plan_dataset`.

BACKOFF IS DISCOVERED, NOT ASKED
--------------------------------
Rule 1: connectivity is found by TRYING. Nothing here pings, resolves or asks the
tailnet anything. A failed attempt raises the delay; a successful one resets it.
A pingable peer whose Postgres port is shut is indistinguishable from an absent
one, and the only truth that matters is whether the transfer worked.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, replace

from db_lease_predicates import is_expired
from db_lease_refusal import remedy_command
from db_lease_state import Lease

# 30 s to 15 min, the range the design names. Doubling with jitter, so two hosts
# that lost the link at the same instant do not retry in lockstep forever.
BACKOFF_FLOOR_SECONDS = 30.0
BACKOFF_CEILING_SECONDS = 15.0 * 60.0
JITTER_FRACTION = 0.2

# What a plan tells the agent to do.
ACTION_PUSH = "push"
ACTION_PULL = "pull"
ACTION_SEED = "seed"
ACTION_SKIP = "skip"


@dataclass(frozen=True)
class Budget:
    """Bytes this dataset may move per hour. ``None`` is unlimited.

    Unlimited is the default because a budget nobody chose would silently stop
    replicating a dataset somebody depends on, and a stopped sync is exactly the
    failure this whole component exists to make visible.
    """

    limit_bytes_per_hour: int | None = None
    spent_bytes: int = 0
    window_started: float = 0.0

    def rolled(self, now: float) -> Budget:
        """The budget with its hour rolled over if the window has passed."""
        if now - self.window_started < 3600.0:
            return self
        return Budget(self.limit_bytes_per_hour, 0, now)

    def remaining(self) -> int | None:
        if self.limit_bytes_per_hour is None:
            return None
        return max(0, self.limit_bytes_per_hour - self.spent_bytes)

    def spend(self, moved: int) -> Budget:
        return Budget(self.limit_bytes_per_hour, self.spent_bytes + moved, self.window_started)


@dataclass(frozen=True)
class Backoff:
    """When this dataset may next be attempted, and how far it has backed off."""

    delay_seconds: float = 0.0
    next_attempt_at: float = 0.0
    consecutive_failures: int = 0

    def due(self, now: float) -> bool:
        return now >= self.next_attempt_at

    def after_success(self) -> Backoff:
        """Reset. A single success clears the whole ladder, deliberately.

        Halving instead would keep a recovered link in a long delay for no
        reason a user could explain, and this agent's contract is that it
        replicates whenever there IS a link.
        """
        return Backoff()

    def after_failure(self, now: float, rand: random.Random | None = None) -> Backoff:
        source = rand if rand is not None else random
        base = BACKOFF_FLOOR_SECONDS if self.delay_seconds <= 0 else self.delay_seconds * 2
        base = min(base, BACKOFF_CEILING_SECONDS)
        jitter = base * JITTER_FRACTION * (source.random() * 2 - 1)
        delay = max(BACKOFF_FLOOR_SECONDS, base + jitter)
        return Backoff(delay, now + delay, self.consecutive_failures + 1)


class MeasurementFailed(Exception):
    """The next transfer's size could not be MEASURED -- distinct from an honest ``None``.

    ``None`` means the engine cannot size a transfer cheaply; this means it
    tried and failed. The two were one value, so a failure was admitted silently
    and nothing recorded that the bound had been skipped (round 3 of hstack#1774).
    """


@dataclass(frozen=True)
class Plan:
    """One dataset's decision for one tick, with the reason in words.

    ``reason`` is not decoration: it is what ``status.json`` shows and what an
    operator reads when a dataset is not moving. "skip" with no reason is the
    silent failing agent the design calls worse than no agent at all.
    """

    dataset: str
    action: str
    reason: str
    allow_full_seed: bool = False
    # Which way a SEED moves. `push`/`pull` carry their own direction in
    # `action`; a seed does not, and the engines disagree about it.
    direction: str = ""
    # Why the budget could not size this transfer, when it could not; empty
    # otherwise. Carried into the status entry so a skipped bound is visible.
    estimate_error: str = ""
    # A SKIP that no amount of waiting clears: the agent reports it DEGRADED, not
    # idle. `idle` exits 0, which hid a permanent stall (round 5 of hstack#1774).
    stuck: bool = False


ROLE_PRIMARY = "primary"
ROLE_REPLICA = "replica"
# THIS host holds the lease and it has EXPIRED: neither primary nor replica.
ROLE_EXPIRED_HOLDER = "expired-holder"
# A lease record exists and NOBODY holds it (after `release`): no direction.
ROLE_UNHELD = "unheld"


def role_of(lease: Lease | None, host: str, now: float) -> str:
    """Holder AND not expired. There is no `active` field — I invented one.

    `db_lease_state.new_lease` writes `holder`, `epoch`, `acquired_at`,
    `last_heartbeat`, `ttl_seconds` and `token`. Requiring `active` made EVERY
    host classify as replica, and a replica is told to PULL — so a real holder
    would have overwritten its own authoritative copy from its replica. The
    reviewer caught it; it is data loss, not a mislabel (round 1 of hstack#1774).

    AN EXPIRED HOLDER IS ITS OWN ROLE. It may not act as primary -- it has been
    out of contact and the peer may have taken the lease by force -- but that is
    no evidence the PEER's copy is newer. Classifying it as a replica told it to
    PULL, and a SQLite pull overwrote the holder's own copy, losing every write
    since the last successful push: the same data loss round 1 named, reachable
    again through a lapsed heartbeat (round 4 of hstack#1774). It moves nothing.

    AN UNHELD LEASE IS ITS OWN ROLE TOO. After `release` the record names no
    holder, and it was read as "someone else holds it", so BOTH hosts were told
    to pull -- the last writer over its own unpushed writes (round 7 of
    hstack#1774). Nobody holding it sanctions no direction for either host.

    NO LEASE RECORD AT ALL IS THE SAME: nobody holds it (round 8 extends round
    7, which had left a missing record a replica). Two hosts adopting the agent
    over existing copies both pulled, each over the other's writes.
    """
    if lease is None:
        return ROLE_UNHELD
    holder = lease.get("holder")
    if not isinstance(holder, str) or not holder:
        return ROLE_UNHELD
    if holder != host:
        return ROLE_REPLICA
    return ROLE_EXPIRED_HOLDER if is_expired(lease, now) else ROLE_PRIMARY


def unsanctioned_plan(role: str, dataset: str) -> Plan | None:
    """The skip for a role that sanctions NO direction, or None for primary/replica.

    The one place those roles are named, so the tick and `--reseed` cannot
    disagree about which roles may move bytes.
    """
    if role == ROLE_EXPIRED_HOLDER:
        return expired_holder_plan(dataset)
    if role != ROLE_UNHELD:
        return None
    return Plan(
        dataset,
        ACTION_SKIP,
        f"nobody holds the lease for {dataset!r} (no lease record, or it was released), so no "
        f"direction is sanctioned: pulling could "
        f"overwrite the last writer's unpushed writes, and pushing is no host's to do. Take it "
        f"(`db-lease.py acquire {dataset}`) on the host that should write; replication resumes then.",
    )


def expired_holder_plan(dataset: str) -> Plan:
    """A holder whose lease lapsed: nothing moves, and the reason names the way out."""
    return Plan(
        dataset,
        ACTION_SKIP,
        f"this host holds the lease for {dataset!r} but it has EXPIRED, so it may not act as "
        f"primary -- and that is no evidence the peer's copy is newer, so it does not pull either: "
        f"a pull would overwrite writes the peer may never have received. Renew it "
        f"(`{remedy_command('heartbeat', dataset)}`) if this host is still the writer, or "
        f"hand it off (`{remedy_command('handoff', dataset, to='PEER_HOST_ID')}`) once its "
        f"writes have reached the peer.",
    )


def _budget_refusal(
    dataset: str, rolled: Budget, estimate: Callable[[], int | None], metered: bool
) -> tuple[Plan | None, str]:
    """Does the next transfer FIT in what is left of the hour? None if it does.

    Its own step because `plan_dataset` reached the cap. The second question is
    the one that makes this a bound at all: asking only whether the allowance was
    ALREADY spent is a question about the past, and a one-byte remainder admitted
    an entire base backup.

    An unknown size (`None`) ADMITS the transfer: refusing on it would enforce a
    limit that was never exceeded. A FAILED measurement is different: it is
    returned as the second value so the status shows the bound was skipped, and
    on a METERED host it refuses -- the link the budget exists to protect does
    not take a transfer nobody could size (round 3 of hstack#1774).
    """
    remaining = rolled.remaining()
    if remaining is None:
        return None, ""
    if remaining <= 0:
        return Plan(
            dataset,
            ACTION_SKIP,
            f"hourly byte budget exhausted ({rolled.spent_bytes} of "
            f"{rolled.limit_bytes_per_hour} bytes used); resumes when the window rolls",
        ), ""
    try:
        wanted = estimate()
    except MeasurementFailed as failure:
        return _unmeasured(dataset, str(failure), metered), str(failure)
    if wanted is None or wanted <= remaining:
        return None, ""
    limit = rolled.limit_bytes_per_hour or 0
    if wanted > limit:
        return _never_fits(dataset, wanted, limit), ""
    return Plan(
        dataset,
        ACTION_SKIP,
        f"the next transfer needs about {wanted} bytes and only {remaining} of the hourly "
        f"{rolled.limit_bytes_per_hour}-byte budget is left; resumes when the window rolls.",
    ), ""


def _unmeasured(dataset: str, failure: str, metered: bool) -> Plan | None:
    """A size that could not be MEASURED: admitted off meter, refused -- stuck -- on it."""
    if not metered:
        return None
    return Plan(dataset, ACTION_SKIP, f"the next transfer could not be sized ({failure}), and a "
                f"metered host does not admit a transfer its budget cannot bound",
                estimate_error=failure, stuck=True)


def _never_fits(dataset: str, wanted: int, limit: int) -> Plan:
    """Larger than the WHOLE hour: "resumes when the window rolls" would never come true."""
    return Plan(
        dataset,
        ACTION_SKIP,
        f"the next transfer needs about {wanted} bytes, more than the whole hourly budget of "
        f"{limit} bytes, so it can never fit in any window. Raise budget_bytes_per_hour for "
        f"this dataset, or run the transfer once on a link that can afford it.",
        stuck=True,
    )


def plan_dataset(
    *,
    dataset: str,
    is_holder: bool,
    seeded: bool,
    metered: bool,
    allow_seed_on_metered: bool,
    budget: Budget,
    backoff: Backoff,
    now: float,
    estimate: Callable[[], int | None] = lambda: None,
) -> Plan:
    """The only place a role becomes a direction.

    Order matters and is itself the safety argument, so it is stated rather than
    left to be inferred from the sequence of ``if``s:

    1. **Backoff first.** A dataset that is not due moves nothing, and asking any
       other question would mean touching the link to answer it.
    2. **Budget next**, because an exhausted budget must stop a SEED as firmly as
       it stops a sync — checking it after the seed branch would let the one
       transfer that costs the most through. The budget asks whether the next
       transfer FITS, not merely whether the allowance has already run out: the
       latter admitted an entire base backup against a one-byte remainder, which
       is not a bound at all. ``estimate`` is consulted only here, AFTER the
       backoff check, so a dataset that is not due never touches its engine to
       answer a question nobody asked.
    3. **Then the lease.** A holder pushes; a non-holder pulls. There is no
       fourth case, and no branch anywhere that lets a non-holder push.
    """

    if not backoff.due(now):
        return Plan(dataset, ACTION_SKIP, f"backing off for {backoff.next_attempt_at - now:.0f}s more")

    refused, unmeasured = _budget_refusal(dataset, budget.rolled(now), estimate, metered)
    if refused is not None:
        return refused

    if not seeded:
        plan = _seed_plan(dataset, is_holder, metered, allow_seed_on_metered)
    elif is_holder:
        plan = Plan(dataset, ACTION_PUSH, "this host holds the lease, so its writes go to the peer")
    else:
        plan = Plan(
            dataset,
            ACTION_PULL,
            "this host does not hold the lease, so it only receives; pushing from here is never permitted",
        )
    return replace(plan, estimate_error=unmeasured) if unmeasured else plan


def _seed_plan(dataset: str, is_holder: bool, metered: bool, allow_on_metered: bool) -> Plan:
    """The first full copy, and the direction the lease already implies.

    Its own step because `plan_dataset` reached the 30-line cap, along the seam
    that was already there: everything else in that function is a refusal, and
    this is the one branch that describes work.

    A SEED HAS A DIRECTION. It used to be decided before the lease was consulted
    and returned without one, so the adapter had to guess — SQLite seeds by
    pushing the holder's copy out, Postgres by the replica pulling a base backup
    in, and a directionless verb is wrong for one of them whichever way it is
    read (round 1 of hstack#1774).

    The metered flag refuses the FULL copy only. An incremental sync on a metered
    host is fine and is what the flag protects the capacity for; refusing
    everything would just make the laptop stop replicating.
    """
    allow = (not metered) or allow_on_metered
    reason = "no local copy yet; a full seed is needed"
    if not allow:
        reason = (
            "no local copy yet, and this host is metered: a full seed is refused until it is "
            "explicitly allowed. Incremental syncs are unaffected."
        )
    return Plan(
        dataset,
        ACTION_SEED,
        reason,
        allow_full_seed=allow,
        direction=ACTION_PUSH if is_holder else ACTION_PULL,
    )
