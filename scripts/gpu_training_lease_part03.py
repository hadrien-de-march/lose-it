"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import os
import stat
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _discover_runner_dirs(base: Path, *, require_base: bool = False) -> list[Path]:
    base_stat = _seam()._runner_stat_or_missing(base, context="runner base")
    if base_stat is None:
        if require_base:
            raise _seam().LeaseResumeError(
                f"gpu-training-lease: explicitly configured runner base does not exist: {base}"
            )
        return []
    if not stat.S_ISDIR(base_stat.st_mode):
        if require_base:
            raise _seam().LeaseResumeError(
                f"gpu-training-lease: explicitly configured runner base is not a directory: {base}"
            )
        return []
    candidates = _seam()._runner_dir_candidates(base)
    # A fleet may expose a convenience symlink beside a runner's real
    # directory. Journal and maintain the canonical runner once: invoking the
    # same stop/start through both names can unload a service twice.
    discovered: dict[Path, Path] = {}
    for candidate in candidates:
        canonical = _canonical_registered_runner(candidate, base)
        if canonical is not None:
            discovered.setdefault(canonical, canonical)
    return sorted(discovered.values())


def _canonical_registered_runner(candidate: Path, base: Path) -> Path | None:
    """The canonical path of a registered runner under ``base``; ``None`` when not a runner at all."""
    registration = candidate / ".runner"
    registration_stat = _seam()._runner_stat_or_missing(
        registration,
        context="runner registration metadata",
    )
    # A DANGLING ``.runner`` symlink (its target is gone) still marks this
    # directory as a registered runner, but ``stat()`` follows the link and
    # returns ENOENT (``_runner_stat_or_missing`` -> None) exactly like a genuine
    # absence -- so treating it as "no registration" would silently skip a
    # possibly-LIVE runner and let the host yield stop Colima without
    # draining its Worker (hstack#1457). ``is_symlink()`` uses lstat (no
    # follow), so it is true for the broken link even though stat found no
    # target. A symlink LOOP already raised inside ``_runner_stat_or_missing`` (its
    # ELOOP is an OSError, not ENOENT), so only a genuine dangling link
    # reaches here. Fail loud rather than skip.
    if registration_stat is None and registration.is_symlink():
        raise _seam().LeaseResumeError(
            "gpu-training-lease: runner "
            f"{candidate} has a dangling .runner symlink ({registration}); "
            "refusing to treat a runner with broken registration metadata as "
            "absent and skip its drain-first check"
        )
    if registration_stat is None:
        # Genuine absence (no ``.runner`` at all, and not a dangling symlink
        # -- that was caught above): this candidate is simply not a
        # registered runner directory, so skipping it is correct.
        return None
    if not stat.S_ISREG(registration_stat.st_mode):
        # A PRESENT-but-non-regular ``.runner`` (a directory, FIFO, socket,
        # or a symlink resolving to one) is corrupted registration metadata,
        # not an absence. Skipping it would let the host yield stop Colima
        # under a possibly-LIVE Worker exactly like the dangling-symlink case
        # (hstack#1457), so fail loud instead of silently continuing.
        raise _seam().LeaseResumeError(
            "gpu-training-lease: runner "
            f"{candidate} has a non-regular .runner entry ({registration}, "
            f"mode {stat.filemode(registration_stat.st_mode)}); refusing to "
            "treat a runner with unexpected registration metadata as absent "
            "and skip its drain-first check"
        )
    return _seam()._canonical_runner_under(candidate, base)


def _validate_runner_maintain(path: Path) -> Path:
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError(
            "gpu-training-lease: runner maintenance helper is missing or not executable: "
            f"{path}; set --runner-maintain-bin to the drain-first runner-maintain.sh"
        )
    return path


def _runner_maintain_bin(args: argparse.Namespace) -> Path:
    configured = args.runner_maintain_bin or os.environ.get("HSTACK_RUNNER_MAINTAIN_BIN")
    if configured:
        # An operator-supplied recovery helper is a persisted executable
        # identity, not a CWD-relative convenience path. Resolving a relative
        # value here would let a claim/release execute whichever same-named
        # file happens to exist in that invocation's working directory and
        # would make a legacy lease appear migrated while retaining no stable
        # recovery anchor.
        configured_path = Path(str(configured)).expanduser()
        if not configured_path.is_absolute():
            raise _seam().LeaseResumeError(
                "explicit runner-maintain helper must be an absolute path: "
                f"{configured!r}; pass an absolute --runner-maintain-bin or "
                "HSTACK_RUNNER_MAINTAIN_BIN"
            )
        try:
            path = configured_path.resolve(strict=True)
        except FileNotFoundError as exc:
            if not configured_path.is_symlink():
                return _validate_runner_maintain(configured_path)
            raise _seam().LeaseResumeError(
                "gpu-training-lease: failed to resolve explicit runner-maintain "
                f"helper {configured_path}: {exc}"
            ) from exc
        except (OSError, RuntimeError) as exc:
            raise _seam().LeaseResumeError(
                "gpu-training-lease: failed to resolve explicit runner-maintain "
                f"helper {configured_path}: {_seam()._resolution_failure_detail(exc)}"
            ) from exc
    else:
        path = Path(_seam().__file__).resolve().with_name("runner-maintain.sh")
    return _validate_runner_maintain(path)


