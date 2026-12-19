"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent import RunnerLaunchAgentError
    from runner_launchagent_part01 import RunnerIdentityMismatchError, RunnerSkipDeclarationConflictError
    from runner_launchagent_part02 import _SkipDeclaration, _SkipList
    from runner_launchagent_part03 import _Evidence, _LaunchdJob
    from runner_launchagent_part04 import _Observation

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _absence_is_not_proof(job: _LaunchdJob, pids: list[int], placed: list[str], root: Path) -> str:
    """Why "nothing I looked at was inside" does not make an agent skippable."""

    return (
        f"none of the {len(placed)} paths the kernel reports across pid {job.pid} and its "
        f"{len(pids) - 1} descendants lies inside "
        f"runner root {root} ({_seam()._summarize(placed, len(placed))}); that is an ABSENCE over "
        "the window these probes ran in and not proof: any of those processes may chdir or "
        "exec into the root after its own probe, a process forked after the last list was "
        "taken is never probed at all"
    )


def _sources_unread(job: _LaunchdJob, evidence: _Evidence) -> str:
    """Why an observation that found nothing inside the root cannot even say that."""

    return (
        f"nothing places the job launchd reports as pid {job.pid} inside the runner root, and "
        f"{len(evidence.uncertain)} of the sources that could have are unreadable, so the "
        "absence of a finding says nothing about them "
        f"({_seam()._summarize(evidence.uncertain, len(evidence.uncertain))})"
    )


def _inside_root_observation(
    job: _LaunchdJob,
    pids: list[int],
    inside: list[str],
    root: Path,
    compared: int,
    unread: list[str],
) -> _Observation:
    """The positive finding: some process of this job reaches the runner root.

    ``unread`` is whatever failed while gathering. It does not change the
    verdict -- a positive is terminal for the DECISION -- but it is still
    reported, because "this finding is safe" was never a licence to drop the
    reasons on the way to the operator. Without it a failed lsof, pgrep or
    launchctl behind an inside-root placement never gets its return code,
    stderr or cause into the log (hstack#1542).
    """

    beside = (
        f"; {len(unread)} source(s) also failed while gathering, which does not change this "
        f"finding but is not silent either ({_seam()._summarize(unread, len(unread))})"
        if unread
        else ""
    )
    return _seam()._Observation(
        (
            f"launchd reports pid {job.pid} for this job and the kernel places that "
            f"process or one of its {len(pids) - 1} descendants inside runner "
            f"root {root} ({_seam()._summarize(inside, compared)}){beside}"
        ),
        "",
        "",
        True,
    )


def _decide_from_evidence(
    job: _LaunchdJob,
    pids: list[int],
    evidence: _Evidence,
    identity_changed: str,
    root: Path,
) -> _Observation:
    """Turn accumulated evidence into a verdict, positives first.

    The order encodes the monotonicity invariant: a POSITIVE finding is
    terminal and is answered before anything unreadable is even considered, so
    no probe failure can downgrade a process already observed reaching this
    runner. An UNPROVEN job identity comes next, because nothing may speak for
    it -- an operator declaration included. Only then does the uncertainty set
    get to speak, and only once all three are empty is the absence itself
    reported, still as an absence and never as a skip.

    This function CONSULTS NOTHING. Every source is attempted by the caller and
    handed in, including the identity re-check. Its predecessor, the
    process-set re-check, used to be probed from here -- after a return that an unreadable probe could reach first, so a
    detectable tree change was never classified and a declaration skipped a
    real owner (hstack#1542). Deciding is not a place to gather; that ordering
    is now enforced by a test, not by this comment.
    """

    if evidence.inside:
        # ``identity_changed`` is carried in alongside the gathering uncertainty
        # rather than dropped. The verdict is the same either way -- an
        # inside-root path is positive evidence whatever the recheck did -- but
        # a recheck that FAILED, or that saw the job's pid change under it, is a
        # fact about how well this run could observe, and reporting the verdict
        # without it hides that the observation was partly blind
        # (hstack#1542 review).
        return _inside_root_observation(
            job,
            pids,
            evidence.inside,
            root,
            len(evidence.placed) + len(pids),
            _seam()._and_the_recheck(evidence.uncertain, identity_changed),
        )
    if identity_changed:
        # The uncertainty is carried HERE too. An unreadable lsof beside an
        # unproven identity is two facts about how blind this run was, and
        # reporting only the identity hid the failed probe, its return code
        # and its stderr from the operator -- the same drop this PR exists to
        # end, one branch to the right (review round 2 of hstack#1542).
        return _seam()._Observation(
            "", _seam()._also(identity_changed, _seam()._unread_sources_note(evidence)), "", True
        )
    if evidence.uncertain:
        return _seam()._unobservable(_sources_unread(job, evidence), bound=True)
    return _seam()._unobservable(_absence_is_not_proof(job, pids, evidence.placed, root), bound=True)


