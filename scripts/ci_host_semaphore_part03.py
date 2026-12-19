"""Part of ``ci-host-semaphore``, split out for the size cap (#1489).

``ci-host-semaphore`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``ci-host-semaphore.<name>``.
"""

from __future__ import annotations

import errno
import fcntl
import os
import socket
import sys
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from ci_host_semaphore_part02 import RunRequest

_HOST: ModuleType  # set by ci-host-semaphore._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``ci-host-semaphore`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _shared_compute(request: RunRequest) -> int | None:
    # Asked BEFORE the configuration is even probed. A lane that has declared it
    # is not pool-governed has no stake in whether this host's pool config is
    # readable, so letting an unreadable one refuse it (the branch below) would
    # fail a lane on a fact that cannot affect it.
    required = _pool_required(request.label)
    if required is None:
        return 75
    if required and os.environ.get(_seam().POOL_DISABLED) == "1":
        return _seam()._refuse_admission(request.label, _opt_out_conflict())
    authority = _seam()._declared_authority()
    if authority == _seam().DECLARATION_INVALID:
        return 75
    if authority == _seam().GOVERNED_LOCALLY:
        return None
    located = _seam()._locate_pool()
    if located is None and required:
        return _seam()._refuse_admission(request.label, _missing_pool())
    if located is None or isinstance(located, int):
        return located
    return _enter_pool(request, *located)


def _pool_required(label: str) -> bool | None:
    """Whether this host declared a pool REQUIRED; None after refusing an unreadable value."""
    value = os.environ.get(_seam().POOL_REQUIRED, "0")
    if value in _seam().POOL_REQUIRED_VALUES:
        return value == "1"
    _seam()._refuse_admission(label, f"unrecognised {_seam().POOL_REQUIRED}={value!r}; expected one of {_seam().POOL_REQUIRED_VALUES}. "
                             "Set it to 1 on a shared host that has a pool, or unset it.")
    return None


def _missing_pool() -> str:
    config, executable = _seam()._pool_paths()
    return (f"host {socket.gethostname()} declares itself shared ({_seam().POOL_REQUIRED}=1) but has no compute pool: "
            f"no config at {config} (host-compute expected at {executable}). The lock-file fallback is refused "
            f"on a shared host. Install a pool ({_seam().POOL_DOC}, 'Runtime installation': hstack compute-pool "
            f"install-runtime, then write {config}), or unset {_seam().POOL_REQUIRED} in this runner's .env to use the "
            "lock-file semaphore.")


def _opt_out_conflict() -> str:
    return (f"{_seam().POOL_REQUIRED}=1 (this host's lanes must use the compute pool) conflicts with "
            f"{_seam().POOL_DISABLED}=1 (this lane does not use it); neither is guessed to win. Unset "
            f"{_seam().POOL_DISABLED} for this lane, or unset {_seam().POOL_REQUIRED} on host {socket.gethostname()}.")


def _enter_pool(request: RunRequest, config: Path, executable: Path) -> int:
    """Run ``request`` under the pool; a 75 is called a refusal only when the command provably never started."""
    try:
        client = _seam()._load_sibling(_seam().POOL_CLIENT_MODULE, "ci_pool_client")
    except ImportError as exc:
        return _seam()._refuse_admission(request.label, f"the pool client {exc}; run 'hstack sync' to restore it.")
    try:
        argv = _seam()._pool_argv(client, request, config, executable)
    except ValueError as exc:
        client.annotate_admission_refused(request.label, str(exc))
        return 75
    try:
        status: int = client.run_with_proof(argv, request.command, request.label, config)
    except OSError as exc:
        # Raised before the pool client could be started (no proof directory, no
        # exec), so nothing ran.
        client.annotate_admission_refused(request.label, f"the pool client could not be started: {exc}")
        return 75
    return status


def _admission_mode() -> str | None:
    """The declared admission unit, or None (after saying why) for a typo."""
    value = os.environ.get(_seam().ADMISSION_ENV, _seam().ADMISSION_MEMORY)
    if value in (_seam().ADMISSION_SLOTS, _seam().ADMISSION_MEMORY):
        return value
    print(
        f"ci-host-semaphore: refusing unrecognised {_seam().ADMISSION_ENV}={value!r}; expected "
        f"{_seam().ADMISSION_MEMORY!r} or {_seam().ADMISSION_SLOTS!r}. Unset it for the default {_seam().ADMISSION_MEMORY!r}; "
        f"{_seam().ADMISSION_SLOTS!r} is the rollback to the lane-counting semaphore.",
        file=sys.stderr,
    )
    return None


