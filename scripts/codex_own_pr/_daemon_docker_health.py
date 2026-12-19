"""Docker VM preflight health probe for the codex own-pr daemon.

Extracted from ``daemon.py`` so the orchestration loop stays readable.
The probe is consumed by the ``_check_docker_vm_health`` method on
``PRDaemon`` (a thin wrapper that delegates here) — keeping the heavy
parsing / subprocess code out of the main file.
"""

from __future__ import annotations

import logging
import os
import subprocess
import time

from codex_own_pr._docker_memory_probe import _initial_memory_usage, _probe_version, _probe_vm_total
from codex_own_pr._docker_memory_relief import _missing_relief_image, _run_cache_relief, _under_pressure

logger = logging.getLogger("codex_own_pr.daemon")

# hstack#910: bounded, non-destructive Linux page-cache drop inside the
# Docker VM. Live on Docker Desktop (macOS/Windows) where the Linux VM
# accumulates page cache after CI activity and pushes the memory probe
# above the launch-gate threshold even when active container RSS is
# modest. The command runs ``sync; echo 3 > /proc/sys/vm/drop_caches``
# in a privileged alpine container with ``--pid=host`` so it sees the
# VM's kernel proc. It does NOT stop any containers; existing CI work
# continues unaffected.
#
# QTP#2457 MEDIUM #1: the ``--privileged --pid=host`` launch grants the
# helper image host-PID access; auto-pulling a mutable ``alpine:3.20``
# tag on a fresh host would let an upstream registry compromise, a CDN
# poison, or a typosquat ride straight into that privileged execution
# context. The relief therefore REQUIRES the helper image to already
# be locally cached: ``_attempt_docker_vm_cache_relief`` probes
# ``docker image inspect`` first and refuses (without invoking ``docker
# run``) when the image is absent — falling back to the historical
# "refuse + retry next cycle" path. Operators preload a stable,
# digest-pinned reference of their choice (``docker pull
# alpine@sha256:...``) and point ``HSTACK_DOCKER_VM_RELIEF_IMAGE`` at
# it; the ``alpine:3.20`` default name is what we look up locally, NOT
# what we will silently pull.
_RELIEF_IMAGE = "alpine:3.20"
_RELIEF_IMAGE_ENV = "HSTACK_DOCKER_VM_RELIEF_IMAGE"
_RELIEF_CMD = "sync; echo 3 > /proc/sys/vm/drop_caches"
_RELIEF_MARKER = "docker_vm_cache_relief_last_attempt"

# IEC + SI suffixes ``docker stats`` may print in MemUsage / MemLimit.
# ``docker stats`` formats as IEC (KiB / MiB / GiB / TiB) on Linux; the
# legacy / bare ``B`` and the SI ``kB``/``MB``/``GB``/``TB`` forms are
# accepted defensively because some Docker Desktop versions on macOS
# / Windows produce them. hstack#354.
_DOCKER_SIZE_SUFFIXES: dict[str, int] = {
    "B": 1,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
    "PIB": 1024**5,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "TB": 1000**4,
    "PB": 1000**5,
}


def _parse_docker_size_to_bytes(raw: str) -> int | None:
    """Parse a ``docker stats`` size token (e.g. ``"1.234GiB"``) to
    bytes. Returns ``None`` for unrecognized / malformed inputs so
    callers can skip the line and keep the aggregate going.

    Tolerates trailing whitespace and the optional space between the
    number and the unit (``"1.2 GiB"``). Returns ``0`` for ``"0"`` or
    ``"0B"``. hstack#354.
    """
    token = raw.strip()
    if not token:
        return None
    # Split on the last digit boundary; the unit is everything after.
    idx = len(token)
    while idx > 0 and (token[idx - 1].isalpha()):
        idx -= 1
    number_part = token[:idx].strip()
    unit_part = token[idx:].strip().upper()
    if not number_part:
        return None
    try:
        value = float(number_part)
    except ValueError:
        return None
    if not unit_part:
        # Bare integer — treat as bytes.
        return int(value)
    multiplier = _DOCKER_SIZE_SUFFIXES.get(unit_part)
    if multiplier is None:
        return None
    return int(value * multiplier)


