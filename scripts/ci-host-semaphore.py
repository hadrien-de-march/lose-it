#!/usr/bin/env python3
"""Host-level counting semaphore for heavy CI lanes on a shared runner host.

WHY THIS EXISTS
    GitHub Actions ``concurrency`` groups are scoped to a single repository, so
    each repo's heavy quality lane serialises against ITSELF but never against
    the OTHER repos whose self-hosted runners live on the same physical host.
    With N runner listeners spread across repos (hstack, QTP, DS, KLLM, ...),
    up to N heavy pytest lanes -- each ``pytest -n 8`` -- start at once and
    oversubscribe the cores. Observed on the shared M4: 12 listeners,
    1-minute load average 87 on 16 cores; jobs crawl, hit timeouts, orphan into
    zombies, and get cancelled. This wraps the heavy lane in a counting
    semaphore whose lock lives at a HOST-absolute path shared by every repo on
    the host, capping concurrent heavy lanes to HSTACK_CI_HOST_SEMAPHORE_SLOTS
    regardless of listener count.

USAGE
    ci-host-semaphore.py run [--cpu N|auto] [--memory-mib M] [--class C]
                             [--label L] -- <command> [args...]
    Runs <command> while holding one of the N slots; releases on exit.

    The flags declare what the lane really uses (hstack#1749 PR 3). Defaults
    are ``--cpu 8`` (``WORKERS_PER_LANE``; fewer on a host with fewer cores or
    too little memory, see ``_lane_workers``), class ``$HSTACK_COMPUTE_CLASS`` or
    ``ci``, label ``ci-host-semaphore``, and no memory figure (the pool's
    class profile prices it). ``--cpu auto`` is the lesser of this host's cores
    and the pool's usable CPU; with no pool configured it is the host's cores.
    ``--cpu`` also becomes the width exported to the command. Under a
    configured pool, exit 75 means admission was REFUSED and NOTHING ran; the
    refusal is annotated as such, and the admission wait is charged to the
    lane's own job clock (``ci_pool_client.wait_budget``).

CONFIG (environment)
    HSTACK_CI_HOST_SEMAPHORE_SLOTS
        Max concurrent heavy lanes on the host. Explicit and always wins. When
        UNSET the cap is DERIVED from this host: ``max(1, cores // 8)``. The
        rule that produced the historical default is the rule itself -- a
        16-core box running ``pytest -n 8`` fits two, 2x8 = 16 -- so a 16-core
        host still resolves to 2 while a 10-core laptop resolves to 1 instead of
        being handed a cap sized for a machine 1.6x its size.

        HOST-WIDE, NOT PER-JOB. Every process sharing the lock directory must
        compute the SAME cap: the slots are numbered files in one directory, so
        two processes that disagree about N do not negotiate -- the one with the
        larger N simply takes a slot the other does not know exists, and the
        host cap silently becomes the maximum of the two. Set this in the host's
        environment if at all, never in one repo's workflow.
    HSTACK_CI_HOST_SEMAPHORE_TIMEOUT_SECONDS
        Seconds to wait for a free slot before FAILING OPEN (default 720).
        BOUNDED BY THE CALLER'S JOB TIMEOUT: this wait is charged to the
        job that is waiting, so wait + test-run must fit inside that job's
        budget or the fail-open below can never be reached and the job is
        cancelled instead (hstack#1645).

        PER-LANE, NOT HOST-WIDE (hstack#2885). Unlike the slot cap above, each
        waiting lane reads this in its OWN process (the legacy lock path in
        ``ci_host_semaphore_part03.py`` and ``_pool_argv`` in
        ``ci_host_semaphore_part02.py``); no other process consults it, so lanes
        that disagree about it cannot corrupt the host cap. A short lane may
        therefore lower it in its own job env -- e.g. 60-90 s for a lane whose
        whole run is ~90 s. After the wait the lock path runs the command
        unguarded (fail open); under a configured pool the refusal is exit 75
        with nothing run (see USAGE). The 720 s default stays: it fits
        hstack's long heavy lanes.
    HSTACK_CI_HOST_SEMAPHORE_DIR
        Lock directory. MUST be a host-absolute path shared across every repo's
        runner (default ``$HOME/.hstack-ci-host-semaphore`` -- under $HOME so
        the per-job $TMPDIR isolation and /tmp sweeps cannot fragment or delete
        it, and same-user runners across repos share one lock namespace).
    HSTACK_CI_HOST_SEMAPHORE_POLL_SECONDS
        Slot re-probe interval while waiting (default 5).
    HSTACK_COMPUTE_POOL_DISABLED
        ``0`` (default) or ``1``. ``1`` declares that this lane does NOT enter a
        shared host-compute pool even when the host has one configured: the flock
        semaphore described above governs it instead. Any other value is REFUSED
        rather than guessed, because the two readings of a typo are opposite ones
        and the lane cannot tell which was meant.

        WHY A LANE WOULD DECLARE THIS. The pool admits by a CPU budget --
        capacity minus a reserve, shared with every workload class on the host --
        and it never fails open: an exhausted wait or a refusing host guard is a
        hard exit 75. Both halves are right for work that can be requeued. Both
        are wrong for a lane whose wait is charged to a GitHub job budget that
        cannot be raised (hstack#1645) and whose exit 75 is indistinguishable, in
        a check rollup, from a failing test.

        The sharper reason is the CURRENCY. hstack's audit has measured three
        times, on the host that carries this pool, that CPU is not the resource
        the heavy lane runs out of: lanes timed out at 45 minutes while the box
        reported 58-64% CPU idle across seven samples, and its load figure was
        found to be uninterpretable rather than a proxy for either CPU or memory
        (docs/ci_optimization_audit.d/1783-the-constraint-is-not-cpu.bottleneck.md).
        So a CPU-priced gate refuses this lane on behalf of a resource that is
        not the one in short supply, and on 2026-09-12 that is what reddened a
        whole board: four lanes refused at the 720s deadline, three killed
        mid-suite by the pool's running-payload guard when an unmanaged trainer
        appeared, none of them with a failing test (hstack#1882).

        What the opt-out does NOT claim is that the host is healthy or that
        nothing should bound the lane. The flock semaphore still caps concurrent
        heavy lanes across every repo on the box, which is the cap this suite was
        actually sized against. It is an explicit DECLARATION, never a fallback:
        the pool path still refuses rather than failing open, and a lane that
        means to be governed locally has to say so here.

        READ FIRST, ahead of every other branch here, including the
        already-admitted one. A lane that has declared itself out of the pool has
        no stake in whether this host's pool configuration is readable, so an
        unreadable one must not refuse it. The consequence worth naming is the
        nested case: if an ancestor DID take a pool admission and an inner
        invocation then declares the opt-out, the inner one takes a flock slot
        rather than running straight through on the ancestor's admission. That
        double-counts one lane against the local cap; it cannot deadlock, because
        the flock path fails open. Preferring that to the alternative is
        deliberate -- the alternative is a lane that says it is locally governed
        and is not.

    HSTACK_COMPUTE_POOL_REQUIRED
        ``0`` (default, also when unset) or ``1``. ``1`` is a HOST declaration,
        set in each runner's ``.env`` on a shared host: this host has a compute
        pool, and a lane that cannot find it must not quietly fall back to the
        lock-file semaphore below (hstack#1749 ruling 4(b), operator decision
        2026-10-03). With it set and no pool configured, ``run`` exits 75 and
        names the host, the missing config and executable, and the two ways
        out; nothing runs. Unset, every path is exactly what it was before the
        flag existed, which is what hosts without a pool (a laptop, a
        GitHub-hosted runner) rely on. Any other value is REFUSED (exit 75).

        It conflicts with ``HSTACK_COMPUTE_POOL_DISABLED=1``: "this host's lanes
        must use the pool" and "this lane does not use the pool" cannot both
        hold, and neither can be guessed to win, so the pair exits 75 naming
        both. The hermetic test helper sets DISABLED after dropping every
        ``HSTACK_COMPUTE_*`` variable, so it never meets REQUIRED.

        Named in the same fixed ``HSTACK_COMPUTE_*`` namespace as the pool
        knobs it qualifies, not a per-repo prefix: it describes the HOST, and
        every repo's copy of this script on that host must read the same name.

    HSTACK_CI_HOST_ADMISSION
        ``memory`` (default, also when unset) or ``slots``. ``memory`` adds the
        memory-priced admission gate in the sibling ``ci_host_admission.py``
        (hstack#1749; the operator's 2026-09-26 ruling on hstack#1696/#1749): a
        lane is admitted while the host's available memory after admitting it
        stays above a floor, its declared CPU fits the cores, AND it can take
        one of the slots above. Holding a slot is what lets a slot-mode lane
        count a memory-mode one, and keeps an explicit
        HSTACK_CI_HOST_SEMAPHORE_SLOTS (the operator's override) a cap on BOTH
        modes. The wait, the timeout, the fail-open at the
        deadline and the re-entrancy marker are the same as the slot path, so
        hstack#1645's budget arithmetic holds unchanged. If the gate cannot
        measure the host it says so and falls back to the slot path, which is
        still a bound. Any other value is REFUSED (exit 75), not guessed.

        DEFAULT ``memory`` since hstack#1749 PR 2, under the operator's
        2026-09-26 ruling. ``slots`` is the ROLLBACK: it restores the pure
        lane-counting path. Set it host-wide (the runner's ``.env``) to roll
        back every repo on the host, or per repo via ``.hstack.yaml:
        ci_host_admission: slots``, which renders the export into the quality
        step. An explicit HSTACK_CI_HOST_SEMAPHORE_SLOTS caps lanes in both
        modes, so the ``SLOTS=1`` stopgap keeps holding after the flip.

SAFETY INVARIANTS (a bug here could stall EVERY repo on the host -- all hold):
    1. CRASH-SAFE. Each slot is an advisory ``flock`` held on a dedicated file
       descriptor. flock(2) ties the lock to the holding process; when this
       process exits OR is killed (SIGKILL included), the kernel releases the
       lock. No stale lock can outlive its job -- unlike a mkdir/pidfile lock,
       which would leak a slot on every crash and eventually deadlock.
    2. FAIL-OPEN. Every degradation -- invalid config, an unusable lock dir, a
       missing primitive, or no slot freeing within the timeout -- runs the
       command UNGUARDED with a loud ``::warning::`` instead of blocking. Worst
       case degrades to today's oversubscription; it can NEVER deadlock the
       fleet.
    3. NON-BLOCKING. Slots are probed with ``LOCK_NB`` (never a blocking flock
       that could hang uninterruptibly) with a bounded sleep between sweeps.

Portable to macOS: ``fcntl.flock`` maps to the BSD ``flock(2)`` present on
macOS, so no util-linux ``flock`` binary is required.
"""

