"""Part of ``ci-host-semaphore``, split out for the size cap (#1489).

``ci-host-semaphore`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``ci-host-semaphore.<name>``.
"""

from __future__ import annotations

import os
import sys
from types import ModuleType

_HOST: ModuleType  # set by ci-host-semaphore._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``ci-host-semaphore`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


# Set in the environment of the wrapped command once the semaphore decision for
# this subtree has been made, so a NESTED invocation knows not to make it again.
#
# Without this the wrapper is not re-entrant, and nesting is not hypothetical:
# the consumer CI template wraps the WHOLE quality gate
# (``ci-host-semaphore.py run -- bash scripts/run-local-quality-gate.sh``) while
# the gate itself wraps its pytest step. With the default 2 slots and two
# concurrent quality lanes, each would hold one outer slot and then block for
# the full 720s timeout waiting for an inner slot that only the other lane
# could release -- a 12-minute stall ending in fail-open. Re-entrancy is
# handled HERE rather than in any one caller so that every current and future
# nesting is safe, not just the one that was noticed.
HELD_MARKER = "HSTACK_CI_HOST_SEMAPHORE_HELD"


# The marker's VALUE records WHICH decision was made. The presence of the marker
# alone conflates two very different host states -- an ancestor holding a real
# slot (cap ENFORCED) and an ancestor that failed open holding nothing (cap NOT
# enforced) -- and a nested invocation reporting "an ancestor already holds a
# slot" after a fail-open would flatly contradict the fail-open warning printed
# moments earlier. An operator reading the log could not then tell whether the
# host cap was active. The value makes the two distinguishable, so every message
# is accurate on its own.
MARKER_SLOT_HELD = "held"


MARKER_FAILED_OPEN = "failed-open"


# One heavy lane is one ``pytest -n 8``. The number is not taste: a 2026-05-20
# sweep measured ``-n auto`` (16 workers) running SLOWER than ``-n 8`` even at
# low machine load, and QTP's audit corroborated it (4->12 workers regressed a
# lane 190s->275s). The canonical CI template pins ``-n 8``.
#
# A CONSTANT, deliberately, and not an environment knob. The cap it feeds
# describes a LOCK DIRECTORY shared by every repo on the host, so it has to be
# a value every one of those processes computes identically. An env var would
# be read from each job's own environment -- exactly the place where two lanes
# most easily differ -- and a lane declaring 4 would compute a cap of 4 on a
# 16-core host while a lane declaring 16 computed 1, letting the second take a
# slot the first does not believe exists. The host cap would quietly become the
# maximum of whatever the concurrent lanes each guessed. A lane that genuinely
# runs at a different width belongs in this constant, changed once, for
# everyone, with the measurement that justifies it.
WORKERS_PER_LANE = 8


# What one lane worker may need, in MiB: ``ci_host_admission.MEASURED_WORKER_RSS_KIB``, the measured resident size of
# one worker and an upper bound. Repeated here so sizing a lane never depends on that sibling being installed;
# tests/test_ci_semaphore_default_cpu.py pins the two together.
WORKER_MEMORY_MIB = 836


# The width of a host whose core count cannot be read: the one a 2-core, 4 GB CI server was measured to finish a full
# gate with, where 8 workers used up its memory and lost it (hstack#7511). Too few workers is a slow lane; too many
# is a lost server.
SMALL_HOST_WORKERS = 2


# The knob ``run-local-quality-gate.sh`` reads for its ``pytest -n``.
XDIST_WORKERS_ENV = "QUALITY_GATE_PYTEST_XDIST_WORKERS"


# What the cap was before it was derived, and what it falls back to when the
# host refuses to report a core count. Keeping the historical constant as the
# fallback means an unreadable ``os.cpu_count()`` degrades to EXACTLY today's
# behaviour rather than to a new one -- the module's fail-open contract applies
# to sizing too: a bug here must never make the host stricter than it was.
#
# It is also the cap every copy of this script that predates the derivation
# uses, which matters while a fleet is mid-rollout. This is a SHARED lock
# directory, and consumers pin their own copy of these bytes: the comment above
# rules out two lanes disagreeing through their environments, but two lanes can
# disagree just as easily by being different VERSIONS. On a 10-core host a
# synced copy derives 1 while a still-pinned one uses this 2 and takes a slot
# the synced copy does not believe exists.
#
# The effective host limit during that window is the LARGER of the two, so it is
# never worse than before the derivation -- but it is also not yet better, and
# silence would let an operator believe otherwise. It cannot be fixed from this
# side alone (the old bytes are pinned and read nothing new), so it is DETECTED
# instead: see ``_report_wider_cap_holders``. The remedy is the one knob both
# versions already honour -- set ``HSTACK_CI_HOST_SEMAPHORE_SLOTS`` host-wide
# until every consumer is synced.
FALLBACK_SLOTS = 2


