"""Part of ``ci-host-semaphore``, split out for the size cap (#1489).

``ci-host-semaphore`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``ci-host-semaphore.<name>``.
"""

from __future__ import annotations

import errno
import fcntl
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType
from typing import NamedTuple

_HOST: ModuleType  # set by ci-host-semaphore._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``ci-host-semaphore`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _slot_is_held(path: str) -> bool:
    """Is this slot file locked right now?

    Every failure is classified, because the two lazy readings are wrong in
    opposite directions. Treating any ``open`` error as "no such slot" hides a
    live holder behind a permissions or I/O fault with nothing logged; treating
    any ``flock`` error as "held" turns an unsupported-operation or I/O fault
    into a confident claim about another copy's cap. Only ENOENT means absent,
    and only the busy-lock errnos mean held -- the same discrimination
    ``_acquire_and_run`` already makes. Anything else is reported with its path
    and cause and answered "not known to be held", so an unreadable slot never
    manufactures a rollout warning.
    """

    try:
        fd = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError as exc:
        _seam()._warn(f"cannot read slot file {path!r} ({exc}) -- cannot tell whether a wider-capped copy holds it.")
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
            return True
        _seam()._warn(f"cannot test slot file {path!r} ({exc}) -- cannot tell whether a wider-capped copy holds it.")
        return False
    finally:
        os.close(fd)


def _report_wider_cap_holders(lock_dir: str, slots: int) -> bool:
    """Name any copy on this host that is running with a LARGER cap than ours.

    A process using a bigger cap leaves exactly one observable trace: a lock on
    a slot index this copy would never reach. That makes the mixed-version
    window measurable rather than merely arguable -- ``slot-2.lock`` held while
    this copy derived a cap of 1 is proof, not inference.

    It SAMPLES, and cannot do otherwise. A pinned copy that takes a wider slot
    after this returns is not seen by this call, so one sample cannot prove the
    absence of a wider-capped copy -- only its presence. That is sound for what
    the warning is FOR: a consumer pinned to an old hstack stays pinned until
    somebody syncs it, so the condition is PERSISTENT and every sample is another
    chance to catch the same standing fact. The caller therefore samples at each
    of the three moments it can (before looking for a slot, on each poll while
    waiting, and once more immediately after acquiring one) and reports at most
    once. The window that remains open is after ``exec`` replaces this process,
    and closing it would mean forking and supervising instead of exec-ing --
    reintroducing the orphaned-heavy-work hazard that ``_exec_with_lock`` exists
    to prevent, which is a bad trade for a diagnostic.

    Read-only: it never creates a slot file, so probing cannot widen the cap it
    is measuring, and it releases every lock it takes.

    Returns True when it reported, so the caller can stop asking.
    """

    wider = []
    for slot in range(slots + 1, _seam().FALLBACK_SLOTS + 1):
        path = os.path.join(lock_dir, f"slot-{slot}.lock")
        if _slot_is_held(path):
            wider.append(path)
    if not wider:
        return False
    _seam()._warn(
        f"this copy sized the host at {slots} slot(s), but {', '.join(wider)} "
        f"is held -- another copy on this host is running with a larger cap "
        f"(a consumer still pinned to a pre-derivation hstack uses "
        f"{_seam().FALLBACK_SLOTS}). The host's effective limit is the LARGER value "
        f"until every consumer is synced, so it is no worse than before but "
        f"not yet {slots}. To make one cap authoritative now, set "
        f"HSTACK_CI_HOST_SEMAPHORE_SLOTS={slots} host-wide -- every version of "
        f"this script honours it."
    )
    return True


def _acquire_and_run(  # noqa: PLR0913 - one call site; a dataclass here would obscure more than it saves
    cmd: list[str],
    slots: int,
    timeout: int,
    poll: int,
    lock_dir: str,
    watch_wider: bool = False,
) -> int:
    """Hold one of ``slots`` flock slots for the duration of ``cmd``.

    Fails open (runs ``cmd`` unguarded) if no slot frees within ``timeout``.
    """
    deadline = _seam().time.monotonic() + timeout
    reported = _report_wider_cap_holders(lock_dir, slots) if watch_wider else True
    while True:
        for slot in range(1, slots + 1):
            rc = _try_slot(cmd, slot, slots, lock_dir, reported)
            if rc is not None:
                return rc
        if not reported:
            reported = _report_wider_cap_holders(lock_dir, slots)
        remaining = deadline - _seam().time.monotonic()
        if remaining <= 0:
            _seam()._warn(
                f"all {slots} slots busy after {timeout}s -- proceeding WITHOUT a "
                f"slot (fail-open) to avoid deadlock."
            )
            return _seam()._run(cmd, _seam().MARKER_FAILED_OPEN)
        _seam().time.sleep(min(poll, remaining))