from __future__ import annotations

import errno  # noqa: F401
import fcntl  # noqa: F401
import importlib.util  # noqa: F401
import os
import socket  # noqa: F401
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import NamedTuple  # noqa: F401


class _HostGlobals:
    """This script's globals, read at call time: what the moved code saw as its own globals before the split.

    A name missing here falls back to builtins, exactly as a module-global lookup does. Built from
    ``globals()`` rather than ``sys.modules[__name__]`` so a script loaded without a ``sys.modules`` entry
    (``spec.loader.exec_module`` alone) still works."""

    __slots__ = ("_namespace",)

    def __init__(self, namespace: dict[str, object]) -> None:
        self._namespace = namespace

    def __getattr__(self, name: str) -> object:
        try:
            return self._namespace[name]
        except KeyError:
            import builtins

            try:
                return getattr(builtins, name)
            except AttributeError:
                raise AttributeError(f"{self._namespace.get('__name__')!r} has no attribute {name!r}") from None


def _load_split_part(stem: str, earlier: dict[str, object]) -> ModuleType:
    """Load ONE private copy of the sibling part ``stem`` for THIS ``ci-host-semaphore`` instance (#1489 size cap).

    Tests load this script by path, several times and under different names, and patch names on the copy
    they loaded. A cached bare-name import would bind every instance to the first one, so each instance
    loads its own parts, tells them which instance they belong to (``_HOST``), and hands them the names
    of the parts loaded before them."""
    import importlib.util as _importlib_util

    host = _HostGlobals(globals())
    spec = _importlib_util.spec_from_file_location(f"{__name__}.{stem}", Path(__file__).with_name(f"{stem}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"ci-host-semaphore: cannot load sibling part {stem}.py next to {__file__}")
    part = _importlib_util.module_from_spec(spec)
    part.__dict__.update(earlier)
    part.__dict__["_HOST"] = host
    # Registered first, like any import: dataclasses look the defining module up while it executes.
    sys.modules[spec.name] = part
    spec.loader.exec_module(part)
    return part


def _moved_names(part: ModuleType) -> dict[str, object]:
    """The names ``part`` defines for this script (its ``__all_moved__``), by name."""
    return {name: getattr(part, name) for name in part.__all_moved__}


_SPLIT_EARLIER: dict[str, object] = {}
_ci_host_semaphore_part01_part = _load_split_part("ci_host_semaphore_part01", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_ci_host_semaphore_part01_part))
ADMISSION_MEMORY = _ci_host_semaphore_part01_part.ADMISSION_MEMORY
FALLBACK_SLOTS = _ci_host_semaphore_part01_part.FALLBACK_SLOTS
HELD_MARKER = _ci_host_semaphore_part01_part.HELD_MARKER
MARKER_FAILED_OPEN = _ci_host_semaphore_part01_part.MARKER_FAILED_OPEN
WORKERS_PER_LANE = _ci_host_semaphore_part01_part.WORKERS_PER_LANE
_lane_workers = _ci_host_semaphore_part01_part._lane_workers
_report_inherited_marker = _ci_host_semaphore_part01_part._report_inherited_marker
_run = _ci_host_semaphore_part01_part._run
_ci_host_semaphore_part02_part = _load_split_part("ci_host_semaphore_part02", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_ci_host_semaphore_part02_part))
_acquire_and_run = _ci_host_semaphore_part02_part._acquire_and_run
_ci_host_semaphore_part03_part = _load_split_part("ci_host_semaphore_part03", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_ci_host_semaphore_part03_part))
_admission_mode = _ci_host_semaphore_part03_part._admission_mode
_export_lane_width = _ci_host_semaphore_part03_part._export_lane_width
_memory_admission = _ci_host_semaphore_part03_part._memory_admission
_remaining = _ci_host_semaphore_part03_part._remaining
_request_from_argv = _ci_host_semaphore_part03_part._request_from_argv
_semaphore_limits = _ci_host_semaphore_part03_part._semaphore_limits
_shared_compute = _ci_host_semaphore_part03_part._shared_compute
# Every moved name is bound back here, so callers and tests keep using this module's attributes.
globals().update({name: value for name, value in _SPLIT_EARLIER.items() if name not in globals()})