# The lane-level declaration that a configured shared compute pool does not
# govern this lane (see the CONFIG entry above for why a lane needs to be able to
# say that). Only ``0`` and ``1`` are accepted, and refusing everything else is
# the point rather than strictness for its own sake: every other spelling an
# operator might reach for -- ``true``, ``yes``, ``""`` -- has to be guessed in
# one direction or the other, and the two guesses put the lane on opposite sides
# of the host cap. Refusing says so instead of picking.
POOL_DISABLED = "HSTACK_COMPUTE_POOL_DISABLED"


POOL_DISABLED_VALUES = ("0", "1")


# The HOST-level declaration that a pool is required here (see CONFIG). Same
# two accepted spellings as the opt-out, for the same reason.
POOL_REQUIRED = "HSTACK_COMPUTE_POOL_REQUIRED"


POOL_REQUIRED_VALUES = ("0", "1")


POOL_DOC = "hstack docs/host_compute_pool.md"


# Which authority this lane has declared governs it. Named rather than inferred
# from a boolean, for the same reason ``MARKER_SLOT_HELD`` and
# ``MARKER_FAILED_OPEN`` are: three outcomes do not fit in a two-valued answer,
# and an unreadable declaration is its own case -- not a quiet vote for either
# side of the host cap.
GOVERNED_BY_POOL = "pool"


# Which admission unit prices this lane (see the CONFIG entry). Unset means
# ``slots`` so every consumer that has not opted in keeps today's behaviour.
ADMISSION_ENV = "HSTACK_CI_HOST_ADMISSION"


# Unset means ``memory`` since hstack#1749 PR 2 (the operator's 2026-09-26
# ruling); ``slots`` is the rollback knob.
ADMISSION_SLOTS = "slots"


ADMISSION_MEMORY = "memory"


ADMISSION_MODULE = "ci_host_admission.py"


GOVERNED_LOCALLY = "local"


DECLARATION_INVALID = "invalid"


def _warn(msg: str) -> None:
    print(f"::warning::ci-host-semaphore: {msg}", file=sys.stderr, flush=True)


def _note(msg: str) -> None:
    print(f"ci-host-semaphore: {msg}", file=sys.stderr, flush=True)


def _report_inherited_marker(value: str) -> None:
    """Report what an ancestor's marker actually says about the host cap.

    Each branch must be accurate ON ITS OWN: a nested run must never report
    cap-enforced when the cap is not enforced. An unrecognised value is reported
    as UNDETERMINED rather than assumed to mean a slot is held -- guessing there
    is exactly the misdescription this function exists to prevent.
    """
    if value == MARKER_SLOT_HELD:
        _note(
            f"{HELD_MARKER}={value}: an ancestor HOLDS a host-semaphore slot "
            "(host cap enforced for this subtree), running directly."
        )
    elif value == MARKER_FAILED_OPEN:
        _warn(
            f"{HELD_MARKER}={value}: an ancestor FAILED OPEN and holds NO slot "
            "(host cap NOT enforced for this subtree), running directly."
        )
    else:
        _warn(
            f"{HELD_MARKER}={value!r} is unrecognised (expected "
            f"{MARKER_SLOT_HELD!r} or {MARKER_FAILED_OPEN!r}) -- whether an "
            "ancestor holds a slot is UNDETERMINED, running directly."
        )


