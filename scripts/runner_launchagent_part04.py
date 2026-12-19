"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent_part03 import _Evidence, _LaunchdJob

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _lsof_descriptor_paths(stdout: str) -> list[tuple[str, str]]:
    """Pair every absolute name in ``lsof -Ffn`` output with its descriptor."""

    observed: list[tuple[str, str]] = []
    descriptor = ""
    for line in stdout.splitlines():
        if line.startswith("f"):
            descriptor = line[1:]
        elif line.startswith("n/"):
            # Only absolute names are paths. lsof also reports sockets, pipes
            # and kernel objects on this line, and none of them can be placed
            # inside or outside a directory.
            observed.append((descriptor, line[1:]))
    return observed


def _kernel_process_paths(pid: int) -> tuple[list[tuple[str, str]], str]:
    """Every path the kernel reports for ``pid``, across ALL its descriptors.

    Not a chosen few: the working directory and executable image alone miss an
    interpreter running a script inside the runner root, which appears instead
    as an open regular file or a mapped region. ``lsof`` is the same authority
    ``_pgrep_runner_process`` already uses to authenticate a runner process
    against its kernel-loaded vnode, rather than against an argv string any
    process can spell.

    A process that reports neither a cwd nor a txt image has not been placed at
    all; that is a failed observation, not an empty one.
    """

    try:
        result = subprocess.run(
            [_seam()._LSOF_BIN, "-a", "-p", str(pid), "-Ffn"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        return [], f"{_seam()._LSOF_BIN} could not run for pid {pid}: {exc}"
    observed = _lsof_descriptor_paths(result.stdout)
    if result.returncode != 0:
        detail = " ".join(result.stderr.split()) or "no stderr"
        # Parsed BEFORE this branch, and returned through it: lsof writes each
        # file as it walks them, so a non-zero exit can follow perfectly good
        # output. Discarding it threw away a working directory inside the
        # runner root and a bound declaration then skipped a real owner
        # (hstack#1542).
        return observed, (
            f"{_seam()._LSOF_BIN} could not report the open files of pid {pid} "
            f"(rc={result.returncode}: {detail})"
        )
    missing = [name for name in _seam()._REQUIRED_DESCRIPTORS if all(name != seen for seen, _ in observed)]
    if missing:
        # Partial-safe for the same reason as the process walk: the paths lsof
        # DID report are returned beside the reason. Discarding them threw away
        # a working directory inside the runner root whenever the txt image was
        # absent -- a positive already in hand, lost to an incomplete report
        # (hstack#1542).
        return observed, (
            f"{_seam()._LSOF_BIN} reported no {' or '.join(missing)} for pid {pid}, so the process "
            "could not be placed inside or outside a runner root on kernel state alone"
        )
    return observed, ""


def _place_paths(
    pid: int, paths: list[tuple[str, str]], canonical_runner_root: Path
) -> _Evidence:
    """Sort one process's reported paths into inside / uncertain / compared.

    A path that will not canonicalise makes THAT path unknown and nothing
    else. The paths beside it were still placed, and any of them found inside
    the root is still a positive.
    """

    inside: list[str] = []
    uncertain: list[str] = []
    placed: list[str] = []
    for descriptor, value in paths:
        entry = f"pid {pid} {descriptor}={value}"
        try:
            # Strict resolution is what makes a failure VISIBLE: the plain form
            # invents a best-effort answer for a path whose components do not
            # resolve -- EACCES, ELOOP, a deleted directory -- so the branch
            # below was nearly unreachable and a confident placement stood in
            # for an honest unknown (hstack#1542).
            #
            # ``Path.resolve(strict=True)`` and not ``os.path.realpath(...,
            # strict=True)``: this module is executed by the host's
            # ``/usr/bin/python3``, which is 3.9 on macOS, and the realpath
            # keyword only exists from 3.10. RuntimeError is in the except
            # clause for the same reason -- that is what 3.9 raises for a
            # symlink loop. Same call and same handler as
            # ``_runner_process_root_spellings`` already uses.
            resolved = Path(value).resolve(strict=True)
        except (OSError, RuntimeError, ValueError) as exc:
            # A failure to resolve is not permission to forget what the path
            # SAYS. ``lsof`` routinely reports files that are open but deleted,
            # and one of those inside the runner root is a process reaching this
            # runner exactly as much as a resolvable one is. So an unresolvable
            # path may still be a POSITIVE; what it may never become is
            # "outside", because the component that would not resolve is
            # precisely the one that could have led back in.
            if _spells_inside_root(value, canonical_runner_root):
                placed.append(entry)
                inside.append(entry)
                continue
            uncertain.append(
                f"the {descriptor} path {value!r} of pid {pid} could not be canonicalised "
                f"({exc}), and does not spell a location inside the runner root either, so "
                "it could not be placed inside or outside it"
            )
            continue
        placed.append(entry)
        if resolved == canonical_runner_root or canonical_runner_root in resolved.parents:
            inside.append(entry)
    return _seam()._Evidence(inside, uncertain, placed)


def _spells_inside_root(value: str, canonical_runner_root: Path) -> bool:
    """Whether an UNRESOLVABLE path still names a location inside the runner root.

    Used only after strict resolution failed, and only in the direction that
    adds evidence. Both the best-effort resolution and the plain absolute form
    are tried, because a deleted leaf resolves its parents happily while an
    unreadable parent resolves nothing at all.
    """

    for spelling in (os.path.realpath(value), os.path.abspath(value)):
        candidate = Path(spelling)
        if candidate == canonical_runner_root or canonical_runner_root in candidate.parents:
            return True
    return False


def _gather_evidence(pids: list[int], canonical_runner_root: Path) -> _Evidence:
    """Ask the kernel about EVERY process, and keep whatever it answers.

    No process failing short-circuits another, and no failure discards what an
    earlier one established. This function only accumulates; the verdict is
    ``_decide_from_evidence``'s job.
    """

    inside: list[str] = []
    uncertain: list[str] = []
    placed: list[str] = []
    for pid in pids:
        # A reason and a result are not alternatives. A probe may report some
        # paths AND fail to report others, and both halves are kept: the reason
        # goes to uncertainty, the paths are still placed (hstack#1542).
        paths, reason = _kernel_process_paths(pid)
        if reason:
            uncertain.append(reason)
        if paths:
            found = _place_paths(pid, paths, canonical_runner_root)
            inside.extend(found.inside)
            uncertain.extend(found.uncertain)
            placed.extend(found.placed)
    return _seam()._Evidence(inside, uncertain, placed)


class _Observation(NamedTuple):
    """What the launchd/kernel checks saw, and how much it settles.

    Exactly one of the three reasons is set, and NONE of them establishes
    foreignness -- there is no such outcome (hstack#1542):

    * ``inside_root`` -- a POSITIVE fact: a path really was inside the runner
      root. The agent reaches this runner, ownership stays UNKNOWN, and no
      declaration may say otherwise.
    * ``unstable`` -- what was probed is not PROVABLY the job: launchd's pid
      changed, the pid was reused (its start time moved), or its start time
      could not be read. Nothing may speak for this, including a declaration,
      because the probes may have observed some other process entirely. A
      child set that merely churned is NOT this state (hstack#1752).
    * ``inconclusive`` -- nothing usable could be observed, INCLUDING the case
      where every observed path lay outside the root, which is an absence over
      a sampled window rather than proof. This is the only outcome an operator
      declaration may speak for.

    ``bound`` is orthogonal: it says launchd itself named this plist as the
    origin of the job it has loaded. A declaration is applied only to a
    candidate launchd bound this way.
    """

    inside_root: str
    unstable: str
    inconclusive: str
    bound: bool


def _unobservable(reason: str, *, bound: bool) -> _Observation:
    return _Observation("", "", reason, bound)


def _process_start(pid: int) -> tuple[str, str]:
    """The kernel's start time for ``pid``, or why it could not be read.

    Half of a process's STABLE identity: a pid alone is recycled by the kernel,
    so "the same pid before and after the probes" does not mean "the same
    process". A pid paired with the instant it started does (hstack#1752).
    ``LC_ALL=C`` because BSD ps localizes ``lstart`` and the value is compared,
    not parsed; whole-second resolution is enough because reusing a pid inside
    the second its previous owner started would need a full pid-space wrap.
    """

    try:
        result = subprocess.run(
            [_seam()._PS_BIN, "-o", "lstart=", "-p", str(pid)],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError as exc:
        return "", f"{_seam()._PS_BIN} could not read the start time of pid {pid}: {exc}"
    started = " ".join(result.stdout.split())
    if result.returncode != 0 or not started:
        detail = " ".join(result.stderr.split()) or "no stderr"
        return started, (
            f"{_seam()._PS_BIN} could not read the start time of pid {pid} "
            f"(rc={result.returncode}: {detail})"
        )
    return started, ""


class _JobIdentity(NamedTuple):
    """What makes the observed job THE job: launchd's pid and when it started.

    Bound to one candidate by ``label`` and ``path`` (launchd named this plist
    as the job's origin) and judged against one runner root, so the full
    identity is label + runner directory + pid + start time. ``unproven`` is
    set when the start time could not be read, which leaves the identity
    unprovable and therefore never stable.
    """

    label: str
    path: Path
    job: _LaunchdJob
    started: str
    unproven: str


def _job_identity(label: str, path: Path, job: _LaunchdJob) -> _JobIdentity:
    """Record the job's stable identity BEFORE any process is probed."""

    started, reason = _seam()._process_start(job.pid)
    unproven = (
        f"the start time of pid {job.pid}, which launchd reports for {label}, could not be "
        f"read, so the process the probes observe cannot be proven to be the job: {reason}"
        if reason
        else ""
    )
    return _JobIdentity(label, path, job, started, unproven)


def _identity_changed(identity: _JobIdentity) -> str:
    """Empty when launchd still runs the SAME process; else why nothing may speak for it.

    This replaces comparing the job's whole process set across two samples
    (hstack#1752). That comparison could never pass for a supervisor that forks
    and reaps workers -- PostgreSQL recycles backends and io workers while
    idle -- so an operator declaration about such a job was withheld forever,
    and it proved nothing when it did pass, since a child can appear and exit
    between two samples. A changing CHILD set is not a change of identity: the
    children that appeared are probed too (``_late_children``). What must hold
    still is the job itself -- launchd still names this plist, still reports
    the same pid, and that pid still has the start time it had before the
    probes, which is what rules out a restart or a recycled pid.
    """

    if identity.unproven:
        return identity.unproven
    before = identity.job.pid
    binding = _seam()._launchd_reported_job(identity.label, identity.path)
    if binding.job is None or binding.job.pid != before:
        after = "no running pid" if binding.job is None else f"pid {binding.job.pid}"
        return _seam()._also(
            f"launchd reported pid {before} for {identity.label} before the probes and "
            f"{after} after them, so the process probed is not the process the job runs",
            binding.reason,
        )
    started, reason = _seam()._process_start(before)
    if reason:
        return (
            f"the start time of pid {before} could not be re-read after the probes, so a "
            f"recycled pid cannot be ruled out: {reason}"
        )
    if started != identity.started:
        return (
            f"pid {before} started at {identity.started!r} before the probes and at "
            f"{started!r} after them: the pid was REUSED by a different process, so the "
            "process probed is not the process the job runs"
        )
    return ""


def _late_children(pid: int, probed: list[int], root: Path) -> _Evidence:
    """Probe the processes the job forked while the first sweep was running.

    Only ADDS evidence: a late child found inside the runner root is a positive
    like any other, and one that could not be listed is uncertainty. Children
    that exited are simply gone -- a positive already recorded for them stands.
    """

    recheck, reason = _seam()._job_process_tree(pid)
    evidence = _gather_evidence([child for child in recheck if child not in probed], root)
    if not reason:
        return evidence
    return evidence._replace(uncertain=[
        f"the processes owned by the job rooted at pid {pid} could not be re-listed after "
        f"they were probed, so a child forked during the probes may not have been probed: "
        f"{reason}",
        *evidence.uncertain,
    ])


def _merged(first: _Evidence, second: _Evidence) -> _Evidence:
    """Both gatherings, neither trading against the other."""

    return _seam()._Evidence(
        [*first.inside, *second.inside],
        [*first.uncertain, *second.uncertain],
        [*first.placed, *second.placed],
    )


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_JobIdentity', '_Observation', '_gather_evidence', '_identity_changed', '_job_identity',
    '_kernel_process_paths', '_late_children', '_lsof_descriptor_paths', '_merged', '_place_paths',
    '_process_start', '_spells_inside_root', '_unobservable',
)
