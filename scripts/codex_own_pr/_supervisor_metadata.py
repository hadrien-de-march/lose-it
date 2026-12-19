"""Supervisor state liveness, agent scope and OS process-start metadata."""

from __future__ import annotations

from codex_own_pr import _supervisor as runtime


def _agent_scoped_state_dir(
    repo_root: str,
    agent: str,
    *,
    instance_index: int | None = None,
) -> str:
    """Return the agent-scoped daemon state dir for ``agent``.

    ``compute_state_dir`` reads ``OWN_PR_DAEMON_AGENT`` and
    ``OWN_PR_DAEMON_AGENT_SCOPED`` from ``os.environ`` to append the
    ``-<agent>`` suffix (and, for PR B.5, the optional
    ``-instance-<n>`` discriminator) to its digest. The supervisor
    never spawns a child in-process, but it needs to read or pre-seed
    state inside a child's state dir BEFORE the child starts. Mutate
    the environment in a try/finally so the supervisor's own state-dir
    resolution stays stable across the helper call.
    """
    prev_agent = runtime.os.environ.get("OWN_PR_DAEMON_AGENT")
    prev_scoped = runtime.os.environ.get(runtime._AGENT_SCOPE_ENV_VAR)
    prev_instance = runtime.os.environ.get("OWN_PR_DAEMON_AGENT_INSTANCE")
    runtime.os.environ["OWN_PR_DAEMON_AGENT"] = agent
    runtime.os.environ[runtime._AGENT_SCOPE_ENV_VAR] = "1"
    if instance_index is None:
        runtime.os.environ.pop("OWN_PR_DAEMON_AGENT_INSTANCE", None)
    else:
        runtime.os.environ["OWN_PR_DAEMON_AGENT_INSTANCE"] = str(instance_index)
    try:
        return runtime.compute_state_dir(repo_root)
    finally:
        _restore_agent_scope(prev_agent, prev_scoped, prev_instance)


def _read_existing_supervisor(supervisor_path: str) -> dict[str, object] | None:
    """Read + sanity-check an existing supervisor state file.

    Liveness check is layered (most-authoritative first):

    1. ``supervisor_start_pid`` (PR B): the supervisor process itself
       is now persistent (signals SIGTERM to children on shutdown), so
       its own PID is the canonical liveness signal. When present and
       alive, treat the supervisor as active regardless of child state.
    2. First child's PID (legacy): for state files written by
       pre-PR-B supervisors (which exited after dispatch),
       ``supervisor_start_pid`` may be missing. Fall back to checking
       whether ANY child is still alive — matches the prior behaviour
       so a state file written by an older binary remains
       recognisable across a rolling upgrade.
    3. ``pid`` field (legacy single-agent daemon): same as before.

    Transitional fallback: when a consumer has synced this supervisor
    code but still runs without ``codex_own_pr._orphan_gc`` on disk,
    degrade to the legacy raw-PID liveness checks instead of aborting
    the start/status path with ``ImportError``. The orphan-GC helper
    gives stronger cmdline+state-dir validation when available; this
    fallback only exists to preserve pre-orphan-GC behaviour during a
    rolling upgrade.
    """
    data = runtime.read_supervisor_state(supervisor_path)
    if data is None:
        return None
    supervisor_start_pid = runtime._coerce_pid(data.get("supervisor_start_pid", 0))
    started_at_raw = data.get("started_at")
    expected_started_at = (
        float(started_at_raw) if isinstance(started_at_raw, (int, float)) and started_at_raw > 0 else None
    )
    alive_supervisor, orphan_gc_available = _probe_existing_supervisor_pid(
        supervisor_path, supervisor_start_pid, expected_started_at
    )
    if alive_supervisor:
        return data
    children = [child for child in list(data.get("children", [])) if isinstance(child, dict)]
    if children:
        return data if _existing_supervisor_children_active(supervisor_path, children, orphan_gc_available) else None
    pid = runtime._coerce_pid(data.get("pid", 0))
    if pid <= 0 or not runtime._is_pid_running(pid):
        return None
    return data