def _relief_cooldown_seconds() -> float:
    return float(os.environ.get("HSTACK_DOCKER_VM_RELIEF_COOLDOWN_S", "300"))


def _relief_disabled() -> bool:
    return os.environ.get("HSTACK_DOCKER_VM_RELIEF_DISABLED", "").strip() == "1"


def _relief_image_ref() -> str:
    """Resolve the helper image reference. Operators override via
    ``HSTACK_DOCKER_VM_RELIEF_IMAGE`` to point at a digest-pinned
    reference (e.g. ``alpine@sha256:...``); without the override we
    look up the documented ``alpine:3.20`` default locally — never
    pulling. QTP#2457 MEDIUM #1.
    """
    override = os.environ.get(_RELIEF_IMAGE_ENV, "").strip()
    return override or _RELIEF_IMAGE


def _check_relief_image_locally_present(image_ref: str, *, api_timeout: float) -> tuple[bool, str]:
    """Return ``(True, "")`` when ``docker image inspect <image_ref>``
    succeeds (image is already in the local cache), else
    ``(False, diagnostic)``. QTP#2457 MEDIUM #1 — refuse to auto-pull
    a mutable tag into a ``--privileged --pid=host`` execution context.
    """
    try:
        result = _run_docker(["docker", "image", "inspect", "--format", "{{.Id}}", image_ref], api_timeout)
    except subprocess.TimeoutExpired:
        return False, (f"docker image inspect for relief helper {image_ref!r} timed out after {api_timeout:.0f}s")
    except FileNotFoundError:
        return False, "docker CLI not on PATH"
    if result.returncode != 0:
        return False, _missing_relief_image(image_ref, _RELIEF_IMAGE_ENV, result)
    return True, ""


def _relief_marker_path(state_dir: str) -> str:
    return os.path.join(state_dir, _RELIEF_MARKER)


def _read_relief_last_attempt(state_dir: str) -> float:
    """Return the monotonic-seconds timestamp of the last relief attempt,
    or 0.0 when no marker exists / is unreadable. The marker stores a
    wall-clock epoch, NOT monotonic, since the daemon process may
    restart between attempts; using wall-clock lets a restart honor
    the cooldown set by the previous instance.
    """
    try:
        with open(_relief_marker_path(state_dir)) as f:
            return float(f.read().strip())
    except (FileNotFoundError, ValueError):
        return 0.0


def _write_relief_last_attempt(state_dir: str, when_epoch: float) -> None:
    try:
        os.makedirs(state_dir, exist_ok=True)
        path = _relief_marker_path(state_dir)
        with open(path, "w") as f:
            f.write(f"{when_epoch}\n")
    except OSError as exc:
        logger.warning(
            "docker-vm-relief: could not write marker at %s: %s. Cooldown will not survive a daemon restart.",
            _relief_marker_path(state_dir),
            exc,
        )


def _attempt_docker_vm_cache_relief(*, state_dir: str | None, api_timeout: float) -> tuple[bool, str]:
    """Run a bounded, non-destructive page-cache drop inside the Docker VM.

    Returns ``(True, log)`` on a clean exit, ``(False, reason)`` on
    failure. Failures do NOT propagate as launch refusals — the
    caller falls back to the standard "refuse + retry next cycle"
    path. hstack#910.

    Rate-limited per ``state_dir`` via a marker file; at most one
    attempt per ``HSTACK_DOCKER_VM_RELIEF_COOLDOWN_S`` (default 300s).
    Opt-out: ``HSTACK_DOCKER_VM_RELIEF_DISABLED=1``.
    """
    image_ref, now, reason = _relief_eligibility(state_dir, api_timeout)
    if image_ref is None:
        return False, reason
    if state_dir:
        assert now is not None
        _write_relief_last_attempt(state_dir, now)
    return _run_cache_relief(_run_docker, api_timeout, image_ref, _RELIEF_CMD)