def _slots_held(lock_dir: str) -> list[str]:
    """Names of the slot files locked right now, by either admission mode."""
    return [path.name for path in sorted(Path(lock_dir).glob("slot-*.lock")) if _seam()._slot_is_held(str(path))]


def _take_slot(lock_dir: str, slots: int) -> tuple[int, str] | None:
    """Lock one free slot of ``slots`` without blocking -> (fd, name), or None.

    A memory-admitted lane holds a slot too, so a lane on the slot path counts
    it and an explicit HSTACK_CI_HOST_SEMAPHORE_SLOTS caps it (#2115 round 3).
    Any lock error other than "busy" raises, and the caller degrades loudly.
    """
    for slot in range(1, slots + 1):
        path = os.path.join(lock_dir, f"slot-{slot}.lock")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK}:
                continue
            raise
        # Same line the slot path prints, so logs and runbooks that read
        # "acquired slot N/M" keep working now that memory is the default.
        _seam()._note(f"acquired slot {slot}/{slots} (dir {lock_dir}) for a memory admission")
        return fd, os.path.basename(path)
    return None


def _load_admission_module() -> ModuleType:
    """Import the sibling memory gate; raises ImportError naming the path."""
    return _seam()._load_sibling(_seam().ADMISSION_MODULE, "ci_host_admission")


def _lane_cpu(cores: int) -> int:
    """The CPU this lane declares: its xdist width, or the whole host for ``auto``."""
    width = _seam()._positive_int(os.environ.get(_seam().XDIST_WORKERS_ENV))
    return width if width is not None else cores


def _remaining(deadline: float) -> int:
    """Whole seconds left before the ONE admission deadline (never negative)."""
    return max(0, int(deadline - _seam().time.monotonic()))


def _memory_admission(cmd: list[str], lock_dir: str, deadline: float, poll: int, slots: int) -> int | None:
    """Admit ``cmd`` on memory and exec it; None means degrade to the slot path.

    Every degradation names its cause and the path taken instead. The slot path
    is the fallback because it is still a host bound, unlike running unguarded.

    ONE deadline governs the whole attempt (hstack#1645's 720 s budget). It is
    computed once by the caller; the gate gets only what remains of it, and a
    degrade -- whether before the first poll or after a probe failed mid-wait --
    hands the slot path only what remains too. A mid-wait failure degrades
    rather than keeps polling because the gate has just shown it cannot measure
    the host, and the slot path is a real bound; either way the lane never
    waits past the one deadline.
    """
    cores, why = _seam()._host_cores()
    try:
        if cores is None:
            raise ImportError(f"no usable core count ({why})")
        gate = _seam()._load_admission_module()
    except ImportError as exc:
        _seam()._warn(f"memory admission unavailable ({exc}) -- using the lane-counting slots instead.")
        return None
    hooks = gate.SlotHooks(lambda: _slots_held(lock_dir), _seam().WORKERS_PER_LANE, lambda: _take_slot(lock_dir, slots))
    try:
        slot_fd = gate.admit(Path(lock_dir), _lane_cpu(cores), cores, _remaining(deadline), poll, hooks)
    except (gate.AdmissionUnavailable, OSError) as exc:
        _seam()._warn(f"memory admission unavailable ({exc}) -- using the lane-counting slots instead, "
              f"for the {_remaining(deadline)}s left of the same admission deadline.")
        return None
    if slot_fd is None:
        return _seam()._run(cmd, _seam().MARKER_FAILED_OPEN)
    os.environ[_seam().HELD_MARKER] = _seam().MARKER_SLOT_HELD
    return _seam()._exec_with_lock(cmd, slot_fd)


USAGE = "run [--cpu N|auto] [--memory-mib M] [--class C] [--label L] -- <command> [args...] | workers-per-lane"


def _request_from_argv(argv: list[str]) -> RunRequest | None:
    """The parsed ``run`` request, or None after printing the usage and the reason."""
    try:
        if len(argv) < 2 or argv[1] != "run":
            raise ValueError("expected the 'run' or 'workers-per-lane' verb")
        return _seam()._parse_run(argv[2:])
    except ValueError as exc:
        print(f"usage: {os.path.basename(argv[0])} {USAGE}\nci-host-semaphore: {exc}", file=sys.stderr)
        return None