def _run(cmd: list[str], marker: str) -> int:
    """Replace this process with the wrapped command, UNGUARDED.

    Process replacement is required even when the semaphore fails open. A
    spawned child could survive if GitHub kills only the wrapper, leaving an
    orphaned heavy lane that recreates the host oversubscription this tool is
    meant to prevent. With ``exec``, the command's status is naturally the CI
    step's status and signals target the heavy command directly.

    The marker is set on THIS path too, even though no slot was taken. It means
    "the semaphore decision for this subtree has already been made", not "a slot
    is held". After a fail-open the parent has already waited out its timeout
    and given up; a nested invocation that then tried to acquire would wait a
    SECOND full timeout for slots the parent just proved unavailable, and the
    caller's own job timeout would kill the lane before the wrapped command ever
    ran -- turning a fail-OPEN into a fail-CLOSED.

    ``marker`` is therefore ``MARKER_FAILED_OPEN`` on every degradation path,
    and on the re-entrant path the ancestor's own value passed through verbatim
    so a grandchild still reports the host cap's REAL state (including an
    unrecognised value, which must stay unrecognised rather than be laundered
    into a definite claim).
    """
    os.environ[HELD_MARKER] = marker
    try:
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        _warn(f"failed to exec {cmd!r} ({exc}).")
        return 127


def _exec_with_lock(cmd: list[str], fd: int) -> int:
    """Replace this process with ``cmd`` while preserving the lock fd.

    The wrapped command must own the flock-bearing descriptor itself. If this
    wrapper merely spawned a child, SIGKILLing the wrapper would release the
    slot while the heavy child kept running, allowing the host cap to be
    exceeded. An inheritable descriptor plus ``exec`` makes the command and
    lock holder the same process; descendants also retain the lock until the
    heavy process tree is actually gone.
    """
    try:
        os.set_inheritable(fd, True)
        os.execvp(cmd[0], cmd)
    except OSError as exc:
        _warn(f"failed to exec {cmd!r} ({exc}).")
        return 127


def _positive_int(value: str | None) -> int | None:
    """Return the int if it is a positive integer, else None."""
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 1 else None


