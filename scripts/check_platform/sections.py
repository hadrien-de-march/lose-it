"""The registry of the sections every board has: the ONE file a new one touches besides its own module.

APPEND-ONLY. A section is one module exposing ``collect(ctx) -> list[Row]``
plus one line at the END of :data:`SECTIONS`; the dictionary's order is the
order the board prints. Nothing else changes: ``cli.py``, ``render.py``,
``rows.py`` and ``context.py`` read the registry and never name a section, so
two sections added in parallel conflict on at most this one line.

A section only ONE repository needs is not added here: that repository declares it
in ``check_platform.sections`` of its ``.hstack.yaml`` (``declared_sections.py``).

Frozen: the names below and the row ids each section emits. A report compares
runs by row id, so a renamed id reads as one row gone and another one new.
"""

from __future__ import annotations

from collections.abc import Callable

from check_platform import (
    actor_budget_remote_rows,
    actor_budget_rows,
    actor_budget_storage_rows,
    backlog,
    ci,
    claude_reviews,
    consumers,
    cost,
    daemons,
    deploy,
    disk_runway,
    fleet_claude_gate,
    followup_drain_rows,
    gh_callers,
    gh_rest_floor,
    host_pool,
    issue_flow_rows,
    launchd_background,
    looked_after,
    main_branch,
    main_red_rows,
    merge_flow,
    programmes,
    reviewer_auth,
    reviews,
    room_answer,
    room_ask,
    room_delivery,
    room_flood,
    room_inbound,
    room_lifts,
    room_listeners,
    room_telegram,
    schedule_cadence,
    shards,
    voice_call_service,
    weekly_freshness,
)
from check_platform.context import Context
from check_platform.room_listeners import Rooms
from check_platform.rows import Row

Collector = Callable[[Context], list[Row]]


def _host(ctx: Context) -> list[Row]:
    """The ``host`` section: the compute pool's CPU reserve, the disk runway (hstack#4684), who spends this
    host's GitHub REST calls (hstack#4872), whether the REST floor refused calls in 24 h (gh_rest_floor),
    each actor's used against its budget (actor-budgets-2026-12/5), the remote CI hosts' actors against theirs
    (actor-budgets-2026-12/8), the storage targets and their writers (actor-budgets-2026-12/9), then
    each agent-room listener the repository declares (operator order 2026-12-07), then whether each of those
    rooms' messages provably reached Telegram (the mirror's send log, 2026-12-07), then whether the
    operator's Telegram messages still reach them (the mirror's inbound health file), then whether each room is
    connected to Telegram at all (its mirror state, chat and process) and whether the agents' questions were
    reported in Telegram (the ask audit and hooks; operator order 2026-12-09), then each gated room member's heavy
    lifts and how often the real-risk verdict was right (room-handler-tiers/4), then whether the voice call
    bridge's service is up (voice-call PR 6), then the loaded launchd jobs in the
    Background class. The room answer latency rows (a13) follow the listener rows and reuse their hub reads."""
    rooms: Rooms = {}
    return (host_pool.collect(ctx) + disk_runway.collect(ctx) + gh_callers.collect(ctx) + gh_rest_floor.collect(ctx)
            + actor_budget_rows.collect(ctx) + actor_budget_remote_rows.collect(ctx)
            + actor_budget_storage_rows.collect(ctx)
            + room_listeners.collect(ctx, rooms) + room_answer.collect(ctx, rooms)
            + room_delivery.collect(ctx) + room_inbound.collect(ctx) + room_telegram.collect(ctx)
            + room_flood.collect(ctx)
            + room_ask.collect(ctx)
            + room_lifts.collect(ctx)
            + voice_call_service.collect(ctx) + launchd_background.collect(ctx))

def _ci(ctx: Context) -> list[Row]:
    """The ``ci`` section: the lane, review and pool rows, then the scheduled-workflow cadence rows and the catch-up
    tick row (loseit-reference-2026-12/a34), read from one shared listing."""
    return ci.collect(ctx) + schedule_cadence.collect(ctx)


def _issues(ctx: Context) -> list[Row]:
    """The ``issues`` section: the declared sources, then the drain of the open MEDIUM sections (n14)."""
    return issue_flow_rows.collect(ctx) + followup_drain_rows.collect(ctx)


def _main(ctx: Context) -> list[Row]:
    """The ``main`` section: the branch's proof rows, then one row per job red on it (loseit-reference-2026-12/n3b)."""
    return main_branch.collect(ctx) + main_red_rows.collect(ctx)


SECTIONS: dict[str, Collector] = {
    "cost": cost.collect,
    "ci": _ci,
    "deploy": deploy.collect,
    "shards": shards.collect,
    "main": _main,
    "host": _host,
    "programmes": programmes.collect,
    "backlog": backlog.collect,
    "consumers": consumers.collect,
    "daemons": daemons.collect,
    "reviews": reviews.collect,
    "reviewer_auth": reviewer_auth.collect,
    "archive": weekly_freshness.collect,
    # loseit-reference-2026-12/b4b: each conflicting open PR, its age and owner, read from its conflict notice;
    # a35 added the open-PR goal, the post-merge shard verdict and the producer dispatch outcomes beside it.
    "merge_flow": merge_flow.collect,
    # claude-review-budget-2026-12/7: what the Claude reviewer rungs spent against the founders' approvals.
    "claude_reviews": claude_reviews.collect,
    # claude-review-budget-2026-12/8: each repository's readiness for gated Claude reviews, apart from its rotation.
    "fleet_claude_gate": fleet_claude_gate.collect,
    # loseit-reference-2026-12/a27: the declared sources of the open issues, apart from ``backlog``'s row per issue.
    "issues": _issues,
    # OPERATOR REQUEST 2026-12-23: the repositories without a session of their own that this one looks after.
    "looked_after": looked_after.collect,
}
