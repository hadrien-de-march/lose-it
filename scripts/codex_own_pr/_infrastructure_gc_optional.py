"""Bounded infrastructure-GC phases; call only the injected runner."""

from __future__ import annotations

from typing import TYPE_CHECKING

from codex_own_pr import _infrastructure_gc as runtime

if TYPE_CHECKING:
    from codex_own_pr._infrastructure_gc import GCStepResult, InfrastructureGC


def _docker_phase(
    gc: InfrastructureGC,
    result: GCStepResult,
    docker_gc_enabled: bool,
    docker_stale_days: int,
    docker_stale_minutes: int,
    docker_exclude_patterns: list[str] | None,
    docker_allow_prefixes: list[str] | None,
    docker_prune_networks: bool,
    docker_prune_builder: bool,
    docker_image_until_hours: int,
) -> None:
    if docker_gc_enabled:
        docker_script = gc.scripts_dir / "gc-stale-docker-stacks.sh"
        docker_args = ["bash", str(docker_script), "--stale-days", str(docker_stale_days)]
        if docker_stale_minutes > 0:
            docker_args += ["--stale-minutes", str(docker_stale_minutes)]
        _extend_docker_filters(docker_args, docker_exclude_patterns, docker_allow_prefixes)
        _extend_docker_prunes(docker_args, docker_prune_networks, docker_prune_builder, docker_image_until_hours)
        _probe_docker(gc, result, docker_args)
        gc._record(
            kind="docker_gc",
            payload={"rc": result.docker_rc, "data": result.docker_payload, "error": result.docker_error},
        )


def _worktree_phase(gc: InfrastructureGC, result: GCStepResult, worktree_gc_mode: str) -> None:
    # The CLI continues to protect active claims, dirty trees and unpushed work.
    if worktree_gc_mode != "off":
        worktree_args = [
            runtime.sys.executable,
            "-m",
            "hstack",
            "worktree",
            "gc",
            "--size-cap-mode",
            worktree_gc_mode,
            "--size-cap-from-env",
        ]
        _probe_worktree(gc, result, worktree_args, worktree_gc_mode)
        gc._record(
            kind="worktree_gc",
            payload={"rc": result.worktree_rc, "data": result.worktree_payload, "error": result.worktree_error},
        )


def _probe_docker(gc: InfrastructureGC, result: GCStepResult, docker_args: list[str]) -> None:
    try:
        docker_proc = gc.runner(
            docker_args, capture_output=True, text=True, check=False, timeout=runtime._DOCKER_HELPER_TIMEOUT_SECONDS
        )
        result.docker_rc = int(docker_proc.returncode)
        result.docker_payload = runtime._parse_json_payload(docker_proc.stdout)
        if docker_proc.stderr:
            result.docker_error = docker_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        result.docker_rc = 5
        result.docker_error = f"{type(exc).__name__}: {exc}"


def _probe_worktree(
    gc: InfrastructureGC, result: GCStepResult, worktree_args: list[str], worktree_gc_mode: str
) -> None:
    try:
        worktree_proc = gc.runner(
            worktree_args,
            capture_output=True,
            text=True,
            check=False,
            timeout=runtime._WORKTREE_HELPER_TIMEOUT_SECONDS,
        )
        result.worktree_rc = int(worktree_proc.returncode)
        result.worktree_payload = {"mode": worktree_gc_mode, "stdout_tail": (worktree_proc.stdout or "")[-2000:]}
        if worktree_proc.stderr:
            result.worktree_error = worktree_proc.stderr.strip()
    except (OSError, runtime.subprocess.SubprocessError) as exc:
        result.worktree_rc = 5
        result.worktree_error = f"{type(exc).__name__}: {exc}"


def _extend_docker_filters(
    docker_args: list[str], docker_exclude_patterns: list[str] | None, docker_allow_prefixes: list[str] | None
) -> None:
    for pattern in docker_exclude_patterns or []:
        docker_args += ["--exclude-pattern", pattern]
    for prefix in docker_allow_prefixes or []:
        docker_args += ["--allow-prefix", prefix]


# Network pruning remains explicit opt-in; the public default is off.
def _extend_docker_prunes(
    docker_args: list[str], docker_prune_networks: bool, docker_prune_builder: bool, docker_image_until_hours: int
) -> None:
    if docker_prune_networks:
        docker_args.append("--prune-networks")
    if docker_prune_builder:
        docker_args.append("--prune-builder")
    if docker_image_until_hours > 0:
        docker_args += ["--prune-images-until-hours", str(docker_image_until_hours)]