def _host_cores() -> tuple[int | None, str]:
    """The machine's core count, asked of the OS rather than of the interpreter.

    ``os.cpu_count()`` LOOKS like a fact about the machine and stopped being one
    in Python 3.13: ``PYTHON_CPU_COUNT`` and ``-X cpu_count`` override it, and an
    environment variable is inherited from the JOB environment -- the one place
    two lanes most easily differ, and precisely the hazard that made
    ``WORKERS_PER_LANE`` a module constant. A lane that set it to 64 on a 10-core
    host would derive 8 slots while its neighbour derived 1, and the host cap
    would quietly become the larger guess: the same failure, arriving through the
    other input.

    Measured on this fleet's own host, both forms and both interpreters::

        3.12  PYTHON_CPU_COUNT=64  cpu_count()=16   sysconf=16
        3.14  PYTHON_CPU_COUNT=64  cpu_count()=64   sysconf=16
        3.14  -X cpu_count=64      cpu_count()=64   sysconf=16

    ``sysconf`` asks the kernel, so no interpreter option can reach it. It is the
    only one of the two that is still a fact about the machine.

    Returns ``(cores, "")`` or ``(None, why)``. The caller must NOT paper the
    None case over with ``os.cpu_count()``: falling back to the overridable
    number in the one case where the unoverridable one is unavailable would
    reopen the hole for exactly the hosts least able to be reasoned about. It
    must, however, be able to say WHY -- "sizing reverted to 2" is not something
    an operator can act on, while "sysconf is unsupported here" and "sysconf was
    denied" are two different problems with two different fixes. The reason is
    returned rather than logged here so the single warning the caller emits
    carries it, instead of arriving as an orphaned second line.
    """

    try:
        cores = os.sysconf("SC_NPROCESSORS_ONLN")
    except (AttributeError, ValueError, OSError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if isinstance(cores, int) and cores >= 1:
        return cores, ""
    return None, f"sysconf returned {cores!r}"


def _host_memory_mib() -> tuple[int | None, str]:
    """The machine's physical memory as ``(MiB, "")``, or ``(None, why)``; asked of the kernel, like ``_host_cores``."""
    try:
        total = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)
    except (AttributeError, ValueError, OSError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return (total, "") if total >= 1 else (None, f"sysconf reported {total} MiB")


def _lane_workers() -> int:
    """How many workers one lane runs on THIS host when nobody declared a width (hstack#7511).

    ``WORKERS_PER_LANE`` is the ceiling, cut to the host's cores and to the workers its memory holds, never below 1.
    The slot cap keeps dividing by the constant: it is one number for every lane that shares the lock directory.
    """
    cores, why = _seam()._host_cores()
    if cores is None:
        _warn(f"the OS reported no usable core count ({why}) -- a lane runs {SMALL_HOST_WORKERS} workers at most "
              f"here. Set {XDIST_WORKERS_ENV} to run another number.")
        cores = SMALL_HOST_WORKERS
    width: int = min(WORKERS_PER_LANE, cores)
    memory, why = _seam()._host_memory_mib()
    if memory is None:
        _warn(f"the OS reported no usable memory size ({why}) -- a lane's {width} workers are not checked "
              "against it.")
        return width
    fitting: int = memory // WORKER_MEMORY_MIB
    return max(1, min(width, fitting))


def _derived_slots() -> int:
    """Slots this host can serve concurrently, from its own core count.

    A constant cap is only ever right for the host it was measured on. The
    fleet now spans a 16-core desktop-class Mac and a fanless 10-core laptop,
    and the same "2" means "fully committed" on one and "60% oversubscribed" on
    the other. Deriving keeps the measured RULE (one lane per ``-n`` width)
    while letting the ANSWER follow the machine.

    Both inputs are host-invariant on purpose -- the core count comes from the
    kernel (see ``_host_cores``, and note that ``os.cpu_count()`` is NOT such a
    source) and the width is a module constant -- so every process sharing the
    lock directory derives the SAME cap. See ``WORKERS_PER_LANE``.

    Never returns 0: a host that cannot run one lane at a time cannot run CI at
    all, and a 0 cap would block every repo on it rather than merely crowd them.
    """

    cores, why = _host_cores()
    if cores is None:
        _warn(
            "the OS reported no usable core count (sysconf SC_NPROCESSORS_ONLN "
            f"-- {why}) -- sizing the host semaphore at the historical default "
            f"of {FALLBACK_SLOTS} slots. os.cpu_count() is deliberately NOT used "
            "as a fallback: it is overridable per job on Python 3.13+, and a cap "
            "two lanes can disagree about is worse than a cap that is merely "
            "not tailored."
        )
        return FALLBACK_SLOTS
    if os.environ.get("PYTHON_CPU_COUNT") or "cpu_count" in getattr(sys, "_xoptions", {}):
        _note(
            "an interpreter CPU-count override is set in this environment and is "
            "being IGNORED for sizing -- the host cap describes a lock directory "
            "shared with other jobs, so it is read from the kernel. To change the "
            "cap, set HSTACK_CI_HOST_SEMAPHORE_SLOTS host-wide."
        )
    slots = max(1, cores // WORKERS_PER_LANE)
    _note(
        f"host semaphore sized to {slots} slot(s) from {cores} cores / "
        f"{WORKERS_PER_LANE} workers per lane"
    )
    return slots


def _resolve_lock_dir() -> str | None:
    """Resolve the shared lock directory, or None to fail open."""
    explicit = os.environ.get("HSTACK_CI_HOST_SEMAPHORE_DIR")
    if explicit:
        return explicit if os.path.isabs(explicit) else None
    home = os.environ.get("HOME") or ""
    if not home or not os.path.isabs(home):
        return None
    return os.path.join(home, ".hstack-ci-host-semaphore")


# The names the loading script binds back onto itself.
__all_moved__ = (
    'ADMISSION_ENV', 'ADMISSION_MEMORY', 'ADMISSION_MODULE', 'ADMISSION_SLOTS', 'DECLARATION_INVALID',
    'FALLBACK_SLOTS', 'GOVERNED_BY_POOL', 'GOVERNED_LOCALLY', 'HELD_MARKER', 'MARKER_FAILED_OPEN',
    'MARKER_SLOT_HELD', 'POOL_DISABLED', 'POOL_DISABLED_VALUES', 'POOL_DOC', 'POOL_REQUIRED',
    'POOL_REQUIRED_VALUES', 'SMALL_HOST_WORKERS', 'WORKERS_PER_LANE', 'WORKER_MEMORY_MIB', 'XDIST_WORKERS_ENV',
    '_derived_slots', '_exec_with_lock', '_host_cores', '_host_memory_mib', '_lane_workers', '_note', '_positive_int',
    '_report_inherited_marker', '_resolve_lock_dir', '_run', '_warn',
)