def _export_lane_width(request: RunRequest) -> None:
    # Tell the wrapped command the parsed, host-bounded default width on every path (slot held,
    # fail-open, re-entrant), since each ``exec`` inherits this environment.
    # ``setdefault``, not assignment: an operator's explicit value is obeyed.
    # A DECLARED ``--cpu`` is assigned instead: the caller has stated the width
    # it runs at, and the memory gate prices this lane from it. (The pool path
    # also assigns the resolved number, because the pool admits that width.)
    if request.cpu_declared:
        os.environ[_seam().XDIST_WORKERS_ENV] = request.cpu
    else:
        os.environ.setdefault(_seam().XDIST_WORKERS_ENV, request.cpu)


def _env_positive_int(name: str, default: str) -> int | None:
    """The positive integer in env ``name`` (``default`` when unset); ``None`` after a loud fail-open warning."""
    raw = os.environ.get(name, default)
    value = _seam()._positive_int(raw)
    if value is None:
        _seam()._warn(f"invalid {name}={raw!r} -- running WITHOUT the host semaphore.")
    return value


def _slots_from_env() -> int | None:
    # UNSET means "size me from this host"; SET means the operator has spoken and
    # is obeyed, valid or not. The two are kept distinguishable deliberately: an
    # explicitly-set-but-invalid value stays the loud fail-open it has always
    # been rather than being quietly rewritten into a derived cap, because a
    # typo in a pinned cap is a mistake worth surfacing, not one worth guessing
    # around.
    if os.environ.get("HSTACK_CI_HOST_SEMAPHORE_SLOTS") is None:
        return _seam()._derived_slots()
    return _env_positive_int("HSTACK_CI_HOST_SEMAPHORE_SLOTS", "")


def _usable_lock_dir() -> str | None:
    """The created lock directory; ``None`` after a loud fail-open warning."""
    lock_dir = _seam()._resolve_lock_dir()
    if not lock_dir:
        explicit_lock_dir = os.environ.get("HSTACK_CI_HOST_SEMAPHORE_DIR")
        if explicit_lock_dir:
            _seam()._warn(
                f"HSTACK_CI_HOST_SEMAPHORE_DIR={explicit_lock_dir!r} is not an "
                "absolute host path -- running WITHOUT the host semaphore."
            )
        else:
            _seam()._warn(
                "$HOME is unset or not absolute and no lock directory was "
                "provided -- running WITHOUT the host semaphore."
            )
        return None
    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError as exc:
        _seam()._warn(f"cannot create lock dir {lock_dir!r} ({exc}) -- running WITHOUT the host semaphore.")
        return None
    return lock_dir


def _semaphore_limits() -> tuple[int, int, int, str] | None:
    """``(slots, timeout, poll, lock_dir)``, resolved in that order; ``None`` means fail open."""
    slots = _slots_from_env()
    if slots is None:
        return None
    # 720 s = 12 MINUTES, and the number is arithmetic rather than taste. The wait
    # happens INSIDE the waiting job, so it spends that job own ``timeout-minutes``:
    # the clock starts at job CREATION, not when the first step appears in the log,
    # so runner assignment is charged to the same budget. 3 (assignment) + 12 (this
    # wait) + 28 (the suite) = 43, inside the 45-minute cap that the janitor hung-job
    # ceiling imposes and which cannot simply be raised.
    #
    # An earlier revision of this change said 15 minutes and the description said so
    # too; charging assignment to the budget is what moved it to 12 (review of
    # hstack#1646).
    timeout = _env_positive_int("HSTACK_CI_HOST_SEMAPHORE_TIMEOUT_SECONDS", "720")
    if timeout is None:
        return None
    poll = _env_positive_int("HSTACK_CI_HOST_SEMAPHORE_POLL_SECONDS", "5")
    if poll is None:
        return None
    lock_dir = _usable_lock_dir()
    if lock_dir is None:
        return None
    return slots, timeout, poll, lock_dir


# The names the loading script binds back onto itself.
__all_moved__ = (
    'USAGE', '_admission_mode', '_enter_pool', '_env_positive_int', '_export_lane_width', '_lane_cpu',
    '_load_admission_module', '_memory_admission', '_missing_pool', '_opt_out_conflict', '_pool_required',
    '_remaining', '_request_from_argv', '_semaphore_limits', '_shared_compute', '_slots_from_env', '_slots_held',
    '_take_slot', '_usable_lock_dir',
)
