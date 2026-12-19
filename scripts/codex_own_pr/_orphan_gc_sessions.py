"""Supervisor-session walking for orphan-GC: which supervised child PIDs are orphans.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap). The live-process probes
(``_pid_alive_as_codex_loop`` / ``_pid_alive_as_multi_agent_supervisor``) stay in
``_orphan_gc`` because tests monkeypatch them there; its thin wrappers look them
up at call time and inject them here, so a patch on ``_orphan_gc`` still flows
through.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from codex_own_pr._orphan_gc_parse import _child_entry_fields, _state_dir_from_child_start_log
from codex_own_pr._orphan_gc_records import CodexLoopProbe, SupervisorProbe

ChildStateDirResolver = Callable[[dict[str, object] | int], tuple[int | None, Path | None]]


def fractional_started_at_error(pid: int, expected_started_at: float, current_started_at: float) -> str:
    """Name a supervisor whose persisted ``started_at`` is a ``time.time()`` fallback."""
    # A fractional persisted started_at is the signature of the
    # time.time() fallback (_supervisor.py stores it when the ps-lstart
    # probe fails at start) rather than a deterministic ps-lstart
    # integer-second value. Under the tightened 0.0 tolerance a stale
    # fractional value would misclassify a LIVE supervisor as dead and
    # let orphan-GC SIGKILL its children. Fail loud (the caller raises
    # RuntimeError and aborts GC) so the operator restarts the
    # supervisor to record a real ps-lstart value first.
    delta = abs(current_started_at - expected_started_at)
    return (
        f"supervisor pid {pid} started_at={expected_started_at!r} looks like a "
        f"time.time() fallback (fractional seconds); cannot verify PID identity "
        f"precisely (delta={delta:.3f}s) — restart the supervisor to record the "
        f"ps lstart value before orphan-GC can run"
    )


def resolve_supervised_child_state_dir(
    child: dict[str, object] | int,
    *,
    alive_probe: CodexLoopProbe,
) -> tuple[int | None, Path | None]:
    """Return ``(pid, expected_state_dir)`` for one supervisor child entry.

    Missing legacy ``state_dir`` values are recovered only from session-owned
    evidence: persisted child metadata or the child's persisted start log.
    A live daemon-loop PID without either anchor is ambiguous and must fail
    closed instead of manufacturing a state dir from the current PID owner or
    a contemporary ``daemon.pid`` file.
    """
    child_pid, child_state_dir, child_log_path = _child_entry_fields(child)
    if child_pid is None:
        return None, None
    if child_state_dir is not None:
        return child_pid, child_state_dir
    if isinstance(child, dict):
        recovered_state_dir = _state_dir_from_child_start_log(
            child,
            child_pid=child_pid,
        )
        if recovered_state_dir is not None:
            return child_pid, recovered_state_dir
    _refuse_live_child_without_anchor(child_pid, child_log_path, alive_probe=alive_probe)
    return child_pid, None


def _refuse_live_child_without_anchor(
    child_pid: int, child_log_path: str | None, *, alive_probe: CodexLoopProbe
) -> None:
    """Fail closed when an anchorless child is uninspectable or still a live daemon loop."""
    alive_codex, cmdline, probe_error = alive_probe(child_pid)
    if cmdline is None:
        raise RuntimeError(
            "failed to inspect supervised child "
            f"pid={child_pid} for state-dir recovery: "
            f"{probe_error or 'unknown ps failure'}"
        )
    if alive_codex:
        log_context = f" log_path={child_log_path!r}" if child_log_path else ""
        raise RuntimeError(
            "cannot safely recover state_dir for live supervised child "
            f"pid={child_pid}{log_context}; legacy supervisor entry is missing "
            "persisted state_dir and no validated daemon.pid or child-start-log "
            f"mapping exists; live_cmdline={cmdline!r}"
        )


def _load_session(sup_json: Path) -> dict[str, object]:
    """Read and parse one ``supervisors/*.json`` session; any failure is loud."""
    try:
        raw = sup_json.read_text(encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(
            f"failed to read supervisor session {sup_json}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    try:
        data: dict[str, object] = json.loads(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"failed to parse supervisor session {sup_json}: "
            f"{type(exc).__name__}: {exc}"
        ) from exc
    return data


def _session_child_records(
    data: dict[str, object], *, child_state_dir: ChildStateDirResolver
) -> list[tuple[int, Path | None]]:
    """Return ``(pid, expected_state_dir)`` for every resolvable child of one session."""
    children = data.get("children") or []
    if not isinstance(children, list):
        return []
    child_records: list[tuple[int, Path | None]] = []
    for entry in children:
        pid, state_dir = child_state_dir(
            entry,
        )
        if pid is not None:
            child_records.append((pid, state_dir))
    return child_records


def _session_is_live(sup_json: Path, data: dict[str, object], *, supervisor_probe: SupervisorProbe) -> bool:
    """Return whether the session's ``supervisor_start_pid`` is still the same live supervisor."""
    ref_pid = data.get("supervisor_start_pid")
    started_at_raw = data.get("started_at")
    expected_started_at = (
        float(started_at_raw)
        if isinstance(started_at_raw, (int, float)) and started_at_raw > 0
        else None
    )
    if not (isinstance(ref_pid, int) and ref_pid > 0):
        return False
    alive_supervisor, _cmdline, probe_error = supervisor_probe(
        ref_pid,
        expected_started_at=expected_started_at,
    )
    if probe_error is not None:
        raise RuntimeError(
            "failed to inspect supervisor session "
            f"{sup_json}: supervisor_start_pid={ref_pid}: {probe_error}"
        )
    return alive_supervisor


def _merge_child_records(target: dict[int, Path | None], child_records: list[tuple[int, Path | None]]) -> None:
    """Record each child, letting a known state dir win over an unknown one."""
    for pid, state_dir in child_records:
        if pid not in target or target[pid] is None:
            target[pid] = state_dir


def collect_supervised_pids(
    repo_state_root: Path,
    *,
    child_state_dir: ChildStateDirResolver,
    supervisor_probe: SupervisorProbe,
) -> tuple[dict[int, Path | None], dict[int, Path | None]]:
    """Walk ``supervisors/*.json`` and split child PIDs by session liveness.

    Returns ``(live_pids, dead_pids)`` where each mapping is
    ``pid -> expected_state_dir``:

    * ``live_pids`` — child PIDs belonging to a LIVE supervisor session.
      A session is live only when the supervisor's own process
      (``supervisor_start_pid``) still resolves to the same multi-agent start
      process instance recorded in the session JSON. Bare PID liveness is not
      sufficient because a short-lived supervisor PID can be recycled by an
      unrelated process, which would otherwise hide stale children from GC.
    * ``dead_pids`` — child PIDs belonging to a DEAD session, along with the
      state dir the child is expected to own. The state-dir anchor comes from
      persisted supervisor metadata (preferred) or the child's persisted start
      log. A live PID without one of those session-owned anchors is ambiguous
      and aborts GC.

    Backward compat: JSON files written before ``supervisor_start_pid`` was added
    came from the pre-persistent-supervisor implementation, where the parent
    process exited immediately after spawning children. If those legacy JSONs
    still list live children, they are exactly the orphan sessions this GC is
    meant to reap before restart.

    PIDs that appear in a live session are never orphan candidates. PIDs that
    appear in a dead session but are still alive as ``_daemon-loop`` processes
    are the orphans we want to kill.
    """
    live: dict[int, Path | None] = {}
    dead: dict[int, Path | None] = {}
    sup_dir = repo_state_root / "supervisors"
    if not sup_dir.is_dir():
        return live, dead
    for sup_json in sorted(sup_dir.glob("*.json")):
        data = _load_session(sup_json)
        child_records = _session_child_records(data, child_state_dir=child_state_dir)
        if not child_records:
            continue
        # Use supervisor_start_pid as the session liveness probe. If the key is
        # absent (older JSON format), the JSON came from the pre-persistent
        # supervisor implementation whose parent process already exited, so any
        # still-live children belong to a dead session and should be GC'd.
        if "supervisor_start_pid" not in data:
            _merge_child_records(dead, child_records)
            continue
        session_live = _session_is_live(sup_json, data, supervisor_probe=supervisor_probe)
        _merge_child_records(live if session_live else dead, child_records)
    return live, dead