def _check_docker_vm_health(state_dir: str | None = None) -> tuple[bool, str]:
    """Pre-flight Docker VM health check before launching a child.

    Returns ``(True, "")`` if the VM is healthy enough to host
    another own-pr child, or ``(False, reason)`` to refuse.

    Checks (each can be tuned via env var):
      - ``dockerd`` responds to ``docker version`` within
        ``HSTACK_DOCKER_VM_API_TIMEOUT_S`` (default 5).
      - VM memory pressure: aggregate per-container ``MemUsage``
        **bytes** (from ``docker stats --no-stream``) divided by
        the VM-wide total memory (from ``docker system info``)
        must be below ``HSTACK_DOCKER_VM_MAX_MEM_PCT`` (default
        85). hstack#354 — the previous form summed per-container
        ``MemPerc``, which is each container's percentage of its
        OWN limit, not a VM-wide signal: with mixed/no limits the
        sum can exceed 100% on a healthy host or understate real
        VM pressure (QTP#1719 round-3 review HIGH).

    hstack#910: when the memory probe fails AND ``state_dir`` is
    provided, the gate attempts a bounded, non-destructive Linux
    page-cache drop inside the Docker VM (rate-limited per state
    dir) and re-probes once. The page cache typically accumulates
    after CI activity and dominates the apparent VM pressure even
    when active container RSS is modest — dropping it lets the
    next launch through without stopping any containers.

    Refusal does NOT remove the PR from the watch set — daemon
    retries on the next cycle (by which point the VM may have
    recovered). Per hstack#302, this guards against the
    OOM-kernel-panic class of incidents (2026-04-28) where the
    daemon kept launching new children even though Docker was
    already at OOM-kill thresholds.
    """
    api_timeout = float(os.environ.get("HSTACK_DOCKER_VM_API_TIMEOUT_S", "5"))
    max_mem_pct = float(os.environ.get("HSTACK_DOCKER_VM_MAX_MEM_PCT", "85"))
    responsive, reason = _probe_version(_run_docker, api_timeout)
    if responsive is not True:
        return responsive is None, reason
    vm_total_bytes, reason = _probe_vm_total(_run_docker, api_timeout)
    if vm_total_bytes is None:
        return False, reason
    total_used_bytes, reason = _initial_memory_usage(_run_docker, api_timeout, _parse_docker_size_to_bytes)
    if total_used_bytes is None:
        return False, reason
    pct = 100.0 * total_used_bytes / vm_total_bytes
    if pct < max_mem_pct:
        return True, ""
    return _under_pressure(
        _run_docker,
        _parse_docker_size_to_bytes,
        api_timeout,
        max_mem_pct,
        total_used_bytes,
        vm_total_bytes,
        state_dir,
        _attempt_docker_vm_cache_relief,
        _log_relief,
    )


def _run_docker(command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False)


def _cooldown_reason(state_dir: str | None, now: float, cooldown: float) -> str:
    if state_dir:
        elapsed = now - _read_relief_last_attempt(state_dir)
        if 0 < elapsed < cooldown:
            return (
                f"relief still on cooldown ({elapsed:.0f}s of {cooldown:.0f}s); "
                "skipping (the previous relief did not bring the VM under "
                "threshold — operator action may be required)"
            )
    return ""


def _relief_eligibility(state_dir: str | None, api_timeout: float) -> tuple[str | None, float | None, str]:
    if _relief_disabled():
        return None, None, "relief disabled via HSTACK_DOCKER_VM_RELIEF_DISABLED=1"
    cooldown = _relief_cooldown_seconds()
    now = time.time()
    reason = _cooldown_reason(state_dir, now, cooldown)
    if reason:
        return None, now, reason
    image_ref = _relief_image_ref()
    # Never auto-pull a privileged helper; an absent image must not burn the cooldown.
    image_ok, image_log = _check_relief_image_locally_present(image_ref, api_timeout=api_timeout)
    if not image_ok:
        return None, now, image_log
    return image_ref, now, ""


def _log_relief(pct: float, pct_after: float, relief_log: str) -> None:
    logger.info(
        "docker-vm-relief: relieved_then_ok — pressure %.1f%% → %.1f%% after %s. hstack#910.",
        pct,
        pct_after,
        relief_log,
    )
