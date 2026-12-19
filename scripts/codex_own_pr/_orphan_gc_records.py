"""Result records and probe call shapes shared by the orphan-GC modules.

Split out of ``_orphan_gc.py`` (hstack#1489 size cap); every name here is
re-exported from ``codex_own_pr._orphan_gc``, which stays the public import
path.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class OrphanChild:
    """A ``_daemon-loop`` process whose owning supervisor is dead."""

    pid: int
    state_dir: Path
    cmdline: str
    reason: str


@dataclass(frozen=True)
class TerminationResult:
    """Outcome of attempting to signal one orphan."""

    pid: int
    state_dir: Path
    ok: bool
    message: str
    # True ONLY when we positively confirmed the PID was OUR codex-loop daemon
    # at signal time and it then died (or died after we'd confirmed it). False
    # for the "already gone or recycled" paths where the live PID was NOT
    # confirmed to be our daemon — its leases must NOT be swept by PID, because
    # the PID may have been recycled to a different live writer (hstack#1122
    # follow-up 2 review MEDIUM).
    terminated: bool = False
    # True when the probe positively confirmed the orphan LOOP is no longer
    # running as our codex-loop daemon (pid gone, or recycled to an unrelated
    # process) WITHOUT us having terminated it — the loop self-died between
    # ``find_orphan_children`` and the termination re-probe. Its loop-owned
    # per-PR leases are immediately stealable (same-host dead owner), so the
    # per-PR WRITER reap (which probes each writer's own liveness and re-homes
    # or force-releases per PR, never touching this possibly-recycled pid)
    # MUST still run. The pid-keyed lease sweep stays gated on ``terminated``
    # alone (hstack#1122 follow-up 2: a recycled pid must never be swept by
    # pid). Distinct from the D-state case (SIGKILL delivered, pid still
    # present): there the loop pid is still alive, the lease is TTL-protected,
    # and both reap and sweep correctly skip it. (hstack#1157)
    loop_confirmed_dead: bool = False


@dataclass(frozen=True)
class PidCmdlineProbe:
    """Result of inspecting one PID's argv via ``ps``."""

    cmdline: str | None
    error: str | None = None


@dataclass(frozen=True)
class PidStartedAtProbe:
    """Result of inspecting one PID's process-start timestamp via ``ps``."""

    started_at: float | None
    error: str | None = None


class CodexLoopProbe(Protocol):
    """Shape of ``_orphan_gc._pid_alive_as_codex_loop`` (injected so test patches flow)."""

    def __call__(
        self, pid: int, *, expected_state_dir: Path | None = None
    ) -> tuple[bool, str | None, str | None]: ...


class SupervisorProbe(Protocol):
    """Shape of ``_orphan_gc._pid_alive_as_multi_agent_supervisor``."""

    def __call__(
        self, pid: int, *, expected_started_at: float | None = None
    ) -> tuple[bool, str | None, str | None]: ...
