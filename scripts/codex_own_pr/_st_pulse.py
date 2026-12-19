"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import importlib
import os
from dataclasses import asdict
from types import ModuleType

from codex_own_pr._st_config import (
    DaemonConfig,
)
from codex_own_pr._st_scope import (
    _atomic_write_json,
    _read_json,
)
from codex_own_pr._st_watchlock import (
    acquire_watch_state_lock,
    read_watch_refs,
    write_watch_refs,
)
from codex_own_pr._st_watchrefs import (
    _read_raw_watch_override_refs,
    _read_watch_override_provenance,
    read_excluded_watch_refs,
)


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def reconcile_owned_ultramerge_watch_refs(
    state_dir: str, refs: list[int]
) -> tuple[list[int], list[int]]:
    """Atomically auto-watch owned refs and clean unprovenanced overrides.

    Returns ``(newly_observed, legacy_untrusted)``. Owner-matching watches stay
    active even when their unnecessary historical raw override is removed.
    """
    owned = set(refs)
    with acquire_watch_state_lock(state_dir):
        watched = set(read_watch_refs(state_dir))
        excluded = set(read_excluded_watch_refs(state_dir))
        raw_overrides = set(_read_raw_watch_override_refs(state_dir))
        provenance = _read_watch_override_provenance(state_dir)

        newly_observed = owned - watched
        legacy_overlap = (owned & raw_overrides) - set(provenance)
        watched.update(owned)
        excluded -= owned
        raw_overrides -= legacy_overlap
        provenance = {
            ref: source
            for ref, source in provenance.items()
            if ref in raw_overrides
        }

        _seam()._write_raw_watch_override_refs(state_dir, sorted(raw_overrides))
        _seam()._write_watch_override_provenance(state_dir, provenance)
        write_watch_refs(state_dir, sorted(watched))
        _seam().write_excluded_watch_refs(state_dir, sorted(excluded))

    return sorted(newly_observed), sorted(legacy_overlap)


def remove_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Remove PR numbers from raw and provenance override state."""
    with acquire_watch_state_lock(state_dir):
        raw_overrides = set(_read_raw_watch_override_refs(state_dir))
        raw_overrides -= set(refs)
        provenance = _read_watch_override_provenance(state_dir)
        provenance = {
            ref: source
            for ref, source in provenance.items()
            if ref in raw_overrides
        }
        # Provenance is the authority-bearing half of the intersection, so
        # remove it first. A crash before the raw write leaves only an untrusted
        # raw residue and cannot be revived by the legacy add helper.
        _seam()._write_watch_override_provenance(state_dir, provenance)
        _seam()._write_raw_watch_override_refs(state_dir, sorted(raw_overrides))


def _pulse_path(state_dir: str) -> str:
    return os.path.join(state_dir, "last_pulse")


def write_pulse(state_dir: str) -> None:
    """Write ISO timestamp pulse file."""
    from datetime import UTC, datetime

    ts = datetime.now(tz=UTC).isoformat()
    parent = os.path.dirname(_pulse_path(state_dir))
    os.makedirs(parent, exist_ok=True)
    _atomic_write_json(_pulse_path(state_dir), {"pulse": ts})


def _config_path(state_dir: str) -> str:
    return os.path.join(state_dir, "config.json")


def read_config(state_dir: str) -> DaemonConfig:
    """Read daemon config from disk. Returns defaults if missing."""
    data = _read_json(_config_path(state_dir))
    if data is None:
        return DaemonConfig()
    config = DaemonConfig()
    for key in asdict(config):
        if key in data:
            setattr(config, key, data[key])
    return config


def write_config(state_dir: str, config: DaemonConfig) -> None:
    """Write daemon config atomically."""
    _atomic_write_json(_config_path(state_dir), asdict(config))
