#!/usr/bin/env python3
"""The ``__main__`` entry point for ``main_ci_batch.py`` / ``main_ci_batch_flush.py``.

Split out of ``main_ci_batch.py`` on the 400-line cap. Owns argparse, resolving
``--repo-root``/``--ledger``/``--config`` to one consistent, absolute policy
before ANY decision runs, and the host-wide lock that serialises the whole
command (survey, decision, dispatch, post-dispatch confirmation).

``--repo-root`` PINS THE PROCESS. Every git call this program makes is
explicit (``git -C <repo_root>``), but ``gh`` is not: none of the ``gh run
list`` / ``gh workflow run`` / ``gh api`` calls in ``main_ci_slot.py`` carry a
``--repo``/``-R`` flag, so ``gh`` resolves its base repository from the
process's CWD alone. Without ``os.chdir``ing into ``--repo-root`` first,
running the CLI from repository B with ``--repo-root`` pointing at A would
survey and dispatch on B while reading and writing A's ledger — silently
evicting B's runs and leaving A's merges unverified (review HIGH on #2262).
Every path argument is resolved to absolute FIRST, so a relative
``--ledger``/``--config`` keeps meaning what the caller typed against the
ORIGINAL working directory, not the new one.

``--config`` PINS THE POLICY. ``main_ci_policy.default_config_path()`` reads
``MAIN_CI_HSTACK_CONFIG`` alone, so ``batch_lock()`` and
``main_ci_slot.default_target()`` — each an INDEPENDENT caller of it — would
otherwise ignore ``args.config`` entirely: two callers selecting the same
ledger through different ``--config`` entry points could hold DIFFERENT locks,
letting concurrent ledger rewrites erase a pending SHA (the other review HIGH
on #2262). ``_pin_config_env`` freezes the resolved path into that env var
once, here, before any lock/slot helper runs — skipped only when the path is
neither explicit nor an existing file, preserving ``default_target()``'s "no
config, warn once, use defaults" behaviour for a checkout with none.

Guard test: tests/test_main_ci_batch.py
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import main_ci_policy  # noqa: E402
import main_ci_batch as batch  # noqa: E402
from main_ci_ledger import default_ledger_path  # noqa: E402
from main_ci_lock import BatchLockBusy, batch_lock  # noqa: E402
from main_ci_merge_hwm import HWM_FILE_NAME  # noqa: E402
from main_ci_slot import GitProbeError, log  # noqa: E402

DEFAULT_START_TIMEOUT_SEC = 90
DEFAULT_POLL_SEC = 5
#: How far back ``reconcile-merges`` sweeps on a first run (no mark yet), and
#: the floor no stale mark can push a sweep past.
DEFAULT_RECONCILE_SINCE_HOURS = 48
RECONCILE_SINCE_ENV = "MAIN_CI_RECONCILE_SINCE_HOURS"
#: How far back ``dispatch-or-defer`` sweeps before ledgering its OWN merge. It
#: runs inside the batch lock on every scripted merge, so it is kept short: the
#: donor's 48 h version held the lock 8-11 minutes per merge and stalled the
#: merge queue. ``reconcile-merges`` keeps the long window.
DEFAULT_DISPATCH_RECONCILE_SINCE_HOURS = 3
DISPATCH_RECONCILE_SINCE_ENV = "MAIN_CI_DISPATCH_RECONCILE_SINCE_HOURS"
#: ``reconcile-merges`` is meant for a periodic tick under a SHORT external
#: alarm, so it waits for the batch lock far less than the lock module's 300 s
#: default: contention then fails FAST and LOUD (``BatchLockBusy`` names the
#: holder) instead of being killed silently by the alarm mid-wait (measured on
#: the donor: every tick died at its 120 s alarm with no output at all).
DEFAULT_RECONCILE_LOCK_WAIT_SEC = 20.0
RECONCILE_LOCK_WAIT_ENV = "MAIN_CI_RECONCILE_LOCK_WAIT_SEC"
RECONCILE_HWM_ENV = "MAIN_CI_RECONCILE_HWM"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"main-ci-batch: {name}={raw!r} is not an integer: {exc}") from exc


def _env_float(name: str, default: float | None) -> float | None:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise SystemExit(f"main-ci-batch: {name}={raw!r} is not a number: {exc}") from exc


def add_common_args(parser: argparse.ArgumentParser, lock_wait_default: float | None = None) -> None:
    """Options shared by every subcommand. ``lock_wait_default`` is ``None``
    (the lock module's own wait) except for ``reconcile-merges``."""
    parser.add_argument("--ledger", type=Path, default=None, help="default: main_ci.slot_lock_dir")
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--config", type=Path, default=None, help=".hstack.yaml (default: repo-root's)")
    parser.add_argument(
        "--timeout", type=int,
        default=_env_int("MAIN_CI_BATCH_START_TIMEOUT_SEC", DEFAULT_START_TIMEOUT_SEC),
    )
    parser.add_argument("--poll", type=int, default=_env_int("MAIN_CI_BATCH_START_POLL_SEC", DEFAULT_POLL_SEC))
    parser.add_argument(
        "--lock-wait-sec", type=float, default=_env_float("MAIN_CI_BATCH_LOCK_WAIT_SEC", lock_wait_default),
        help=(
            "bounded wait for the host-wide batch lock (default: main_ci_lock's own 300s wait; "
            f"reconcile-merges: ${RECONCILE_LOCK_WAIT_ENV}, else {DEFAULT_RECONCILE_LOCK_WAIT_SEC:g}s)"
        ),
    )


def _apply_config_env_override(args: argparse.Namespace) -> bool:
    """``MAIN_CI_HSTACK_CONFIG`` wins over auto-discovery, exactly like a
    literal ``--config`` — a direct Python invocation with no ``--config``
    must not silently fall back to the checkout's default ``.hstack.yaml``
    and discard the caller's environment-selected policy (review HIGH): the
    shell entry point already turns the env var into ``--config`` before
    invoking this CLI, so both entry points must agree. Returns whether the
    resulting ``args.config`` is EXPLICIT (CLI flag or env var), never
    auto-discovered. A literal ``--config`` on the command line still wins
    over the env var.
    """
    if args.config is not None:
        return True
    raw = os.environ.get(main_ci_policy.CONFIG_ENV, "")
    if raw:
        args.config = Path(raw)
        return True
    return False


def _resolve_config_path(args: argparse.Namespace) -> Path:
    return args.config if args.config is not None else args.repo_root / ".hstack.yaml"


def _pin_config_env(config_path: Path, *, explicit: bool) -> None:
    """Make EVERY reader of ``main_ci_policy.default_config_path()`` in this
    process resolve the SAME file ``--config``/``--repo-root`` named. See the
    module docstring's "``--config`` PINS THE POLICY" section."""
    if explicit or config_path.is_file():
        os.environ[main_ci_policy.CONFIG_ENV] = str(config_path)


def resolve_ledger(args: argparse.Namespace, config_path: Path) -> None:
    """Fill ``args.ledger`` from ``main_ci.slot_lock_dir`` when not given explicitly."""
    if args.ledger is None:
        args.ledger = default_ledger_path(config_path)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Main CI batch mitigation")
    sub = parser.add_subparsers(dest="command", required=True)
    dispatch = sub.add_parser("dispatch-or-defer", help="post-merge batch mitigation")
    dispatch.add_argument("--sha", default="", help="SHA to cover (default: the live main tip)")
    add_common_args(dispatch)
    _add_since_hours(dispatch, DISPATCH_RECONCILE_SINCE_ENV, DEFAULT_DISPATCH_RECONCILE_SINCE_HOURS)
    dispatch.set_defaults(handler=batch.cmd_dispatch_or_defer)
    import main_ci_batch_flush  # noqa: PLC0415 — avoids a decide()/cmd_flush import cycle
    import main_ci_batch_reconcile  # noqa: PLC0415 — it imports main_ci_batch itself

    flush = sub.add_parser("flush", help="dispatch ONE run covering every deferred SHA")
    add_common_args(flush)
    flush.set_defaults(handler=main_ci_batch_flush.cmd_flush)
    reconcile = sub.add_parser("reconcile-merges", help="ledger every merge that owes a Main CI verdict")
    add_common_args(reconcile, lock_wait_default=_env_float(RECONCILE_LOCK_WAIT_ENV, DEFAULT_RECONCILE_LOCK_WAIT_SEC))
    _add_since_hours(reconcile, RECONCILE_SINCE_ENV, DEFAULT_RECONCILE_SINCE_HOURS)
    reconcile.add_argument("--hwm", type=Path, default=None, help="default: beside the ledger")
    reconcile.set_defaults(handler=main_ci_batch_reconcile.cmd_reconcile_merges)
    return parser


def _add_since_hours(parser: argparse.ArgumentParser, env: str, default: int) -> None:
    parser.add_argument(
        "--since-hours", type=int, default=_env_int(env, default),
        help=f"how far back to sweep merged PRs for un-ledgered merges (default: ${env}, else {default})",
    )


def resolve_hwm(args: argparse.Namespace) -> None:
    """The reconcile mark: ``--hwm``, else ``$MAIN_CI_RECONCILE_HWM``, else beside the ledger."""
    if args.command != "reconcile-merges":
        return
    raw = os.environ.get(RECONCILE_HWM_ENV, "")
    if args.hwm is not None:
        args.hwm = Path(args.hwm).resolve()
    elif raw:
        args.hwm = Path(raw).expanduser().resolve()
    else:
        args.hwm = Path(args.ledger).parent / HWM_FILE_NAME


def _resolve_paths_and_chdir(args: argparse.Namespace) -> None:
    """Make ``--repo-root`` the process's actual working directory. See the
    module docstring's "``--repo-root`` PINS THE PROCESS" section."""
    args.repo_root = args.repo_root.resolve()
    if args.ledger is not None:
        args.ledger = args.ledger.resolve()
    if args.config is not None:
        args.config = args.config.resolve()
    os.chdir(args.repo_root)


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(list(argv) if argv is not None else None)
    explicit_config = _apply_config_env_override(args)
    _resolve_paths_and_chdir(args)
    config_path = _resolve_config_path(args)
    _pin_config_env(config_path, explicit=explicit_config)
    resolve_ledger(args, config_path)
    resolve_hwm(args)
    batch._pin_identity(args.repo_root)
    handler: object = args.handler
    assert callable(handler)
    try:
        with batch_lock(args.lock_wait_sec):
            return int(handler(args))
    except BatchLockBusy as exc:
        log(f"ERROR — {exc}")
        log("  Refusing to survey or dispatch without the lock: an unsynchronised dispatch can EVICT")
        log("  an executing run, and an unsynchronised ledger write can erase a merge's pending SHA.")
        log("  NOTHING was dispatched and the ledger is untouched.")
        log("  Re-run once the holder above exits: bash scripts/main-ci-batch-flush.sh")
        log("  (a scheduled reconcile-merges tick simply retries on its next run)")
        return batch.RC_UNACCOUNTED
    except GitProbeError as exc:
        log(f"ERROR — a git ancestry/object probe failed: {exc}")
        log("  That is neither of its documented answers (missing object / not an ancestor), so it")
        log("  is never read as either. NOTHING was discharged or dispatched on this run.")
        return batch.RC_GIT_PROBE_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
