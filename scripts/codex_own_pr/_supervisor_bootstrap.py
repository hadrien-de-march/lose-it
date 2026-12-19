"""Persistent supervisor bootstrap, readiness and launch lifecycle."""

from __future__ import annotations

from typing import cast

from codex_own_pr import _supervisor as runtime


def _write_supervisor_bootstrap(
    bootstrap_path: str,
    *,
    supervisor_state: dict[str, object],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> None:
    with open(bootstrap_path, "w", encoding="utf-8") as bootstrap_file:
        runtime.json.dump(
            {
                "supervisor_state": supervisor_state,
                "interval": interval,
                "max_runs": max_runs,
                "max_concurrent": max_concurrent,
                "model": model,
                "extra_instructions": extra_instructions,
                "engine": engine,
            },
            bootstrap_file,
        )


def _supervisor_path_from_bootstrap_path(bootstrap_path: str) -> str:
    if bootstrap_path.endswith(".bootstrap.json"):
        return f"{bootstrap_path[: -len('.bootstrap.json')]}.json"
    return f"{bootstrap_path}.json"


def _launch_persistent_supervisor(
    *,
    repo_root: str,
    supervisor_path: str,
) -> runtime.subprocess.Popen[bytes]:
    ready_path = runtime._supervisor_ready_path(supervisor_path)
    log_path = runtime._supervisor_log_path(supervisor_path)
    runtime._remove_runtime_file(ready_path)
    diag_log = open(log_path, "wb")  # noqa: SIM115 — child keeps the fd
    try:
        proc = runtime.subprocess.Popen(
            _persistent_loop_command(supervisor_path, ready_path),
            cwd=repo_root,
            start_new_session=True,
            stdout=diag_log,
            stderr=runtime.subprocess.STDOUT,
        )
    except BaseException:
        diag_log.close()
        raise
    diag_log.close()
    return proc


def _terminate_persistent_supervisor_pid(pid: int) -> str | None:
    if pid <= 0:
        return None
    try:
        runtime.os.kill(pid, runtime.signal.SIGTERM)
    except ProcessLookupError:
        return None
    except (PermissionError, OSError) as exc:
        return f"SIGTERM failed: {type(exc).__name__}: {exc}"
    deadline = runtime.time.monotonic() + 2.0
    while runtime.time.monotonic() < deadline:
        if not runtime._is_pid_running(pid):
            return None
        runtime.time.sleep(0.1)
    try:
        runtime.os.kill(pid, runtime.signal.SIGKILL)
    except ProcessLookupError:
        return None
    except (PermissionError, OSError) as exc:
        return f"SIGKILL failed: {type(exc).__name__}: {exc}"
    kill_deadline = runtime.time.monotonic() + 2.0
    while runtime.time.monotonic() < kill_deadline:
        if not runtime._is_pid_running(pid):
            return None
        runtime.time.sleep(0.1)
    return "pid remained alive after SIGTERM + SIGKILL"


def _wait_for_persistent_supervisor_ready(
    proc: runtime.subprocess.Popen[bytes],
    *,
    supervisor_path: str,
) -> None:
    ready_path = runtime._supervisor_ready_path(supervisor_path)
    deadline = runtime.time.time() + runtime._SUPERVISOR_START_READY_WAIT_SECONDS
    while runtime.time.time() < deadline:
        if runtime.os.path.exists(ready_path):
            return
        if proc.poll() is not None:
            break
        runtime.time.sleep(0.2)
    raise RuntimeError(
        "background supervisor failed to report ready "
        f"pid={proc.pid} rc={proc.poll()} "
        f"log={runtime._supervisor_log_path(supervisor_path)!r}"
    )


def _start_persistent_supervisor(
    *,
    repo_root: str,
    supervisor_path: str,
    supervisor_state: dict[str, object],
    interval: int,
    max_runs: int,
    max_concurrent: int,
    model: str,
    extra_instructions: str,
    engine: str,
) -> int:
    bootstrap_path = runtime._supervisor_bootstrap_path(supervisor_path)
    ready_path = runtime._supervisor_ready_path(supervisor_path)
    runtime._write_supervisor_bootstrap(
        bootstrap_path,
        supervisor_state=supervisor_state,
        interval=interval,
        max_runs=max_runs,
        max_concurrent=max_concurrent,
        model=model,
        extra_instructions=extra_instructions,
        engine=engine,
    )
    proc = _launch_after_bootstrap(repo_root, supervisor_path, bootstrap_path, ready_path)
    return _wait_started_persistent(proc, supervisor_path, bootstrap_path, ready_path)


def _load_supervisor_bootstrap(
    bootstrap_path: str,
) -> dict[str, object]:
    with open(bootstrap_path, encoding="utf-8") as bootstrap_file:
        data = runtime.json.load(bootstrap_file)
    if not isinstance(data, dict):
        raise RuntimeError(f"bootstrap at {bootstrap_path!r} did not contain a JSON object")
    supervisor_state = data.get("supervisor_state")
    if not isinstance(supervisor_state, dict):
        raise RuntimeError(f"bootstrap at {bootstrap_path!r} was missing a 'supervisor_state' object")
    children_meta = _validated_bootstrap_children(bootstrap_path, supervisor_state)
    _validate_bootstrap_fields(bootstrap_path, data)
    loaded_state = dict(supervisor_state)
    loaded_state["children"] = children_meta
    return {
        "supervisor_state": loaded_state,
        "interval": data["interval"],
        "max_runs": data["max_runs"],
        "max_concurrent": data["max_concurrent"],
        "model": data["model"],
        "extra_instructions": data["extra_instructions"],
        "engine": data["engine"],
    }


def cmd_supervisor_loop(args: runtime.argparse.Namespace) -> None:
    """Internal background loop for the persistent supervisor."""
    bootstrap_path, ready_path = _loop_bootstrap_paths(args)
    bootstrap = _load_loop_bootstrap(bootstrap_path)
    _mark_supervisor_ready(ready_path, bootstrap)
    _run_loaded_supervisor(bootstrap_path, bootstrap)


def _persistent_loop_command(supervisor_path: str, ready_path: str) -> list[str]:
    return [
        runtime.sys.executable,
        "-m",
        "codex_own_pr",
        "_supervisor-loop",
        "--bootstrap-file",
        runtime._supervisor_bootstrap_path(supervisor_path),
        "--ready-file",
        ready_path,
    ]


def _launch_after_bootstrap(
    repo_root: str, supervisor_path: str, bootstrap_path: str, ready_path: str
) -> runtime.subprocess.Popen[bytes]:
    try:
        return runtime._launch_persistent_supervisor(
            repo_root=repo_root,
            supervisor_path=supervisor_path,
        )
    except BaseException:
        runtime._remove_runtime_file(bootstrap_path)
        runtime._remove_runtime_file(ready_path)
        raise


def _wait_started_persistent(
    proc: runtime.subprocess.Popen[bytes], supervisor_path: str, bootstrap_path: str, ready_path: str
) -> int:
    try:
        runtime._wait_for_persistent_supervisor_ready(
            proc,
            supervisor_path=supervisor_path,
        )
        return proc.pid
    except BaseException as exc:
        stop_error = runtime._terminate_persistent_supervisor_pid(proc.pid)
        detail = ""
        if stop_error:
            detail = f"; cleanup={stop_error}"
        raise RuntimeError(f"{exc}{detail}") from exc
    finally:
        runtime._remove_runtime_file(bootstrap_path)
        runtime._remove_runtime_file(ready_path)


def _validated_bootstrap_children(bootstrap_path: str, supervisor_state: dict[str, object]) -> list[dict[str, object]]:
    raw_children = supervisor_state.get("children")
    if not isinstance(raw_children, list):
        raise RuntimeError(f"bootstrap at {bootstrap_path!r} was missing a 'children' list")
    children_meta: list[dict[str, object]] = []
    for child in raw_children:
        if not isinstance(child, dict):
            raise RuntimeError(f"bootstrap at {bootstrap_path!r} contained a non-object child entry")
        children_meta.append(dict(child))
    return children_meta


def _validate_bootstrap_fields(bootstrap_path: str, data: dict[str, object]) -> None:
    for key in ("interval", "max_runs", "max_concurrent"):
        value = data.get(key)
        if not isinstance(value, int):
            raise RuntimeError(f"bootstrap at {bootstrap_path!r} was missing integer field {key!r}")
    for key in ("model", "extra_instructions", "engine"):
        value = data.get(key)
        if not isinstance(value, str):
            raise RuntimeError(f"bootstrap at {bootstrap_path!r} was missing string field {key!r}")


def _loop_bootstrap_paths(args: runtime.argparse.Namespace) -> tuple[str, str]:
    bootstrap_path = str(getattr(args, "bootstrap_file", "") or "")
    ready_path = str(getattr(args, "ready_file", "") or "")
    if not bootstrap_path or not ready_path:
        print(
            "_supervisor-loop requires --bootstrap-file and --ready-file",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(2)
    return bootstrap_path, ready_path


def _load_loop_bootstrap(bootstrap_path: str) -> dict[str, object]:
    try:
        bootstrap: dict[str, object] = runtime._load_supervisor_bootstrap(bootstrap_path)
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        print(
            f"supervisor: failed to load bootstrap file {bootstrap_path!r}: {type(exc).__name__}: {exc}",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(1)
    return bootstrap


def _mark_supervisor_ready(ready_path: str, bootstrap: dict[str, object]) -> None:
    cast(dict[str, object], bootstrap["supervisor_state"])["supervisor_start_pid"] = runtime.os.getpid()
    try:
        with open(ready_path, "w", encoding="utf-8") as ready_file:
            ready_file.write(f"{runtime.os.getpid()}\n")
    except OSError as exc:
        print(
            f"supervisor: failed to write ready marker {ready_path!r}: {type(exc).__name__}: {exc}",
            file=runtime.sys.stderr,
        )
        runtime.sys.exit(1)


def _run_loaded_supervisor(bootstrap_path: str, bootstrap: dict[str, object]) -> None:
    runtime._run_persistent_supervisor_loop(
        cast(dict[str, object], bootstrap["supervisor_state"]),
        repo_root=runtime.os.getcwd(),
        supervisor_path=runtime._supervisor_path_from_bootstrap_path(bootstrap_path),
        interval=cast(int, bootstrap["interval"]),
        max_runs=cast(int, bootstrap["max_runs"]),
        max_concurrent=cast(int, bootstrap["max_concurrent"]),
        model=cast(str, bootstrap["model"]),
        extra_instructions=cast(str, bootstrap["extra_instructions"]),
        engine=cast(str, bootstrap["engine"]),
    )
