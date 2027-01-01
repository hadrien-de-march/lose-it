"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _pgrep_runner_process(runner_root: Path, process_name: str) -> list[str]:
    # pgrep -f matches the entire argv string.  Anchor argv[0] and require an
    # argument boundary after the executable so sibling paths such as
    # Runner.Listener-helper cannot impersonate this runner's process.
    canonical_runner_root = _seam()._canonical(runner_root)
    pattern = _seam()._exact_root_argv_pattern(runner_root, process_name)
    exact_pids = _seam()._pgrep_pids(
        pattern, scope="exact-root", process_name=process_name, canonical_runner_root=canonical_runner_root
    )

    # A process keeps its argv spelling after an in-pool symlink is renamed or
    # deleted, so filesystem alias enumeration alone can lose a live process.
    # Sweep all direct-child runner argv spellings, then authenticate each
    # candidate against lsof's kernel-loaded executable path. The vnode path
    # resolves to the canonical runner even when argv names a vanished alias.
    pool_pattern = (
        "^"
        + re.escape(str(canonical_runner_root.parent))
        + rf"/[^/]+/bin[^/]*/{re.escape(process_name)}([[:space:]]|$)"
    )
    pool_pids = _seam()._pgrep_pids(
        pool_pattern, scope="pool-wide", process_name=process_name, canonical_runner_root=canonical_runner_root
    )
    # Authenticate EVERY candidate -- exact-root argv matches included -- against
    # lsof's kernel-loaded executable path. A foreign process can spell the
    # runner's exact-root Listener argv verbatim, so an exact-root pgrep hit is
    # NOT proof of identity by itself; only the vnode txt path is authoritative.
    # Previously exact_pids were trusted on argv alone (``verified =
    # list(exact_pids)``), letting a spoofed argv make ``health`` report no
    # problems for a listenerless service and spuriously block ``apply``
    # (hstack#1457). Dedup preserves exact-root order first.
    verified: list[str] = []
    loaded_pattern = re.compile(
        "^"
        + re.escape(str(canonical_runner_root))
        + rf"/bin[^/]*/{re.escape(process_name)}$"
    )
    for pid_text in dict.fromkeys([*exact_pids, *pool_pids]):
        if pid_text in verified:
            continue
        if _lsof_authenticates(pid_text, process_name, canonical_runner_root, loaded_pattern):
            verified.append(pid_text)
    return verified


def _lsof_authenticates(
    pid_text: str, process_name: str, canonical_runner_root: Path, loaded_pattern: re.Pattern[str]
) -> bool:
    """True when lsof shows ``pid_text`` running this root's executable image.

    False when it runs another image or has exited; anything lsof cannot
    answer raises rather than reading as "not this runner".
    """

    lsof_bin = _seam()._LSOF_BIN
    try:
        lsof_result = subprocess.run(
            [lsof_bin, "-a", "-p", pid_text, "-d", "txt", "-Fn"], check=False, capture_output=True, text=True
        )
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"cannot authenticate {process_name} pid {pid_text} for runner "
            f"{canonical_runner_root} through {lsof_bin}: {exc}"
        ) from exc
    if lsof_result.returncode == 0:
        loaded_paths = [line[1:] for line in lsof_result.stdout.splitlines() if line.startswith("n")]
        return any(loaded_pattern.fullmatch(path) for path in loaded_paths)
    if lsof_result.returncode == 1 and _seam()._pid_exited(pid_text, process_name):
        return False
    detail = " ".join(lsof_result.stderr.split()) or "no stderr"
    raise _seam().RunnerLaunchAgentError(
        f"lsof failed authenticating {process_name} pid {pid_text} for runner "
        f"{canonical_runner_root} (rc={lsof_result.returncode}): {detail}"
    )