def _try_slot(cmd: list[str], slot: int, slots: int, lock_dir: str, reported: bool) -> int | None:
    """Run ``cmd`` holding ``slot`` if it is free; ``None`` when another holder has it.

    Any other failure to open or lock the slot file fails open (runs ``cmd`` unguarded).
    """
    path = os.path.join(lock_dir, f"slot-{slot}.lock")
    try:
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
    except OSError as exc:
        _seam()._warn(f"cannot open slot file {path!r} ({exc}) -- running WITHOUT the host semaphore.")
        return _seam()._run(cmd, _seam().MARKER_FAILED_OPEN)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
            # The platform's non-blocking busy-lock errors mean only
            # that this slot is occupied; try the next one.
            return None
        _seam()._warn(f"cannot lock slot file {path!r} ({exc}) -- running WITHOUT the host semaphore.")
        return _seam()._run(cmd, _seam().MARKER_FAILED_OPEN)
    # Acquired. Keep the fd (and thus the lock) open for the whole
    # command. ``exec`` below makes the command itself the lock holder,
    # so killing this PID cannot orphan heavy work after releasing the
    # slot.
    try:
        _seam()._note(f"acquired slot {slot}/{slots} (dir {lock_dir})")
        # One last sample at the instant that matters most: a wider slot
        # taken while this copy was queueing is precisely the overlap the
        # warning describes, and it would otherwise be missed.
        if not reported:
            _report_wider_cap_holders(lock_dir, slots)
        # Tell descendants a REAL slot is held -- the only path that may
        # claim it. ``exec`` below keeps this process's environment, so
        # every child inherits it and a nested invocation runs straight
        # through instead of queueing for a second slot it can never get.
        os.environ[_seam().HELD_MARKER] = _seam().MARKER_SLOT_HELD
        return _seam()._exec_with_lock(cmd, fd)
    finally:
        os.close(fd)


def _declared_authority() -> str:
    """Report which admission authority this lane has declared for itself.

    Reporting happens HERE, next to the decision, so every branch says out loud
    which cap is in force. A log that records only the outcome leaves a reader
    unable to tell a lane that deliberately left the pool from one the pool never
    saw -- the same ambiguity ``_report_inherited_marker`` exists to close.
    """
    value = os.environ.get(_seam().POOL_DISABLED, "0")
    if value == "0":
        return _seam().GOVERNED_BY_POOL
    if value == "1":
        _seam()._note(
            f"{_seam().POOL_DISABLED}=1: this lane is bounded by the host flock semaphore, "
            "not by any shared compute pool configured on this host."
        )
        return _seam().GOVERNED_LOCALLY
    print(
        f"ci-host-semaphore: refusing unrecognised {_seam().POOL_DISABLED}={value!r}; expected one of "
        f"{_seam().POOL_DISABLED_VALUES}. Unset it to use a configured pool.",
        file=sys.stderr,
    )
    return _seam().DECLARATION_INVALID


class RunRequest(NamedTuple):
    """What ``run`` was asked for; see USAGE in the module docstring."""

    cpu: str
    cpu_declared: bool
    memory_mib: int | None
    kind: str
    label: str
    command: list[str]


RUN_FLAGS = ("--cpu", "--memory-mib", "--class", "--label")


DEFAULT_LABEL = "ci-host-semaphore"


TIMEOUT_ENV = "HSTACK_CI_HOST_SEMAPHORE_TIMEOUT_SECONDS"


# pytest-xdist sizes ``-n auto`` from this variable when it is set, so a payload
# that says ``-n auto`` runs at the width the pool admitted, not at every core.
AUTO_WORKERS_ENV = "PYTEST_XDIST_AUTO_NUM_WORKERS"


POOL_CLIENT_MODULE = "ci_pool_client.py"


def _run_flags(args: list[str]) -> tuple[dict[str, str], list[str]]:
    """Split ``[flag value]... -- command`` -> (flags, command); ValueError names the bad token."""
    values: dict[str, str] = {}
    index = 0
    while index < len(args) and args[index] != "--":
        flag = args[index]
        if flag not in RUN_FLAGS:
            raise ValueError(f"unknown run option {flag!r}; expected one of {list(RUN_FLAGS)} or --")
        if flag in values or index + 1 >= len(args):
            raise ValueError(f"run option {flag} must be given once, with a value")
        values[flag] = args[index + 1]
        index += 2
    if index >= len(args) or not args[index + 1:]:
        raise ValueError("run needs an explicit -- followed by the command to run")
    return values, args[index + 1:]


def _parse_run(args: list[str]) -> RunRequest:
    values, command = _run_flags(args)
    cpu = values.get("--cpu")
    if cpu is None:
        cores, _ = _seam()._host_cores()
        # A default wider than the host can never be admitted, even when idle.
        cpu = str(min(_seam().WORKERS_PER_LANE, cores or _seam().WORKERS_PER_LANE))
    if cpu != "auto" and _seam()._positive_int(cpu) is None:
        raise ValueError(f"--cpu must be a positive integer or 'auto'; observed {cpu!r}")
    memory_raw = values.get("--memory-mib")
    memory = None if memory_raw is None else _seam()._positive_int(memory_raw)
    if memory_raw is not None and memory is None:
        raise ValueError(f"--memory-mib must be a positive integer; observed {memory_raw!r}")
    kind = values.get("--class", os.environ.get("HSTACK_COMPUTE_CLASS", "ci"))
    label = values.get("--label", DEFAULT_LABEL)
    if not kind or not label:
        raise ValueError(f"--class and --label must be non-empty; observed class {kind!r}, label {label!r}")
    return RunRequest(cpu, "--cpu" in values, memory, kind, label, command)