# WHICH LANES THIS DESCRIBES: all of them, since hstack#1754.
#
# It models the CI lane, which really does run ``pytest -x -q -n 8``, AND
# ``run-local-quality-gate.sh``, which funnels through this same semaphore.
# Before hstack#1754 the local gate defaulted to ``-n auto`` -- the whole
# machine -- so on a host large enough for several slots each local-gate lane
# used far more than ``WORKERS_PER_LANE`` workers and the slot arithmetic
# understated the load (observed: a consumer CI lane running the gate at 16
# workers behind no host gate at all). The width now reaches a lane from this
# constant, cut to what the host holds (``_lane_workers``, hstack#7511), by
# TWO routes, because neither covers every lane alone:
#
# * ``main`` EXPORTS it (``XDIST_WORKERS_ENV``, unless already set) to every
#   command it wraps. That is what reaches a consumer whose gate delegates to
#   ``run-local-quality-gate.local.sh`` -- the gate ``exec``s that override
#   before its own width logic runs, so only the environment reaches it.
# * The gate ASKS this script (``workers-per-lane``) when nothing exported it,
#   which is every agent running the gate locally: the gate computes its
#   ``pytest`` argv BEFORE wrapping pytest in this semaphore.
#
# An explicitly set ``QUALITY_GATE_PYTEST_XDIST_WORKERS`` wins on both routes,
# so a lane that deliberately runs at a different width can -- but it then also
# disagrees with the cap this constant feeds, see above.