def _observe(label: str, path: Path, canonical_runner_root: Path) -> _Observation:
    """Report what launchd and the kernel show about this plist's job.

    The observation is a bounded set of concrete facts the kernel holds about
    processes that EXIST. It is usable only once it is BOUND -- launchd must
    name the plist the loaded job was created from, and that plist must be this
    candidate, because a shared Label proves nothing -- and it covers the
    reported process AND every descendant of it, because a supervisor outside
    the root that waits on an inside-root child is a real owner.

    What it can conclude is deliberately one-sided. Finding a path inside the
    runner root is a positive fact and settles the question against skipping.
    NOT finding one settles nothing: it is an absence over the window the
    probes ran in, and this function never converts it into a skip.

    Gathering is separated from deciding on purpose. The only returns before
    the gathering are the two states in which NO probe has run yet, so neither
    can discard a finding: launchd names no job for this plist at all, and
    therefore no process exists to observe. Everything after that accumulates
    (hstack#1542).
    """

    binding = _seam()._launchd_reported_job(label, path)
    if binding.job is None:
        return _seam()._unobservable(binding.reason, bound=binding.bound)
    # A tree that cannot be FULLY listed does not stop the processes that WERE
    # discovered from being probed: whatever they show is real evidence, and
    # the descendants that could not be enumerated are recorded as uncertainty
    # beside it. Discovery is partial-safe, so this list holds every pid found
    # before the failure, not just the one launchd reported.
    # The identity is recorded BEFORE the first probe and re-checked after the
    # last, so every probe in between is bracketed by it (hstack#1752).
    identity = _seam()._job_identity(label, path, binding.job)
    pids, tree_reason = _seam()._job_process_tree(binding.job.pid)
    probed = pids or [binding.job.pid]
    evidence = _seam()._gather_evidence(probed, canonical_runner_root)
    evidence = _seam()._merged(evidence, _seam()._late_children(binding.job.pid, probed, canonical_runner_root))
    # EVERY source is attempted before anything is decided, this one included.
    # It is no longer probed from inside the decision, where a return reached
    # first would skip it (hstack#1542).
    identity_changed = _seam()._identity_changed(identity)
    # ``binding.reason`` is non-empty when launchctl failed but still printed a
    # usable report. The job it named is a positive and is kept; the failure is
    # recorded beside it rather than dropped, so the diagnostic still names the
    # return code and stderr.
    prior = [reason for reason in (binding.reason, tree_reason) if reason]
    if prior:
        evidence = evidence._replace(uncertain=[*prior, *evidence.uncertain])
    return _decide_from_evidence(
        binding.job, probed, evidence, identity_changed, canonical_runner_root
    )


def _declared_skip(
    label: str, path: Path, skip_list: _SkipList, line_number: int, unobservable: str
) -> RunnerIdentityMismatchError:
    """The verdict for an agent spared by a declaration BECAUSE nothing was observable.

    The message says plainly that the answer came from a declaration and not
    from evidence, and it carries the observation failure that made the
    declaration apply, so the output never reads as though the job was checked.
    """

    return _seam().RunnerIdentityMismatchError(
        f"LaunchAgent {label} at {path} is skipped ON THE OPERATOR SKIP LIST "
        f"{skip_list.source} line {line_number}, NOT on observed evidence: the launchd "
        f"and kernel checks ran first and could not decide, because {unobservable}",
        label=label,
    )


def _declaration_contradicted(
    label: str, path: Path, skip_list: _SkipList, line_number: int, observed: str
) -> RunnerSkipDeclarationConflictError:
    """The refusal for a declaration a positive observation disagrees with."""

    return _seam().RunnerSkipDeclarationConflictError(
        f"LaunchAgent {label} at {path} is DECLARED skippable by operator skip list "
        f"{skip_list.source} line {line_number}, but it was OBSERVED to reach this "
        f"runner: {observed}. Declared state: skippable. Observed state: reaches the "
        "runner root. The declaration is stale, or the plist at that path has been "
        f"replaced since it was written. Refusing to guess which side is right: remove "
        f"line {line_number} from {skip_list.source} if this plist is the one that "
        "reaches the runner",
        label=label,
    )


