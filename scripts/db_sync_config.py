"""The `db_sync` block of `.hstack.yaml`, parsed or loudly refused.

Its own module because `db-sync-agent.py` crossed the 400-line cap, and along the
seam that was already there: everything here runs ONCE, before any byte moves,
and answers "is this configuration meaningful". The tick loop that remains
answers "what should happen now", and needs none of this to be tested.

The refusals are the point. An agent that reads a malformed budget as
"unlimited", or a dataset with no engine as "skip this one", runs to completion
and reports success while replicating nothing — which is the failure mode this
whole subsystem exists to make impossible.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class DatasetConfig:
    """One dataset this host replicates."""

    name: str
    engine: str
    budget_bytes_per_hour: int | None = None
    # The dataset's engine-specific block, passed to the adapter untouched. The
    # agent must not learn what a conninfo or a sidecar is.
    options: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentConfig:
    datasets: tuple[DatasetConfig, ...]
    metered: bool = False
    allow_seed_on_metered: bool = False


def _parse_dataset(entry: object) -> DatasetConfig:
    """One dataset entry, or a refusal naming what is wrong with it.

    Its own function because `load_config` reached the 30-line cap. A malformed
    budget is REFUSED rather than silently read as unlimited: `"1000"` is a
    plausible thing to write and reading it as "no limit" turns a bound the
    operator asked for into no bound at all (round 1 of hstack#1774).
    """
    if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
        raise SystemExit(f"db-sync-agent: each dataset needs a `name`. Got {entry!r}.")
    name = entry["name"]
    engine = entry.get("engine")
    if not isinstance(engine, str):
        raise SystemExit(
            f"db-sync-agent: dataset {name!r} declares no `engine`, so no adapter can be chosen "
            f"for it. Name the engine it uses."
        )
    limit = entry.get("budget_bytes_per_hour")
    # POSITIVE: a budget of 0 was accepted and then skipped every tick as an
    # idle wait that never ends (round 6 of hstack#1774). Omit it for unlimited.
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
        raise SystemExit(
            f"db-sync-agent: dataset {name!r} has budget_bytes_per_hour={limit!r}, which is not "
            f"a positive whole number of bytes. 0 would never replicate; omit the key for no limit, "
            f"and reading a malformed value as unlimited would turn a bound into none."
        )
    options = entry.get("options", {})
    if not isinstance(options, dict):
        # Refused, not dropped to {}: the adapter would then blame a missing key
        # inside a block that is not a mapping at all (round 7 of hstack#1774).
        raise SystemExit(f"db-sync-agent: dataset {name!r} has options={options!r}, which is not a mapping.")
    return DatasetConfig(name, engine, limit, options)


def load_config(raw: object) -> AgentConfig:
    """The `db_sync` block of `.hstack.yaml`, or a loud refusal.

    A consumer that declares no block gets no datasets and a clean exit — the
    agent is opt-in. A block that IS declared and is malformed is an error,
    because the alternative is an agent that runs, replicates nothing, and
    reports success.
    """
    if raw is None:
        return AgentConfig(datasets=())
    if not isinstance(raw, dict):
        raise SystemExit(f"db-sync-agent: `db_sync` must be a mapping when set. Got {raw!r}.")
    entries = raw.get("datasets", [])
    if not isinstance(entries, list):
        raise SystemExit(f"db-sync-agent: `db_sync.datasets` must be a list. Got {entries!r}.")
    datasets = [_parse_dataset(entry) for entry in entries]
    names = [dataset.name for dataset in datasets]
    duplicated = sorted({name for name in names if names.count(name) > 1})
    if duplicated:
        # One status entry per NAME: a second dataset of the same name silently
        # overwrote the first's, degraded or not (round 7 of hstack#1774).
        raise SystemExit(f"db-sync-agent: dataset names must be unique; {duplicated} appear more than once.")
    return AgentConfig(
        datasets=tuple(datasets),
        metered=_flag(raw, "metered"),
        allow_seed_on_metered=_flag(raw, "allow_seed_on_metered"),
    )


def _flag(raw: dict[str, object], key: str) -> bool:
    """A real YAML boolean, or absent for false -- never a coerced string.

    `bool("false")` is True, so a quoted `allow_seed_on_metered: "false"` turned
    full seeds ON over a metered link (round 5 of hstack#1774). Refused by name,
    exactly as a quoted budget already is.
    """
    value = raw.get(key, False)
    if not isinstance(value, bool):
        raise SystemExit(
            f"db-sync-agent: `db_sync.{key}` is {value!r}, which is not true or false. A quoted "
            f"or numeric value is refused rather than guessed at: guessing wrong here decides "
            f"whether a full copy crosses a metered link."
        )
    return value