def _yield_host(
    args: argparse.Namespace,
    *,
    dry_run: bool,
    on_action: Callable[[dict[str, object]], None] | None = None,
) -> list[dict[str, object]]:
    actions: list[dict[str, object]] = []
    # Resolve every configured recovery executable before draining anything.
    # A bad Colima anchor must not stop runners only to rely on rollback.
    colima = None if args.no_stop_colima else _seam()._colima_bin(args)
    runner_dirs: list[Path] = []
    runner_maintain: Path | None = None
    pool_prefix = "HSTACK"
    if not args.no_pause_runners:
        runner_dirs, runner_maintain, pool_prefix = _runners_to_drain(args)
    # Drain every Actions runner before touching Colima. A live runner job may
    # depend on Docker; stopping Colima first would break the job before the
    # sanctioned maintainer can either drain it or refuse on timeout.
    _drain_runners(runner_dirs, runner_maintain, pool_prefix, actions, on_action=on_action, dry_run=dry_run)
    if not args.no_stop_colima:
        _stop_running_colima(colima, actions, on_action=on_action, dry_run=dry_run)
    return actions


def _runners_to_drain(args: argparse.Namespace) -> tuple[list[Path], Path | None, str]:
    """``(runner dirs, maintainer, pool prefix)`` resolved up front, before anything is drained."""
    # Persist a claim-time absolute root. A relative base must not be
    # reinterpreted against a later release/reconcile working directory,
    # which could restart a same-named runner in another pool or leave the
    # originally stopped pool offline.
    base, explicit_base = _seam()._actions_runners_base(args)
    try:
        base = base.resolve(strict=explicit_base)
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            f"gpu-training-lease: failed to resolve runner base {base}: {exc}"
        ) from exc
    runner_dirs = _discover_runner_dirs(base, require_base=explicit_base)
    if not runner_dirs:
        print(f"gpu-training-lease: no runner services discovered under {base}")
        return runner_dirs, None, "HSTACK"
    runner_maintain = _runner_maintain_bin(args)
    # Resolved HERE, with the other recovery executables, and not once
    # per runner inside the drain loop. The resolver reads config and
    # can stop answering between iterations; a failure on the SECOND
    # runner then rolled back through the SAME call, hit the SAME
    # failure, and left the lease retained with its token unprinted and
    # the first runner stopped — a wedged host from a transient config
    # read (hstack#1523).
    return runner_dirs, runner_maintain, _seam()._runner_pool_env_prefix(os.environ.copy(), runner_maintain)


def _drain_runners(
    runner_dirs: list[Path],
    runner_maintain: Path | None,
    pool_prefix: str,
    actions: list[dict[str, object]],
    *,
    on_action: Callable[[dict[str, object]], None] | None,
    dry_run: bool,
) -> None:
    """Stop every runner through the maintainer, journalling each action BEFORE its stop."""
    for runner_dir in runner_dirs:
        if runner_maintain is None:
            raise RuntimeError("gpu-training-lease: runner maintainer was not resolved")
        maintain_env = _seam()._runner_pool_env_for_prefix(
            os.environ.copy(), str(runner_dir.parent), pool_prefix
        )
        # Record the maintainer path used for THIS claim so a later token-only
        # release/reconcile restarts the same runners with the same helper,
        # instead of silently re-resolving the default. Persist BEFORE stop:
        # runner-maintain can unload successfully and then fail its post-stop
        # verification, and rollback must still know which runner to restart.
        # The resolved prefix is JOURNALLED with the action, not merely held in
        # this process. Rollback runs in-process, but a later `release` does not,
        # and both need the value that was true when the runner was stopped: if
        # the resolver has since stopped answering, re-deriving it fails and the
        # runners never come back (hstack#1508 review round 13 HIGH). Recovery
        # state must be executable from what is already recorded.
        action: dict[str, object] = {
            "kind": "runner",
            "dir": str(runner_dir),
            "bin": str(runner_maintain),
            "pool_prefix": pool_prefix,
        }
        actions.append(action)
        if on_action is not None:
            on_action(action)
        _seam()._run_command(
            [str(runner_maintain), runner_dir.name, "stop"],
            dry_run=dry_run,
            env=maintain_env,
        )