def _launchagent_loaded(label: str) -> tuple[bool, str]:
    domain = f"gui/{os.getuid()}/{label}"
    try:
        result = subprocess.run(
            [_seam()._LAUNCHCTL_BIN, "print", domain],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(f"cannot inspect launchd service {domain}: {exc}") from exc
    if result.returncode == 0:
        return True, ""
    detail = " ".join((result.stderr or result.stdout).split())
    if not detail:
        raise _seam().RunnerLaunchAgentError(
            f"failed to inspect launchd service {domain} "
            f"(rc={result.returncode}): launchctl produced no stdout or stderr"
        )
    # Absent-service answers ONLY — deliberately NO bare "not found"
    # alternative (mirrors the shell classifier): "launchctl: command not
    # found" and similar unrelated failures must never read as an unloaded
    # service, or `apply` could reconfigure without proven launchd state.
    if re.search(
        r"could not find service|service.*not found|no such process",
        detail,
        flags=re.IGNORECASE,
    ):
        return False, detail
    raise _seam().RunnerLaunchAgentError(
        f"failed to inspect launchd service {domain} "
        f"(rc={result.returncode}): {detail}"
    )


def _assert_apply_preconditions(path: Path, runner_root: Path) -> None:
    """Fail closed unless the wrapper left this runner fully stopped."""

    data = _seam()._load_plist(path)
    label = _seam()._service_identity(data, path, runner_root)
    loaded, load_detail = _seam()._launchagent_loaded(label)
    listener_pids = _seam()._pgrep_runner_process(runner_root, "Runner.Listener")
    worker_pids = _seam()._pgrep_runner_process(runner_root, "Runner.Worker")
    if loaded or listener_pids or worker_pids:
        raise _seam().RunnerLaunchAgentError(
            "LaunchAgent reconfiguration requires an unloaded, idle runner: "
            f"label={label}, loaded={loaded}, "
            f"Listener pid(s)={','.join(listener_pids) or 'none'}, "
            f"Worker pid(s)={','.join(worker_pids) or 'none'}, "
            f"launchctl={load_detail or 'loaded'}"
        )


def health(
    launchagents_dir: Path,
    label_prefix: str,
    *,
    require_keepalive: bool,
) -> list[str]:
    """Return read-only runner-health problems for matching LaunchAgents."""

    plists = _prefixed_plists(launchagents_dir, label_prefix)
    if not plists:
        return [
            f"runner LaunchAgent probe found no {label_prefix}*.plist under {launchagents_dir}"
        ]

    problems: list[str] = []
    for path in plists:
        problems.extend(_plist_health_problems(path, label_prefix, require_keepalive=require_keepalive))
    return problems


def _prefixed_plists(launchagents_dir: Path, label_prefix: str) -> list[Path]:
    """Every ``<label_prefix>*.plist`` in the LaunchAgents dir, sorted."""

    # List explicitly instead of Path.glob: glob SUPPRESSES scan errors, so an
    # unreadable LaunchAgents dir would report "no plists exist" instead of
    # the permission/filesystem failure that actually needs fixing.
    try:
        entries = os.listdir(launchagents_dir)
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"cannot scan LaunchAgents dir {launchagents_dir} for "
            f"{label_prefix}*.plist: {exc}"
        ) from exc
    return sorted(
        launchagents_dir / name
        for name in entries
        if name.startswith(label_prefix) and name.endswith(".plist")
    )


def _plist_health_problems(path: Path, label_prefix: str, *, require_keepalive: bool) -> list[str]:
    """The health problems of one matching plist, in reporting order."""

    data = _seam()._load_plist(path)
    configured_root = data.get("WorkingDirectory")
    if not isinstance(configured_root, str) or not configured_root:
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent plist {path} has no non-empty WorkingDirectory"
        )
    runner_root = _seam()._absolute(configured_root)
    label = _seam()._service_identity(data, path, runner_root)

    # The filename chooses which prefix this health invocation owns, but
    # launchd uses the internal Label. A prefix-A filename containing a
    # prefix-B Label must not make prefix A look healthy by borrowing B's
    # loaded process state.
    if not label.startswith(label_prefix):
        return [
            f"LaunchAgent prefix mismatch: {path} matched requested filename "
            f"prefix {label_prefix!r} but contains Label={label!r}"
        ]

    problems: list[str] = []
    if require_keepalive and not _seam()._keepalive_is_true(data, path, label):
        problems.append(
            f"LaunchAgent persistence missing: {label} ({path}) has "
            f"KeepAlive={data.get('KeepAlive', '<missing>')!r}, expected true"
        )
    problems.extend(_process_state_problems(label, path, runner_root))
    return problems


