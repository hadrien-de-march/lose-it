"""Bounded Docker API probes and VM-wide memory aggregation."""

from __future__ import annotations

import subprocess
from collections.abc import Callable

_RunDocker = Callable[[list[str], float], subprocess.CompletedProcess[str]]
_ParseUsage = Callable[[str], int | None]


def _probe_version(run: _RunDocker, timeout: float) -> tuple[bool | None, str]:
    try:
        result = run(["docker", "version", "--format", "{{.Server.Version}}"], timeout)
    except subprocess.TimeoutExpired:
        return False, (f"dockerd did not respond within {timeout}s (HSTACK_DOCKER_VM_API_TIMEOUT_S); refusing to spawn")
    except FileNotFoundError:
        # Consumers without Docker retain the historical pass-through.
        return None, ""
    if result.returncode != 0:
        return False, f"docker version exited rc={result.returncode}; stderr: {result.stderr.strip()[:200]}"
    return True, ""


def _parse_vm_total(raw: str) -> tuple[int | None, str]:
    try:
        total = int(raw.strip())
    except ValueError:
        return None, f"docker system info returned unparseable MemTotal {raw.strip()[:80]!r}; refusing to spawn"
    if total <= 0:
        return None, f"docker system info returned non-positive MemTotal ({total}); refusing to spawn"
    return total, ""


def _probe_vm_total(run: _RunDocker, timeout: float) -> tuple[int | None, str]:
    try:
        info = run(["docker", "system", "info", "--format", "{{.MemTotal}}"], timeout)
    except subprocess.TimeoutExpired:
        return None, (
            f"docker system info did not respond within {timeout}s (HSTACK_DOCKER_VM_API_TIMEOUT_S); refusing to spawn"
        )
    if info.returncode != 0:
        return None, f"docker system info exited rc={info.returncode}; stderr: {info.stderr.strip()[:200]}"
    return _parse_vm_total(info.stdout)


def _probe_stats(run: _RunDocker, timeout: float, relief_log: str | None = None) -> tuple[bool, str]:
    label = "docker stats" if relief_log is None else "docker stats post-relief"
    suffix = "" if relief_log is None else f". Relief log: {relief_log}. hstack#910."
    try:
        stats = run(["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}"], timeout)
    except subprocess.TimeoutExpired:
        return False, (
            f"{label} did not respond within {timeout}s (HSTACK_DOCKER_VM_API_TIMEOUT_S); refusing to spawn{suffix}"
        )
    if stats.returncode != 0:
        return False, f"{label} exited rc={stats.returncode}; stderr: {stats.stderr.strip()[:200]}{suffix}"
    return True, stats.stdout


def _sum_memory_usage(raw: str, parse: _ParseUsage, *, samples: bool) -> tuple[int, int, list[str]]:
    total = 0
    parsed_rows = 0
    unparseable: list[str] = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        used, _sep, _limit = stripped.partition(" / ")
        parsed = parse(used)
        if parsed is None:
            if samples and len(unparseable) < 3:
                unparseable.append(stripped)
            continue
        parsed_rows += 1
        total += parsed
    return total, parsed_rows, unparseable


def _initial_memory_usage(run: _RunDocker, timeout: float, parse: _ParseUsage) -> tuple[int | None, str]:
    ok, raw = _probe_stats(run, timeout)
    if not ok:
        return None, raw
    total, rows, samples = _sum_memory_usage(raw, parse, samples=True)
    if rows == 0 and raw.strip():
        sample = ", ".join(repr(row[:80]) for row in samples)
        return None, f"docker stats returned no parseable MemUsage rows; samples: {sample}; refusing to spawn"
    return total, ""