def _stop_running_colima(
    colima: Path | None,
    actions: list[dict[str, object]],
    *,
    on_action: Callable[[dict[str, object]], None] | None,
    dry_run: bool,
) -> None:
    """Stop Colima only when it reports running (journalled first); a failed status probe raises."""
    if not colima:
        print("gpu-training-lease: colima not found; skipping Colima stop")
        return
    status = subprocess.run(
        [str(colima), "status"], capture_output=True, text=True, check=False
    )
    if status.returncode == 0:
        # Persist recovery ownership before stop: Colima can stop and
        # then report a command/finalization failure, and an abrupt
        # process exit must still leave reconcile enough information
        # to restore Docker.
        action: dict[str, object] = {"kind": "colima", "bin": str(colima)}
        actions.append(action)
        if on_action is not None:
            on_action(action)
        _seam()._run_command([str(colima), "stop"], dry_run=dry_run)
    elif "not running" in f"{status.stdout}\n{status.stderr}".lower():
        print("gpu-training-lease: Colima is not running; nothing to stop")
    else:
        raise subprocess.CalledProcessError(
            status.returncode,
            [str(colima), "status"],
            output=status.stdout,
            stderr=status.stderr,
        )


def _journal_yield_action(
    path: Path,
    lease: dict[str, object],
    action: dict[str, object],
) -> None:
    actions = lease.setdefault("yield_actions", [])
    if not isinstance(actions, list):
        raise SystemExit(
            "gpu-training-lease: corrupt in-memory lease: "
            "yield_actions must be a list"
        )
    # Stage the recovery action in a separate object and publish it atomically
    # before exposing it to rollback. If the journal write fails, _yield_host
    # has not attempted the stop command yet and the in-memory lease must stay
    # unchanged; otherwise the error handler would start a runner that was
    # never stopped.
    pending = dict(lease)
    pending_actions = list(actions)
    pending_actions.append(action)
    pending["yield_actions"] = pending_actions
    pending["heartbeat_at"] = _seam()._now()
    _seam()._write_json(path, pending)
    lease.clear()
    lease.update(pending)


def _v1_runner_candidates(raw_dir: str, recorded: Path, base: Path) -> list[Path]:
    """The recorded runner beneath the anchor, plus the anchor itself when it bears the same name."""
    try:
        child_candidate = (base / recorded.name).resolve()
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            f"version-1 runner recovery child anchor {base / recorded.name} "
            f"cannot be resolved ({_seam()._resolution_failure_detail(exc)}); "
            "keeping lease for recovery"
        ) from exc
    if child_candidate.parent != base:
        raise _seam().LeaseResumeError(
            "version-1 runner recovery escaped the explicit pool anchor: "
            f"recorded={raw_dir!r}, anchor={base}, resolved={child_candidate}"
        )
    candidate_options = [child_candidate]
    if len(recorded.parts) == 1 and recorded.name == base.name:
        candidate_options.append(base)
    return list(dict.fromkeys(candidate_options))


def _single_registered_runner(raw_dir: str, base: Path, candidate_options: list[Path]) -> Path:
    """The ONE candidate carrying a ``.runner`` registration; zero or several is a refusal."""
    valid_candidates = [
        candidate
        for candidate in candidate_options
        if (candidate / ".runner").is_file()
    ]
    if len(valid_candidates) > 1:
        rendered = ", ".join(str(candidate) for candidate in valid_candidates)
        raise _seam().LeaseResumeError(
            "version-1 runner recovery anchor is ambiguous for "
            f"recorded={raw_dir!r}: {rendered}; keep the lease and supply a pool "
            "that identifies exactly one direct runner"
        )
    if not valid_candidates:
        checked = ", ".join(str(candidate) for candidate in candidate_options)
        raise _seam().LeaseResumeError(
            "version-1 runner recovery anchor does not identify the recorded runner: "
            f"recorded={raw_dir!r}, anchor={base}, checked={checked}; expected .runner "
            "registration in exactly one candidate"
        )
    return valid_candidates[0]


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_canonical_registered_runner', '_discover_runner_dirs', '_drain_runners', '_journal_yield_action',
    '_runner_maintain_bin', '_runners_to_drain', '_single_registered_runner', '_stop_running_colima',
    '_v1_runner_candidates', '_validate_runner_maintain', '_yield_host',
)