def _process_state_problems(label: str, path: Path, runner_root: Path) -> list[str]:
    """Compare launchd's loaded state with the runner's live Listener/Worker set."""

    loaded, load_detail = _seam()._launchagent_loaded(label)
    listener_pids = _seam()._pgrep_runner_process(runner_root, "Runner.Listener")
    worker_pids = _seam()._pgrep_runner_process(runner_root, "Runner.Worker")
    worker_detail = f"; live Worker pid(s)={','.join(worker_pids)}" if worker_pids else ""

    problems: list[str] = []
    if len(worker_pids) > 1:
        problems.append(
            f"Ambiguous duplicate Worker processes: {label} "
            f"(runner={runner_root}; Worker pid(s)={','.join(worker_pids)}; "
            f"launchctl={'loaded' if loaded else load_detail})"
        )
    listener_problem = _listener_state_problem(
        label, path, runner_root, job=(loaded, load_detail), listener_pids=listener_pids,
        worker_detail=worker_detail,
    )
    if listener_problem:
        problems.append(listener_problem)
    return problems


def _listener_state_problem(
    label: str, path: Path, runner_root: Path, *, job: tuple[bool, str], listener_pids: list[str], worker_detail: str
) -> str:
    """The one Listener-vs-launchd problem, or "" when the two agree."""

    loaded, load_detail = job
    if len(listener_pids) > 1:
        return (
            f"Ambiguous duplicate Listener processes: {label} "
            f"(runner={runner_root}; Listener pid(s)={','.join(listener_pids)}; "
            f"launchctl={'loaded' if loaded else load_detail})"
        )
    if loaded and not listener_pids:
        return (
            f"LaunchAgent loaded but Listener absent: {label} "
            f"(runner={runner_root}; plist={path}{worker_detail}); "
            "read-only health check did not restart or signal the runner"
        )
    if not loaded and listener_pids:
        return (
            f"LaunchAgent not loaded but Listener present: {label} "
            f"(runner={runner_root}; Listener pid(s)={','.join(listener_pids)}; "
            f"launchctl={load_detail}{worker_detail})"
        )
    if not loaded:
        return (
            f"LaunchAgent not loaded and Listener absent: {label} "
            f"(runner={runner_root}; launchctl={load_detail}{worker_detail}); "
            "intentional stop is possible"
        )
    return ""


def _parser() -> argparse.ArgumentParser:
    # Asked for by name: a plain `.__doc__` answers with the text of the seam's own class.
    told = _seam().__getattr__("__doc__")  # None under `python -OO`
    parser = argparse.ArgumentParser(description=str(told) if told else None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    for command in ("apply", "verify", "verify-identity"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("--plist", type=Path, required=True)
        command_parser.add_argument("--runner-root", type=Path, required=True)
        if command == "verify-identity":
            command_parser.add_argument(
                "--skip-list",
                type=Path,
                default=None,
                help=(
                    "file of IN-SCOPE plists this ownership scan may skip when their "
                    "process cannot be observed (ordinary agents that never mention a "
                    "runner are out of scope and need no entry), one JSON object per line as "
                    '{"path": "/absolute/path/to/agent.plist", "label": "<launchd label>"}, '
                    "whole-line # comments allowed "
                    f"(default, optional: {_seam()._DEFAULT_SKIP_LIST})"
                ),
            )

    health_parser = subparsers.add_parser("health")
    health_parser.add_argument("--launchagents-dir", type=Path, required=True)
    health_parser.add_argument("--label-prefix", required=True)
    health_parser.add_argument("--require-keepalive", action="store_true")
    _seam()._add_pass_parsers(subparsers)
    return parser


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_assert_apply_preconditions', '_launchagent_loaded', '_listener_state_problem', '_lsof_authenticates',
    '_parser', '_pgrep_runner_process', '_plist_health_problems', '_prefixed_plists', '_process_state_problems',
    'health',
)
