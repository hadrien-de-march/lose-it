"""Preserve cache-relief diagnostics and the single post-relief memory probe."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from typing import Protocol

from codex_own_pr._docker_memory_probe import _ParseUsage, _probe_stats, _RunDocker, _sum_memory_usage

_LogRelief = Callable[[float, float, str], None]


class _AttemptRelief(Protocol):
    def __call__(self, *, state_dir: str | None, api_timeout: float) -> tuple[bool, str]: ...


def _missing_relief_image(image: str, env_name: str, result: subprocess.CompletedProcess[str]) -> str:
    stderr_snip = (result.stderr or "").strip()[:200]
    return (
        f"relief helper image {image!r} is not locally cached; "
        f"docker image inspect rc={result.returncode}: {stderr_snip}. "
        "Operator: pre-pull a trusted, digest-pinned reference "
        "(e.g. `docker pull alpine@sha256:<digest>`) and set "
        f"{env_name} to that reference. Auto-pull is "
        "intentionally disabled to keep --privileged --pid=host "
        "runs from being fed a mutable tag (QTP#2457 MEDIUM)."
    )


def _run_cache_relief(run: _RunDocker, timeout: float, image: str, command: str) -> tuple[bool, str]:
    try:
        result = run(["docker", "run", "--rm", "--privileged", "--pid=host", image, "sh", "-c", command], timeout * 2)
    except subprocess.TimeoutExpired:
        return False, (
            f"docker run for cache relief timed out after {timeout * 2:.0f}s; "
            "the VM may be too pressured to even run the relief helper "
            f"{image!r}. Operator: consider restarting Docker Desktop."
        )
    except FileNotFoundError:
        return False, "docker CLI not on PATH"
    if result.returncode != 0:
        return False, (
            f"docker run for cache relief exited rc={result.returncode}; stderr: {(result.stderr or '').strip()[:200]}"
        )
    return True, "page-cache drop completed"


def _pressure_refusal(pct: float, used: int, total: int, threshold: float) -> str:
    return (
        f"Docker VM memory pressure {pct:.1f}% ({used:,} of {total:,} bytes) "
        f">= {threshold:.0f}% threshold "
        "(HSTACK_DOCKER_VM_MAX_MEM_PCT); refusing to spawn — "
        "the next child would push the VM toward OOM. "
        "Tear down orphan containers or wait for current runs to finish."
    )


def _post_relief_usage(run: _RunDocker, timeout: float, parse: _ParseUsage, log: str) -> tuple[int | None, str]:
    ok, raw = _probe_stats(run, timeout, log)
    if not ok:
        return None, raw
    total, rows, _samples = _sum_memory_usage(raw, parse, samples=False)
    if rows == 0 and raw.strip():
        return None, (f"docker stats post-relief returned no parseable MemUsage rows. Relief log: {log}. hstack#910.")
    return total, ""


def _post_relief_result(
    used: int, total: int, threshold: float, pct: float, log: str, log_relief: _LogRelief
) -> tuple[bool, str]:
    pct_after = 100.0 * used / total
    if pct_after < threshold:
        log_relief(pct, pct_after, log)
        return True, "relieved_then_ok"
    return False, (
        f"Docker VM memory pressure still {pct_after:.1f}% after "
        f"cache relief (was {pct:.1f}%); refusing to spawn. "
        f"Relief log: {log}. Operator: orphan containers OR "
        "Docker Desktop restart likely required. hstack#910."
    )


def _under_pressure(
    run: _RunDocker,
    parse: _ParseUsage,
    timeout: float,
    threshold: float,
    used: int,
    total: int,
    state_dir: str | None,
    attempt: _AttemptRelief,
    log_relief: _LogRelief,
) -> tuple[bool, str]:
    pct = 100.0 * used / total
    refusal = _pressure_refusal(pct, used, total, threshold)
    if state_dir is None:
        return False, refusal
    ok, log = attempt(state_dir=state_dir, api_timeout=timeout)
    if not ok:
        return False, refusal + f" Cache-relief attempt: {log}. hstack#910."
    after, reason = _post_relief_usage(run, timeout, parse, log)
    if after is None:
        return False, reason
    return _post_relief_result(after, total, threshold, pct, log, log_relief)