def _pool_paths() -> tuple[Path, Path]:
    """Where this host's pool config and ``host-compute`` executable are expected."""
    explicit = os.environ.get("HSTACK_COMPUTE_CONFIG")
    config = Path(explicit) if explicit is not None else Path.home() / ".config/hstack/compute-pool.json"
    executable = Path(os.environ.get("HSTACK_COMPUTE_BIN", str(Path.home() / ".local/bin/host-compute")))
    return config, executable


def _locate_pool() -> tuple[Path, Path] | int | None:
    """(config, executable) of a configured pool, None when there is none, or 75 when unusable."""
    explicit = os.environ.get("HSTACK_COMPUTE_CONFIG")
    config, executable = _pool_paths()
    if explicit is None and "HSTACK_COMPUTE_ADMISSION_ID" not in os.environ:
        try:
            config.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            print(f"ci-host-semaphore: refusing uninspectable compute configuration {config}: {exc}", file=sys.stderr)
            return 75
    if not config.is_absolute() or not executable.is_absolute() or not os.access(executable, os.X_OK):
        print(f"ci-host-semaphore: refusing configured compute pool: config={config}, executable={executable}",
              file=sys.stderr)
        return 75
    return config, executable


def _refuse_admission(label: str, detail: str) -> int:
    """Annotate a refusal that happened before any pool client ran, and return 75."""
    print(f"::error title=HOST ADMISSION REFUSED (not a test failure)::{label}: {detail} NO part of the "
          "command ran.", file=sys.stderr, flush=True)
    return 75


def _export_width(cpu: int) -> None:
    # The payload runs at the width it was admitted at, on every spelling of it:
    # the local gate reads XDIST_WORKERS_ENV and a bare ``-n auto`` reads the other.
    os.environ[_seam().XDIST_WORKERS_ENV] = str(cpu)
    os.environ[AUTO_WORKERS_ENV] = str(cpu)


def _pool_cpu(client: ModuleType, request: RunRequest, config: Path, executable: Path) -> int | None:
    """The CPU to declare to the pool; None lets a nested call inherit its enclosing admission's."""
    if request.cpu == "auto" and "HSTACK_COMPUTE_ADMISSION_ID" in os.environ:
        # The width is the enclosing admission's VERIFIED CPU, read from the
        # record host-compute authenticates; an unverifiable one is refused.
        inherited: int = client.inherited_cpu(executable, config, request.kind)
        _seam()._note(f"--cpu auto inside an inherited admission: declaring no CPU; running at its {inherited} CPU.")
        _export_width(inherited)
        return None
    cpu: int = client.resolve_cpu(request.cpu, _seam()._host_cores()[0], config)
    _export_width(cpu)
    return cpu


def _pool_argv(client: ModuleType, request: RunRequest, config: Path, executable: Path) -> list[str]:
    timeout_raw = os.environ.get(TIMEOUT_ENV, "720")
    timeout = _seam()._positive_int(timeout_raw)
    if timeout is None:
        raise ValueError(f"{TIMEOUT_ENV} must be a positive integer; observed {timeout_raw!r}")
    argv = [str(executable), "supervised-run", "--config", str(config), "--class", request.kind,
            "--label", request.label]
    cpu = _pool_cpu(client, request, config, executable)
    if cpu is not None:
        argv += ["--cpu", str(cpu)]
    if request.memory_mib is not None:
        argv += ["--memory-mib", str(request.memory_mib)]
    wait: int = client.wait_budget(timeout)
    return [*argv, "--wait-seconds", str(wait), "--"]


def _load_sibling(filename: str, name: str) -> ModuleType:
    """Import a sibling script as ``name``; raises ImportError naming the path."""
    path = Path(_seam().__file__).resolve().parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None or not path.is_file():
        raise ImportError(f"{path} is missing")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules, so register first.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# The names the loading script binds back onto itself.
__all_moved__ = (
    'AUTO_WORKERS_ENV', 'DEFAULT_LABEL', 'POOL_CLIENT_MODULE', 'RUN_FLAGS', 'RunRequest', 'TIMEOUT_ENV',
    '_acquire_and_run', '_declared_authority', '_export_width', '_load_sibling', '_locate_pool', '_parse_run',
    '_pool_argv', '_pool_cpu', '_pool_paths', '_refuse_admission', '_report_wider_cap_holders', '_run_flags',
    '_slot_is_held', '_try_slot',
)