def _probe_supervisor_pid_started_at(pid: int) -> float:
    """Return the ``ps lstart`` timestamp for ``pid``; raise ``RuntimeError``
    on probe failure.

    Used to record the actual OS process start time in the supervisor JSON so
    that the orphan-GC liveness probe (which reads ``ps lstart`` of the live
    process) has a stable reference even when ``cmd_supervisor_start`` reaches
    this write point many seconds after the supervisor subprocess was launched.

    hstack#1159 (behavior 4, QTP un-fork): every failure path raises instead
    of returning ``None``. The previous soft fallback persisted a fractional
    ``time.time()`` started_at whose mismatch with ``ps lstart`` later tripped
    ``_pid_alive_as_multi_agent_supervisor`` (tolerance 0.0) and ABORTED
    orphan-GC with an uninspectable supervisor — a deferred, harder-to-act-on
    failure. Failing at start time is strictly earlier and actionable; the ps
    diagnostics hstack#1150/#1155 surfaced at WARNING now travel in the raised
    error, which ``cmd_supervisor_start`` prints to stderr before rolling back
    the started children and exiting.
    """
    result = _read_supervisor_ps_start(pid)
    return _parse_supervisor_ps_start(pid, result)


def _restore_agent_scope(prev_agent: str | None, prev_scoped: str | None, prev_instance: str | None) -> None:
    if prev_agent is None:
        runtime.os.environ.pop("OWN_PR_DAEMON_AGENT", None)
    else:
        runtime.os.environ["OWN_PR_DAEMON_AGENT"] = prev_agent
    if prev_scoped is None:
        runtime.os.environ.pop(runtime._AGENT_SCOPE_ENV_VAR, None)
    else:
        runtime.os.environ[runtime._AGENT_SCOPE_ENV_VAR] = prev_scoped
    if prev_instance is None:
        runtime.os.environ.pop("OWN_PR_DAEMON_AGENT_INSTANCE", None)
    else:
        runtime.os.environ["OWN_PR_DAEMON_AGENT_INSTANCE"] = prev_instance


def _probe_existing_supervisor_pid(
    supervisor_path: str, supervisor_start_pid: int, expected_started_at: float | None
) -> tuple[bool, bool]:
    if supervisor_start_pid <= 0:
        return False, True
    try:
        from codex_own_pr._orphan_gc import _pid_alive_as_multi_agent_supervisor
    except ImportError as exc:
        if not runtime._is_expected_missing_orphan_gc_import(exc):
            raise RuntimeError(
                "failed to import orphan-gc supervisor probe while "
                "inspecting existing supervisor "
                f"supervisor_path={supervisor_path!r}: "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        return runtime._raw_pid_probe_is_active(supervisor_start_pid), False
    else:
        alive_supervisor, _cmdline, probe_error = _pid_alive_as_multi_agent_supervisor(
            supervisor_start_pid,
            expected_started_at=expected_started_at,
        )
        if probe_error is not None:
            raise RuntimeError(
                "failed to inspect existing supervisor "
                f"supervisor_path={supervisor_path!r} "
                f"supervisor_start_pid={supervisor_start_pid}: {probe_error}"
            )
        return alive_supervisor, True


def _existing_supervisor_children_active(
    supervisor_path: str, children: list[dict[str, object]], orphan_gc_available: bool
) -> bool:
    child_is_active = runtime._raw_supervised_child_pid_is_active
    if orphan_gc_available:
        try:
            if any(runtime._supervised_child_pid_is_active(child) for child in children):
                return True
        except ImportError as exc:
            if not runtime._is_expected_missing_orphan_gc_import(exc):
                raise RuntimeError(
                    "failed to import orphan-gc child probe while "
                    "inspecting existing supervisor "
                    f"supervisor_path={supervisor_path!r}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc
        else:
            return False
    if any(child_is_active(child) for child in children):
        return True
    return False


def _read_supervisor_ps_start(pid: int) -> runtime.subprocess.CompletedProcess[str]:
    env = {**runtime.os.environ, "LC_ALL": "C", "LANG": "C"}
    # No ``-x``: ``-p`` alone selects the pid on BSD and procps alike, while
    # procps reads ``-x`` as "every process of this user" and printed one
    # lstart per process, which no parse could take as this pid's.
    try:
        result = runtime.subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            env=env,
        )
    except (runtime.subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(f"'ps -o lstart= -p {pid}' failed: {type(exc).__name__}: {exc}") from exc
    return result


def _parse_supervisor_ps_start(pid: int, result: runtime.subprocess.CompletedProcess[str]) -> float:
    stdout = (result.stdout or "").strip()
    stderr = (result.stderr or "").strip()
    if result.returncode != 0:
        raise RuntimeError(
            f"'ps -o lstart= -p {pid}' exited rc={result.returncode} stdout={stdout!r} stderr={stderr!r}"
        )
    if not stdout:
        raise RuntimeError(f"'ps -o lstart= -p {pid}' returned empty stdout (pid gone?)")
    try:
        return runtime.datetime.strptime(stdout, "%a %b %d %H:%M:%S %Y").timestamp()
    except ValueError as exc:
        raise RuntimeError(f"'ps -o lstart= -p {pid}' returned unparseable lstart output {stdout!r}") from exc
