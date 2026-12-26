"""Read the board's rendered policy from ``scripts/check_platform/config.json``.

``hstack sync`` writes that file from the optional ``check_platform:`` block of ``.hstack.yaml``
(``hstack.check_platform_policy``). It carries every value of the board that differs per consumer: the display time
zone, where the cache lives, the PR-lane bound, which check rows are review or control plumbing, the freshness
watchdog's workflow and label, and the optional fleet reader. What the deploy-evidence group already renders (the
repository, the branch, the Phase 0 budget, the quality workflow) is read from ``scripts/deploy_evidence_config.json``
instead, so the two can never disagree.

The reader is strict: a missing file, another schema version, a missing key or
a value of the wrong type RAISES naming the file and the key.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from check_platform.consumer_config import Consumer as Consumer
from check_platform.consumer_config import LookedAfter, read_consumers, read_responsible_for
from check_platform.declared_sections import DeclaredSection, read_sections
from check_platform.gate_starvation_config import GateStarvation, read_gate_starvation
from check_platform.room_listener_config import RoomListener, read_owner_members, read_room_listeners
from disk_runway_format import MAX_HOURS

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"
SCHEMA_VERSION = 1
_TEXT_KEYS = ("timezone", "state_dir", "state_dir_env", "cost_snapshot_dir", "review_check",
              "freshness_issue_label", "shard_wall_workflow", "branch_verdict_context")
COST_SCOPES = ("owner", "repo", "none")
SHARD_WALL_MODES = ("suite-shards", "single-job")
_NUMBER_KEYS = ("pr_lane_bound_seconds", "freshness_max_age_hours", "quality_commit_limit", "proof_commit_ceiling")


class BoardConfigError(RuntimeError):
    """The rendered board config is missing, malformed, or from another schema version."""


#: What a render older than hstack#4383 means by "no innovation_globs key".
DEFAULT_INNOVATION_GLOBS: tuple[str, ...] = ("scripts/*.py", "scripts/*.sh", ".github/workflows/*",
                                             ".claude/commands/*")


#: What a ``daemons`` entry grades (hstack#4408): the merge janitor's ticks, or another unit's exit and result.
DAEMON_KINDS = ("merge-janitor", "unit")


@dataclass(frozen=True)
class Daemon:
    """One launchd unit the ``daemons`` section grades (``check_platform.daemons``)."""

    label: str
    kind: str
    #: The log the unit writes: an absolute or ``~/`` path.
    log: str
    #: ``merge-janitor``: its ``StartInterval``; a finished tick older than 3 of them FAILs. ``None`` for a unit.
    interval_seconds: int | None = None
    #: ``unit``: the regular expression its result lines match. ``None`` for the merge janitor.
    result_pattern: str | None = None
    #: ``unit``, optional: the line that names what a FAIL is about (``daemons.detail_since_success``).
    detail_pattern: str | None = None


@dataclass(frozen=True)
class BoardConfig:
    """The rendered ``check_platform:`` policy; ``docs/check_platform.md`` describes each key."""

    timezone: str  #: IANA zone every instant is printed in.
    state_dir: str  #: Directory holding the board's ``cache.json`` (``~`` expands where it is used).
    state_dir_env: str  #: Environment variable that overrides ``state_dir`` for one run.
    cost_snapshot_dir: str  #: Directory of the platform-cost snapshot store the ``cost`` section mirrors.
    #: Whose cost the ``cost`` section grades: ``owner`` (the whole shared store), ``repo`` (this repository's rows
    #: only) or ``none`` (every row NA). A config rendered before hstack#3420 has no key and reads ``owner``.
    cost_scope: str
    #: A PR test lane at or over this job wall breaks the ``ci`` target.
    pr_lane_bound_seconds: int
    #: Check rows that are review or control plumbing, never test lanes.
    control_checks: tuple[str, ...]
    #: The review check whose job wall the informational latency row reports.
    review_check: str
    #: The freshness watchdog workflow; ``None`` when the consumer declared none (``null``): its two rows are NA.
    freshness_workflow: str | None
    freshness_issue_label: str
    #: The freshness watchdog's newest run is late past this age.
    freshness_max_age_hours: int
    shard_wall_workflow: str
    #: The commit status the quality workflow stamps on a commit it fully verified.
    branch_verdict_context: str
    #: How many newest first-parent commits the exact-quality lookup examines.
    quality_commit_limit: int
    #: The most first-parent commits the proof-window walk reads (``check_platform.proof_walk``).
    proof_commit_ceiling: int
    #: Argv of the optional production fleet reader (``--live``); empty = no such reader.
    fleet_command: tuple[str, ...]
    #: CPUs the host's compute pool must keep reserved; ``None`` (a config rendered before this key has none): no row.
    host_pool_min_reserve_cpu: int | None = None
    #: The labels review and static-quality jobs ask for; empty (a config rendered before this key has none): no row.
    review_listener_labels: tuple[str, ...] = ()
    review_listener_name_patterns: tuple[str, ...] = ()  #: the only runners that row counts, by name; empty: any name
    #: The universal pool scaler's served ledger (hstack#3839 phase 5); ``None`` (unset, or a config rendered before
    #: this key): the queue-wait row is NA.
    pool_served_ledger: str | None = None
    pool_member_ledger: str | None = None  #: a consumer's read of that ledger: only its own queue wait and blind rows
    #: A pool member whose p90 queue wait is past this many seconds WARNs.
    pool_queue_wait_warn_seconds: int = 600
    pool_tier_wait_quality_seconds: int = 120  #: the quality tier's p90 pool wait bound (hstack#4715 P4)
    pool_tier_wait_warn_seconds: int = 600  #: every other tier's p90 pool wait bound (hstack#4715 P4)
    pool_idle_beside_queue_warn_hours: int = 2  #: runner-hours a day idle beside a queue past which the row WARNs
    pool_app_coverage: object = None  #: the scaler's App coverage declaration, read by its row; None: no pool
    medium_inflow: object = None  #: the MEDIUM rows' policy, read by them; None: an older render
    #: The pool mirror stage stamp (hstack#4711), rendered only while ``linux_runners.pool_mirror`` is on; ``None``:
    #: the ``ci_pool_mirror_tag`` row is NA.
    pool_mirror_stamp: str | None = None
    #: The pool image builder's record (hstack#4711 row 5), rendered only while ``build_image`` is on; ``None``: the
    #: row grades the stamp alone.
    pool_mirror_image_record: str | None = None
    #: The ``consumers`` section's trusted hstack source may have been fetched this many hours ago; older WARNs.
    trusted_source_max_age_hours: int = 24
    #: EUR per hour of each server type the pool's scaler buys (``linux_runners.price_table_eur_per_hour``), for the
    #: spend-per-member row (hstack#4121); empty (no ``linux_runners``, or a config rendered before this key).
    pool_prices_eur_per_hour: Mapping[str, Decimal] = field(default_factory=dict)
    #: What ``shard_wall_workflow`` is: ``suite-shards`` (the group's partition check) or ``single-job`` (one job
    #: whose ``timeout-minutes`` is the bound). A config rendered before hstack#3961 has no key and reads
    #: ``suite-shards``.
    shard_wall_mode: str = "suite-shards"
    shard_wall_publish: str = "issue"
    cost_weekly_publish: str = "issue"
    #: The consumers graded from here (hstack#4383); empty: the board grades only its own repository.
    consumers: tuple[Consumer, ...] = ()
    responsible_for: tuple[LookedAfter, ...] = ()  #: the repositories this one looks after; empty: one NA row
    #: Consumer-only files whose functions the innovation census counts, and the globs it leaves out.
    innovation_globs: tuple[str, ...] = DEFAULT_INNOVATION_GLOBS
    innovation_exclude: tuple[str, ...] = ()
    #: The repository's own board: exact once-canonical paths it took over and still uses (hstack#4452).
    kept_retired: tuple[str, ...] = ()
    #: The launchd units the ``daemons`` section grades (hstack#4408); empty (or an older render): one NA row.
    daemons: tuple[Daemon, ...] = ()
    #: A ready PR head with no PR CI run this many minutes after it appeared FAILs (hstack#4631).
    pr_no_run_bound_minutes: int = 30
    #: The workflow file whose PR-event runs count as a head's CI run (hstack#4631).
    pr_ci_workflow: str = "ci.yml"
    #: The disk-runway ledger ``scripts/disk_runway_record.py`` appends (hstack#4684); ``None``: the row is NA.
    disk_runway_ledger: str | None = None
    disk_runway_warn_hours: int = 24  #: a runway to the floor under this many hours WARNs (``_fail_hours``: FAILs)
    disk_runway_fail_hours: int = 6
    review_high_under_min_pr_lines: int = 400  #: a rung's low HIGH rate is graded on PRs this large (hstack#4783)
    section_deadline_seconds: int = 900  #: past it a section reads one UNKNOWN row (hstack#6443); 900 s: hstack#6447
    room_listeners: tuple[RoomListener, ...] = ()  #: the agent-room listeners the host section grades; empty: NA
    programme_ping_owners: tuple[tuple[str, str], ...] = ()  #: the stall ping's (plan owner, room member) pairs
    gate_starvation: GateStarvation | None = None  #: the scaler log and gate kinds of the starvation rows; None: NA
    sections: tuple[DeclaredSection, ...] = ()  #: the repository's own sections; empty: the built-in ones only


def _read_json(path: Path) -> dict[str, object]:
    try:
        payload: object = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BoardConfigError(
            f"cannot read the check-platform config {path}: {exc}. It is written by `hstack sync` with "
            "`templates.deploy_evidence: true`."
        ) from exc
    except json.JSONDecodeError as exc:
        raise BoardConfigError(f"{path} is not JSON: {exc}. Re-run `hstack sync`.") from exc
    if not isinstance(payload, dict):
        raise BoardConfigError(f"{path}: top level must be an object, got {type(payload).__name__}")
    return {str(key): value for key, value in payload.items()}


def _field(payload: dict[str, object], key: str, kind: type, path: Path) -> object:
    if key not in payload:
        raise BoardConfigError(f"{path} has no {key!r}: it was rendered by an older hstack. Re-run `hstack sync`.")
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, kind):
        raise BoardConfigError(f"{path}: {key!r} must be a {kind.__name__}, got {value!r}")
    return value


def _optional_text(payload: dict[str, object], key: str, path: Path) -> str | None:
    """A text key the policy may render as ``null`` (hstack#3338); a missing key still names the stale render."""
    if key in payload and payload[key] is None:
        return None
    return str(_field(payload, key, str, path))


def _cost_scope(payload: dict[str, object], path: Path) -> str:
    """``owner`` | ``repo`` | ``none``; an absent key (a render older than hstack#3420) is ``owner``."""
    value = payload.get("cost_scope", "owner")
    if value not in COST_SCOPES:
        raise BoardConfigError(f"{path}: 'cost_scope' must be one of {list(COST_SCOPES)}, got {value!r}")
    return str(value)


def _shard_wall_mode(payload: dict[str, object], path: Path) -> str:
    """``suite-shards`` | ``single-job``; an absent key (a render older than hstack#3961) is ``suite-shards``."""
    value = payload.get("shard_wall_mode", "suite-shards")
    if value not in SHARD_WALL_MODES:
        raise BoardConfigError(f"{path}: 'shard_wall_mode' must be one of {list(SHARD_WALL_MODES)}, got {value!r}")
    return str(value)


def _publish(payload: dict[str, object], key: str, path: Path) -> str:
    value = payload.get(key, "issue")
    if value not in ("issue", "page"):
        raise BoardConfigError(f"{path}: {key!r} must be 'issue' or 'page', got {value!r}")
    return str(value)


def _names(payload: dict[str, object], key: str, path: Path) -> tuple[str, ...]:
    value = _field(payload, key, list, path)
    assert isinstance(value, list)
    if not all(isinstance(item, str) and item for item in value):
        raise BoardConfigError(f"{path}: {key!r} must be a list of non-empty strings, got {value!r}")
    return tuple(str(item) for item in value)


def _reserve_floor(payload: dict[str, object], path: Path) -> int | None:
    value = payload.get("host_pool_min_reserve_cpu")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BoardConfigError(f"{path}: host_pool_min_reserve_cpu must be a positive integer or absent, got {value!r}")
    return value


def _pool_prices(payload: dict[str, object], path: Path) -> dict[str, Decimal]:
    """``pool_prices_eur_per_hour``: server type to a positive EUR price; absent is none (an older render)."""
    raw = payload.get("pool_prices_eur_per_hour", {})
    if not isinstance(raw, dict):
        raise BoardConfigError(f"{path}: pool_prices_eur_per_hour must be an object, got {raw!r}")
    prices: dict[str, Decimal] = {}
    for server_type, price in raw.items():
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            raise BoardConfigError(f"{path}: pool_prices_eur_per_hour[{server_type!r}] must be a positive number, "
                                   f"got {price!r}")
        prices[str(server_type)] = Decimal(str(price))
    return prices


def _positive_int(payload: dict[str, object], key: str, path: Path) -> int:
    """A positive integer key a render older than the key lacks: absent reads the :class:`BoardConfig` default."""
    value = payload.get(key, getattr(BoardConfig, key))
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise BoardConfigError(f"{path}: {key} must be a positive integer or absent, got {value!r}")
    return value


def _pr_ci_workflow(payload: dict[str, object], path: Path) -> str:
    """A workflow file name; absent (a render older than hstack#4631) is ``ci.yml``."""
    value = payload.get("pr_ci_workflow", BoardConfig.pr_ci_workflow)
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.ya?ml", value):
        raise BoardConfigError(f"{path}: pr_ci_workflow must be a workflow file name or absent, got {value!r}")
    return value


def _daemon(item: dict[object, object], path: Path) -> Daemon:
    """One entry of the RENDERED ``daemons`` list, never the ``.hstack.yaml`` knob itself.

    ``hstack sync`` resolved the knob's defaults (``kind: unit``, the default ``result_pattern``) and checked
    the pattern when it wrote this file (``hstack.check_platform_daemons``), so every field is explicit here
    and a missing one is a defect of the file. The pattern is compiled again (#4437): a hand-edited render then
    fails at load, naming its entry, instead of turning into an UNKNOWN row at grading time.
    """
    label, kind, log = item.get("label"), item.get("kind"), item.get("log")
    interval, pattern = item.get("interval_seconds"), item.get("result_pattern")
    valid = (isinstance(label, str) and bool(label) and kind in DAEMON_KINDS and isinstance(log, str) and bool(log)
             and (interval is None or (isinstance(interval, int) and not isinstance(interval, bool) and interval > 0))
             and (pattern is None or isinstance(pattern, str)))
    janitor = kind == "merge-janitor"
    if not valid or janitor != (interval is not None) or janitor == (pattern is not None):
        raise BoardConfigError(f"{path}: a 'daemons' entry needs a text 'label' and 'log', a 'kind' of "
                               f"{list(DAEMON_KINDS)}, an 'interval_seconds' for a merge-janitor only and a "
                               f"'result_pattern' for a unit only; got {item!r}")
    if isinstance(pattern, str):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise BoardConfigError(f"{path}: the 'daemons' entry {label!r} has a 'result_pattern' {pattern!r} "
                                   f"that is not a regular expression ({exc})") from exc
    return Daemon(str(label), str(kind), str(log), interval if isinstance(interval, int) else None,
                  pattern if isinstance(pattern, str) else None, _detail_pattern(item, path))


def _detail_pattern(item: dict[object, object], path: Path) -> str | None:
    """A unit's optional ``detail_pattern``; absent (a render older than it, or none declared) is none."""
    detail = item.get("detail_pattern")
    if detail is None:
        return None
    if not isinstance(detail, str) or not detail or item.get("kind") != "unit":
        raise BoardConfigError(f"{path}: the 'daemons' entry {item.get('label')!r} has a 'detail_pattern' "
                               f"{detail!r}: it must be a non-empty regular expression of a 'unit' entry")
    try:
        re.compile(detail)
    except re.error as exc:
        raise BoardConfigError(f"{path}: the 'daemons' entry {item.get('label')!r} has a 'detail_pattern' "
                               f"{detail!r} that is not a regular expression ({exc})") from exc
    return detail


def _daemons(payload: dict[str, object], path: Path) -> tuple[Daemon, ...]:
    """``daemons``: a list of unit objects; absent (a render older than hstack#4408) is none."""
    raw = payload.get("daemons", [])
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise BoardConfigError(f"{path}: 'daemons' must be a list of objects, got {raw!r}")
    return tuple(_daemon(item, path) for item in raw)


def _pool_and_consumer_knobs(payload: dict[str, object], path: Path) -> dict[str, object]:
    """The pool, ``consumers``, ``daemons``, runless-head, disk-runway and room knobs; an older render has none."""
    return {
        "pool_prices_eur_per_hour": _pool_prices(payload, path),
        **{key: _positive_int(payload, key, path) for key in (
            "pool_tier_wait_quality_seconds", "pool_tier_wait_warn_seconds", "trusted_source_max_age_hours",
            "pr_no_run_bound_minutes", "review_high_under_min_pr_lines", "section_deadline_seconds",
            "pool_idle_beside_queue_warn_hours")},
        **{key: payload.get(key) for key in ("pool_app_coverage", "medium_inflow")},
        **{key: _optional_text(payload, key, path) if key in payload else None
           for key in ("pool_mirror_stamp", "pool_mirror_image_record", "pool_member_ledger")},
        "consumers": read_consumers(payload, path, BoardConfigError),
        "responsible_for": read_responsible_for(payload, path, BoardConfigError),
        "innovation_globs": _names(payload, "innovation_globs", path)
        if "innovation_globs" in payload else DEFAULT_INNOVATION_GLOBS,
        **{key: _names(payload, key, path) if key in payload else () for key in (
            "innovation_exclude", "kept_retired", "review_listener_labels", "review_listener_name_patterns")},
        "daemons": _daemons(payload, path), "room_listeners": read_room_listeners(payload, path, BoardConfigError),
        "programme_ping_owners": read_owner_members(payload, path, BoardConfigError),
        "gate_starvation": read_gate_starvation(payload, path, BoardConfigError),
        "sections": read_sections(payload, path, BoardConfigError),
        "pr_ci_workflow": _pr_ci_workflow(payload, path), **_disk_runway_knobs(payload, path),
    }


#: The input contract's closed range for a runway knob: one year of hours. One source, the writer's
#: ``disk_runway_format.MAX_HOURS``, so the board and the writer cannot drift apart.
DISK_RUNWAY_MAX_HOURS = MAX_HOURS


def _runway_hours(payload: dict[str, object], key: str, path: Path) -> int:
    """A runway knob in hours: 1..:data:`DISK_RUNWAY_MAX_HOURS`, so every value the row compares or prints is finite."""
    value = _positive_int(payload, key, path)
    if value > DISK_RUNWAY_MAX_HOURS:
        raise BoardConfigError(f"{path}: {key} must be at most {DISK_RUNWAY_MAX_HOURS} hours, got {value!r}")
    return value


def _disk_runway_knobs(payload: dict[str, object], path: Path) -> dict[str, object]:
    """The ``host_disk_runway`` row's ledger and grades (hstack#4684); an older render has none: the row is NA."""
    warn = _runway_hours(payload, "disk_runway_warn_hours", path)
    fail = _runway_hours(payload, "disk_runway_fail_hours", path)
    if fail >= warn:
        raise BoardConfigError(f"{path}: disk_runway_fail_hours ({fail}) must be under disk_runway_warn_hours ({warn})")
    return {"disk_runway_ledger": _disk_runway_ledger(payload, path), "disk_runway_warn_hours": warn,
            "disk_runway_fail_hours": fail}


def _disk_runway_ledger(payload: dict[str, object], path: Path) -> str | None:
    """The ledger path, absent or ``null`` for none; otherwise the rule the policy reader (``require_directory``)
    applies: absolute or ``~/``, no ``..`` segment, no shell metacharacter. A relative value is refused, never resolved:
    it would name a different ledger from each directory the board runs in."""
    ledger = _optional_text(payload, "disk_runway_ledger", path) if "disk_runway_ledger" in payload else None
    if ledger is not None and (not re.fullmatch(r"[A-Za-z0-9_~./-]+", ledger) or not ledger.startswith(("/", "~/"))
                               or ".." in ledger.split("/")):
        raise BoardConfigError(f"{path}: disk_runway_ledger must be an absolute path or start with '~/', without a "
                               f"'..' segment or a shell metacharacter, got {ledger!r}")
    return ledger


def load(path: Path = CONFIG_PATH) -> BoardConfig:
    """The rendered policy at ``path``; any defect raises :class:`BoardConfigError`."""
    payload = _read_json(path)
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise BoardConfigError(
            f"{path}: schema_version {payload.get('schema_version')!r} is not {SCHEMA_VERSION}; the board and its "
            "rendered config come from different hstack versions. Re-run `hstack sync`."
        )
    text = {key: str(_field(payload, key, str, path)) for key in _TEXT_KEYS}
    numbers = {key: int(str(_field(payload, key, int, path))) for key in _NUMBER_KEYS}
    return BoardConfig(
        **{key: _publish(payload, key, path) for key in ("shard_wall_publish", "cost_weekly_publish")},
        timezone=text["timezone"], state_dir=text["state_dir"], state_dir_env=text["state_dir_env"],
        cost_snapshot_dir=text["cost_snapshot_dir"], cost_scope=_cost_scope(payload, path), review_check=text["review_check"],
        freshness_workflow=_optional_text(payload, "freshness_workflow", path),
        freshness_issue_label=text["freshness_issue_label"],
        shard_wall_workflow=text["shard_wall_workflow"], shard_wall_mode=_shard_wall_mode(payload, path),
        branch_verdict_context=text["branch_verdict_context"],
        pr_lane_bound_seconds=numbers["pr_lane_bound_seconds"],
        freshness_max_age_hours=numbers["freshness_max_age_hours"],
        quality_commit_limit=numbers["quality_commit_limit"], proof_commit_ceiling=numbers["proof_commit_ceiling"],
        control_checks=_names(payload, "control_checks", path), fleet_command=_names(payload, "fleet_command", path),
        host_pool_min_reserve_cpu=_reserve_floor(payload, path),
        pool_served_ledger=_optional_text(payload, "pool_served_ledger", path)
        if "pool_served_ledger" in payload else None,
        pool_queue_wait_warn_seconds=_positive_int(payload, "pool_queue_wait_warn_seconds", path),
        **_pool_and_consumer_knobs(payload, path),
    )
