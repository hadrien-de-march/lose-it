"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import importlib
import json
from types import ModuleType

from codex_own_pr._st_locks import (
    _excluded_watch_refs_path,
    _legacy_excluded_watch_refs_path,
    _read_legacy_line_list,
    _watch_override_provenance_path,
    _watch_override_refs_path,
    _write_legacy_line_list,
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


def _seam() -> ModuleType:
    """``codex_own_pr.state``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr.state")


def read_excluded_watch_refs(state_dir: str) -> list[int]:
    """Read the list of explicitly excluded PR numbers."""
    refs: set[int] = set()

    data = _read_json(_excluded_watch_refs_path(state_dir))
    if isinstance(data, list):
        refs.update(int(x) for x in data)

    refs.update(
        _read_legacy_line_list(_legacy_excluded_watch_refs_path(state_dir))
    )
    return sorted(refs)


def write_excluded_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Write the excluded watch refs list atomically."""
    normalized = sorted(set(refs))
    _atomic_write_json(_excluded_watch_refs_path(state_dir), normalized)
    _write_legacy_line_list(
        _legacy_excluded_watch_refs_path(state_dir), normalized
    )


def add_excluded_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Add PR numbers to the excluded watch list (deduplicated)."""
    with acquire_watch_state_lock(state_dir):
        existing = set(read_excluded_watch_refs(state_dir))
        existing.update(refs)
        _seam().write_excluded_watch_refs(state_dir, sorted(existing))


def remove_excluded_watch_refs(state_dir: str, refs: list[int]) -> None:
    """Remove PR numbers from the excluded watch list."""
    with acquire_watch_state_lock(state_dir):
        existing = set(read_excluded_watch_refs(state_dir))
        existing -= set(refs)
        _seam().write_excluded_watch_refs(state_dir, sorted(existing))


_WATCH_OVERRIDE_SOURCE_MANUAL = "manual"


_WATCH_OVERRIDE_SOURCE_SUPERVISOR = "supervisor-assignment"


_TRUSTED_WATCH_OVERRIDE_SOURCES = frozenset(
    {_WATCH_OVERRIDE_SOURCE_MANUAL, _WATCH_OVERRIDE_SOURCE_SUPERVISOR}
)


def _read_raw_watch_override_refs(state_dir: str) -> list[int]:
    """Read raw override refs, including untrusted legacy entries.

    This state participates in authorization read-modify-write transactions,
    so malformed or wrong-shaped content must fail loudly instead of becoming
    an empty set that a later writer would persist over valid authority.
    """
    path = _watch_override_refs_path(state_dir)
    try:
        data = _read_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"{path} is unreadable or malformed ({type(exc).__name__}: {exc})"
        ) from exc
    if data is None:
        return []
    if not isinstance(data, list):
        raise ValueError(
            f"{path} must contain a JSON array of integer PR refs; "
            f"got {type(data).__name__}"
        )
    refs: set[int] = set()
    for raw_ref in data:
        if type(raw_ref) is not int:
            raise ValueError(
                f"{path} contains a non-integer PR ref: {raw_ref!r}"
            )
        refs.add(raw_ref)
    return sorted(refs)


def _read_watch_override_provenance(state_dir: str) -> dict[int, str]:
    """Read explicit override provenance, failing loudly on unknown sources."""
    path = _watch_override_provenance_path(state_dir)
    try:
        data = _read_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(
            f"{path} is unreadable or malformed ({type(exc).__name__}: {exc})"
        ) from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    provenance: dict[int, str] = {}
    for raw_ref, raw_source in data.items():
        ref, source = _provenance_entry(path, raw_ref, raw_source)
        provenance[ref] = source
    return provenance


def _provenance_entry(path: str, raw_ref: str, raw_source: object) -> tuple[int, str]:
    try:
        ref = int(raw_ref)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"{path} contains a non-integer PR ref: {raw_ref!r}"
        ) from exc
    if not isinstance(raw_source, str):
        raise ValueError(
            f"{path} contains an invalid source for PR #{ref}: "
            f"{raw_source!r}; expected a string"
        )
    if raw_source not in _TRUSTED_WATCH_OVERRIDE_SOURCES:
        raise ValueError(
            f"{path} contains an unknown source for PR #{ref}: "
            f"{raw_source!r}"
        )
    return ref, raw_source


def _write_raw_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    normalized = sorted(set(refs))
    _atomic_write_json(_watch_override_refs_path(state_dir), normalized)


def _write_watch_override_provenance(
    state_dir: str, provenance: dict[int, str]
) -> None:
    normalized = {
        str(ref): provenance[ref]
        for ref in sorted(provenance)
    }
    _atomic_write_json(_watch_override_provenance_path(state_dir), normalized)


def read_watch_override_refs(state_dir: str) -> list[int]:
    """Read provenance-backed refs authorized to cross the owner boundary.

    Raw refs created by the historical ultramerge discovery path have no
    provenance and fail closed. An excluded ref also fails closed so a crash
    before an explicit authorization clears its exclusion cannot grant access.
    """
    raw_refs = set(_read_raw_watch_override_refs(state_dir))
    provenance_refs = set(_read_watch_override_provenance(state_dir))
    excluded_refs = set(read_excluded_watch_refs(state_dir))
    return sorted((raw_refs & provenance_refs) - excluded_refs)


def write_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Write raw override refs without manufacturing trusted provenance.

    Retained for compatibility and migration tests. New authorization must use
    a source-specific helper below.
    """
    normalized = set(refs)
    provenance = _read_watch_override_provenance(state_dir)
    _seam()._write_watch_override_provenance(
        state_dir,
        {ref: source for ref, source in provenance.items() if ref in normalized},
    )
    # Removal writes provenance first. A crash before the raw write leaves an
    # untrusted raw residue, never orphaned trusted provenance that a later
    # legacy add could reactivate.
    _seam()._write_raw_watch_override_refs(state_dir, sorted(normalized))


def add_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Add raw legacy-compatible refs without authorizing owner bypass."""
    with acquire_watch_state_lock(state_dir):
        prior_raw = set(_read_raw_watch_override_refs(state_dir))
        existing = set(prior_raw)
        existing.update(refs)
        provenance = _read_watch_override_provenance(state_dir)
        # Preserve provenance only for refs that were already raw before this
        # legacy add. An orphaned source left by an older interrupted removal
        # must not authorize a newly re-added raw ref.
        _seam()._write_watch_override_provenance(
            state_dir,
            {ref: source for ref, source in provenance.items() if ref in prior_raw},
        )
        _seam()._write_raw_watch_override_refs(state_dir, sorted(existing))


def _add_trusted_watch_override_refs(
    state_dir: str,
    refs: list[int],
    *,
    source: str,
    clear_existing_exclusions: bool,
) -> None:
    if source not in _TRUSTED_WATCH_OVERRIDE_SOURCES:
        raise ValueError(f"unsupported watch override provenance source: {source!r}")
    normalized = set(refs)
    with acquire_watch_state_lock(state_dir):
        watched = set(read_watch_refs(state_dir))
        excluded = set(read_excluded_watch_refs(state_dir))
        raw_overrides = set(_read_raw_watch_override_refs(state_dir))
        provenance = _read_watch_override_provenance(state_dir)

        watched.update(normalized)
        raw_overrides.update(normalized)
        for ref in normalized:
            provenance[ref] = source
        if clear_existing_exclusions:
            excluded -= normalized

        # Explicit authorization clears exclusion last. Reconciliation-only
        # registration rewrites the unchanged exclusion last. In both cases,
        # readers intersect provenance with non-excluded raw refs and fail
        # closed throughout every intermediate state.
        write_watch_refs(state_dir, sorted(watched))
        _seam()._write_raw_watch_override_refs(state_dir, sorted(raw_overrides))
        _seam()._write_watch_override_provenance(state_dir, provenance)
        _seam().write_excluded_watch_refs(state_dir, sorted(excluded))


def add_manual_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Atomically watch refs, authorize them, and clear prior exclusions."""
    _add_trusted_watch_override_refs(
        state_dir,
        refs,
        source=_WATCH_OVERRIDE_SOURCE_MANUAL,
        clear_existing_exclusions=True,
    )


def add_supervisor_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Explicitly authorize supervisor refs and clear prior exclusions."""
    _add_trusted_watch_override_refs(
        state_dir,
        refs,
        source=_WATCH_OVERRIDE_SOURCE_SUPERVISOR,
        clear_existing_exclusions=True,
    )


def register_supervisor_watch_override_refs(state_dir: str, refs: list[int]) -> None:
    """Register supervisor provenance without clearing an operator stop.

    Periodic all-open reconciliation calls this idempotently. Existing
    exclusions from max-runs retirement or ``daemon watch remove`` remain
    dominant; only an explicit ``add_supervisor_watch_override_refs`` retry may
    clear them.
    """
    _add_trusted_watch_override_refs(
        state_dir,
        refs,
        source=_WATCH_OVERRIDE_SOURCE_SUPERVISOR,
        clear_existing_exclusions=False,
    )


def _write_reconciled_watch_state(
    state_dir: str, raw_overrides: set[int], provenance: dict[int, str], watched: set[int], excluded: set[int]
) -> None:
    # Remove raw authorization first; every intermediate crash state is
    # untrusted by the raw/provenance/non-excluded intersection.
    _seam()._write_raw_watch_override_refs(state_dir, sorted(raw_overrides))
    _seam()._write_watch_override_provenance(state_dir, provenance)
    write_watch_refs(state_dir, sorted(watched))
    _seam().write_excluded_watch_refs(state_dir, sorted(excluded))


def reconcile_foreign_ultramerge_watch_refs(
    state_dir: str, refs: list[int]
) -> tuple[list[int], list[int], list[int]]:
    """Reconcile foreign ultramerge refs without erasing explicit authority.

    Returns ``(auto_excluded, legacy_untrusted, trusted_overrides)``. Raw
    overrides without manual or supervisor provenance fail closed. A
    provenance-backed excluded ref is the recoverable intermediate state left
    if explicit authorization wrote provenance but crashed before its final
    exclusion-clear write. Reconciliation preserves that provenance but keeps
    exclusion dominant until the explicit authorizer retries the final write.
    """
    foreign = set(refs)
    with acquire_watch_state_lock(state_dir):
        watched = set(read_watch_refs(state_dir))
        excluded = set(read_excluded_watch_refs(state_dir))
        raw_overrides = set(_read_raw_watch_override_refs(state_dir))
        provenance = _read_watch_override_provenance(state_dir)
        provenance_backed_overrides = foreign & raw_overrides & set(provenance)
        trusted_overrides = provenance_backed_overrides - excluded
        # Exclusion controls whether provenance-backed authority is effective;
        # it does not invalidate the provenance itself. The trusted writer
        # deliberately clears exclusion last, so a crash after provenance is
        # written must remain fail-closed without becoming destructive legacy
        # cleanup. An explicit authorizer retry completes the transaction.
        legacy_untrusted = (foreign & raw_overrides) - provenance_backed_overrides
        auto_excluded = foreign - raw_overrides

        watched -= foreign - trusted_overrides
        watched.update(trusted_overrides)
        raw_overrides -= legacy_untrusted
        provenance = {ref: source for ref, source in provenance.items() if ref in raw_overrides}
        excluded.update(foreign - trusted_overrides)

        _write_reconciled_watch_state(state_dir, raw_overrides, provenance, watched, excluded)

    return (
        sorted(auto_excluded),
        sorted(legacy_untrusted),
        sorted(trusted_overrides),
    )
