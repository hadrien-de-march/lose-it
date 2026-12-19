"""Bounded infrastructure-GC phases; call only the injected runner."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from codex_own_pr import _infrastructure_gc as runtime

if TYPE_CHECKING:
    from codex_own_pr._infrastructure_gc import GCStepResult, IncidentGCResult, InfrastructureGC


def _disk_phase(
    gc: InfrastructureGC, result: GCStepResult, disk_check_path: str, disk_refuse_pct: int, disk_warn_pct: int
) -> None:
    disk_script = gc.scripts_dir / "check-disk-health.sh"
    _probe_disk(gc, result, disk_script, disk_check_path, disk_refuse_pct, disk_warn_pct)
    result.disk_refused = result.disk_rc == runtime.DISK_RC_REFUSE
    gc._record(
        kind="disk_health",
        payload={
            "rc": result.disk_rc,
            "path": disk_check_path,
            "data": result.disk_payload,
            "error": result.disk_error,
        },
    )
    if result.disk_rc == runtime.DISK_RC_WARN:
        gc._record(kind="disk_warning", payload={"path": disk_check_path, "data": result.disk_payload})
    elif result.disk_refused:
        gc._record(kind="disk_refused", payload={"path": disk_check_path, "data": result.disk_payload})


def _ports_phase(gc: InfrastructureGC, result: GCStepResult, port_refuse_pct: int, port_warn_pct: int) -> None:
    ports_script = gc.scripts_dir / "check-ip-port-headroom.sh"
    if not ports_script.exists():
        result.ports_rc = runtime.PORT_RC_ERROR
        result.ports_error = f"helper missing: {ports_script}"
    else:
        _probe_ports(gc, result, ports_script, port_refuse_pct, port_warn_pct)
    result.ports_refused = result.ports_rc == runtime.PORT_RC_REFUSE
    gc._record(
        kind="ports_headroom",
        payload={"rc": result.ports_rc, "data": result.ports_payload, "error": result.ports_error},
    )
    if result.ports_rc == runtime.PORT_RC_WARN:
        gc._record(kind="ports_warning", payload={"data": result.ports_payload})
    elif result.ports_refused:
        gc._record(kind="ports_refused", payload={"data": result.ports_payload})


def _incidents_phase(
    gc: InfrastructureGC, result: GCStepResult, pool_dirs: list[str], incident_ttl_days: int, incident_max_gb: float
) -> None:
    incidents_script = gc.scripts_dir / "gc-stale-incidents.sh"
    for pool in pool_dirs:
        incident_result = runtime.IncidentGCResult(pool=pool)
        # Declared allowlists can include host-specific pools that do not exist here.
        if not runtime.os.path.isdir(pool):
            continue
        _probe_incident(gc, incident_result, incidents_script, pool, incident_ttl_days, incident_max_gb)
        gc._record(
            kind="incidents_gc",
            payload={
                "pool": pool,
                "rc": incident_result.rc,
                "data": incident_result.payload,
                "error": incident_result.error,
            },
        )
        result.incidents_results.append(incident_result)


def _locks_phase(gc: InfrastructureGC, result: GCStepResult, lock_tmpdir: str, lock_min_age_hours: int) -> None:
    locks_script = gc.scripts_dir / "gc-stale-worktree-locks.sh"
    try:
        helper_args = ["bash", str(locks_script), lock_tmpdir, "--min-age-hours", str(lock_min_age_hours)]
        lock_proc = gc.runner(
            helper_args, capture_output=True, text=True, check=False, timeout=runtime._HELPER_TIMEOUT_SECONDS
        )
        result.lock_rc = int(lock_proc.returncode)
        result.lock_payload = runtime._parse_json_payload(lock_proc.stdout)
        if lock_proc.stderr:
            result.lock_error = lock_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        result.lock_rc = 5
        result.lock_error = f"{type(exc).__name__}: {exc}"
    gc._record(
        kind="lock_gc",
        payload={"tmpdir": lock_tmpdir, "rc": result.lock_rc, "data": result.lock_payload, "error": result.lock_error},
    )


def _probe_disk(
    gc: InfrastructureGC,
    result: GCStepResult,
    disk_script: Path,
    disk_check_path: str,
    disk_refuse_pct: int,
    disk_warn_pct: int,
) -> None:
    try:
        helper_args = ["bash", str(disk_script), disk_check_path, str(disk_refuse_pct), str(disk_warn_pct)]
        disk_proc = gc.runner(
            helper_args, capture_output=True, text=True, check=False, timeout=runtime._HELPER_TIMEOUT_SECONDS
        )
        result.disk_rc = int(disk_proc.returncode)
        result.disk_payload = runtime._parse_json_payload(disk_proc.stdout)
        if disk_proc.stderr:
            result.disk_error = disk_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        result.disk_rc = runtime.DISK_RC_ERROR
        result.disk_error = f"{type(exc).__name__}: {exc}"


def _probe_ports(
    gc: InfrastructureGC, result: GCStepResult, ports_script: Path, port_refuse_pct: int, port_warn_pct: int
) -> None:
    try:
        helper_args = ["bash", str(ports_script), str(port_refuse_pct), str(port_warn_pct)]
        ports_proc = gc.runner(
            helper_args, capture_output=True, text=True, check=False, timeout=runtime._HELPER_TIMEOUT_SECONDS
        )
        result.ports_rc = int(ports_proc.returncode)
        result.ports_payload = runtime._parse_json_payload(ports_proc.stdout)
        if ports_proc.stderr:
            result.ports_error = ports_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        result.ports_rc = runtime.PORT_RC_ERROR
        result.ports_error = f"{type(exc).__name__}: {exc}"


def _probe_incident(
    gc: InfrastructureGC,
    incident_result: IncidentGCResult,
    incidents_script: Path,
    pool: str,
    incident_ttl_days: int,
    incident_max_gb: float,
) -> None:
    try:
        helper_args = [
            "bash",
            str(incidents_script),
            pool,
            "--ttl-days",
            str(incident_ttl_days),
            "--max-gb",
            runtime._format_max_gb(incident_max_gb),
        ]
        inc_proc = gc.runner(
            helper_args, capture_output=True, text=True, check=False, timeout=runtime._HELPER_TIMEOUT_SECONDS
        )
        incident_result.rc = int(inc_proc.returncode)
        incident_result.payload = runtime._parse_json_payload(inc_proc.stdout)
        if inc_proc.stderr:
            incident_result.error = inc_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        incident_result.rc = 5
        incident_result.error = f"{type(exc).__name__}: {exc}"