def _declared_label_mismatch(
    label: str, path: Path, skip_list: _SkipList, declaration: _SkipDeclaration
) -> RunnerSkipDeclarationConflictError:
    """The refusal for a declared path whose plist no longer carries the declared label.

    The path is the identity, so the file IS the one declared; the label is the
    operator's assertion about it, and it no longer holds. Honouring the line
    would skip a plist that has been rewritten since anybody looked at it.
    """

    return _seam().RunnerSkipDeclarationConflictError(
        f"LaunchAgent plist {path} is declared skippable by operator skip list "
        f"{skip_list.source} line {declaration.line}, which records "
        f"label {declaration.label!r}, but the plist at that path now "
        f"carries Label={label!r}. Declared state: skippable, as "
        f"{declaration.label}. Observed state: a different launchd job. The file has "
        "been replaced under a standing declaration; re-check what it now does and "
        f"update or remove line {declaration.line}",
        label=label,
    )


def _declaration_withheld(declaration: _SkipDeclaration, skip_list: _SkipList, why: str) -> str:
    """Why a declaration about THIS plist was not applied to it."""

    return (
        f"{why}; operator skip list {skip_list.source} line {declaration.line} declares "
        "this plist, but launchd does not report it as the origin of any loaded job, so "
        "there is nothing to confirm the declaration is still about a job that exists "
        "and it is withheld rather than inherited"
    )


def _both_reasons(
    outranking: RunnerLaunchAgentError | None, other: RunnerLaunchAgentError | None
) -> RunnerLaunchAgentError | None:
    """The error to raise when two independent checks each produced one.

    Precedence is preserved -- ``outranking`` decides the TYPE, and therefore
    the exit code -- while the other reason is kept in the message. Dropping it
    was how a built-up observation, with its return codes and stderr, vanished
    behind a one-line declaration complaint.
    """

    if outranking is None:
        return other
    if other is None:
        return outranking
    # Widened IN PLACE rather than rebuilt by type: these subclasses carry
    # their own constructor arguments (a Label, for one), so reconstructing
    # would either drop them or need a registry that drifts from the classes.
    outranking.args = (_seam()._also(str(outranking), str(other)),)
    return outranking


def _stale_declaration_error(
    label: str, path: Path, skip_list: _SkipList
) -> RunnerSkipDeclarationConflictError | None:
    """The exit-5 error when a declaration no longer matches its plist, else None.

    Returned as a VALUE and applied at the single exit of ``_service_identity``,
    which is the only place a verdict becomes a raise. Placing the check "first"
    was not enough: a route that returned earlier still bypassed it, and the
    inert plist did exactly that. A guard reached from one branch is a guard the
    other branches skip, however early in the function it sits (hstack#1542).

    ``label`` is empty when the plist has no usable Label at all. That is not a
    reason to ignore a declaration naming this path -- it is the strongest
    evidence the file was replaced since the operator wrote the line.
    """

    declaration = _seam()._declaration_for(path, skip_list)
    if declaration is None:
        return None
    if not label:
        return _seam().RunnerSkipDeclarationConflictError(
            f"LaunchAgent plist {path} is declared skippable by operator skip list "
            f"{skip_list.source} line {declaration.line}, which records "
            f"label {declaration.label!r}, but the plist at that path now "
            "carries no usable Label at all. Declared state: skippable, as "
            f"{declaration.label}. Observed state: a plist launchd cannot address. The "
            "file has been replaced under a standing declaration; re-check what it now "
            f"is and update or remove line {declaration.line}",
            label=declaration.label,
        )
    if declaration.label != label:
        return _declared_label_mismatch(label, path, skip_list, declaration)
    return None


class _IdentityVerdict(NamedTuple):
    """Every outcome of the identity check, carried as a VALUE.

    ``error`` is ``None`` exactly when the plist is this runner's own service.
    ``label`` is the plist's launchd Label, or ``""`` when it has none usable --
    which is itself something the declaration guard needs to see.

    Nothing below ``_service_identity`` raises a verdict. They return one, and
    the single exit converts it, so no route can produce an answer without
    passing the guard that sits there (hstack#1542).
    """

    label: str
    error: RunnerLaunchAgentError | None


class _IdentityContext(NamedTuple):
    """The resolved facts every WorkingDirectory branch needs, computed once."""

    label: str
    path: Path
    canonical_runner_root: Path
    program: Path
    program_source: str
    expected_program: Path
    # True when the invocation names ``expected_program`` ANYWHERE, including as
    # an argument to a wrapping interpreter. See ``_names_runner_service``.
    names_expected_program: bool
    skip_list: _SkipList


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_IdentityContext', '_IdentityVerdict', '_absence_is_not_proof', '_both_reasons', '_decide_from_evidence',
    '_declaration_contradicted', '_declaration_withheld', '_declared_label_mismatch', '_declared_skip',
    '_inside_root_observation', '_observe', '_sources_unread', '_stale_declaration_error',
)