def main(argv: list[str]) -> int:
    # ``workers-per-lane`` prints the width a lane runs at on this host:
    # ``WORKERS_PER_LANE``, the constant the slot cap is computed from
    # (hstack#1754), cut to the host's cores and memory (hstack#7511). The
    # local quality gate takes its default ``pytest -n`` from it. Exact arity:
    # a stray argument is a usage error, not ignored.
    if len(argv) == 2 and argv[1] == "workers-per-lane":
        print(_lane_workers())
        return 0
    request = _request_from_argv(argv)
    if request is None:
        return 2
    _export_lane_width(request)

    shared = _shared_compute(request)
    if shared is not None:
        return shared

    inherited = os.environ.get(HELD_MARKER)
    if inherited:
        # An ancestor already made the semaphore decision for this subtree.
        # Acquiring here cannot add safety when a slot is held (the heavy work
        # is already counted against the host cap), and after an ancestor's
        # fail-open it would block for a second full timeout on slots the
        # ancestor just proved unavailable. See ``HELD_MARKER``.
        _report_inherited_marker(inherited)
        return _run(request.command, inherited)

    mode = _admission_mode()
    if mode is None:
        return 75
    limits = _semaphore_limits()
    if limits is None:
        return _run(request.command, MARKER_FAILED_OPEN)
    slots, timeout, poll, lock_dir = limits

    if mode == ADMISSION_MEMORY:
        deadline = time.monotonic() + timeout
        admitted = _memory_admission(request.command, lock_dir, deadline, poll, slots)
        if admitted is not None:
            return admitted
        timeout = _remaining(deadline)

    # Only a cap SMALLER than the historical one can be undercut by a pinned
    # copy; a larger one already covers every slot an old copy could take, so
    # there is nothing to sample and the loop is not asked to.
    return _acquire_and_run(request.command, slots, timeout, poll, lock_dir, watch_wider=slots < FALLBACK_SLOTS)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
