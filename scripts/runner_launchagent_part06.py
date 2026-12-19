"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent import RunnerLaunchAgentError
    from runner_launchagent_part02 import _SkipDeclaration, _SkipList
    from runner_launchagent_part05 import _IdentityContext, _IdentityVerdict

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _plist_label(data: dict[str, object], path: Path) -> _IdentityVerdict:
    """The plist's Label, or the verdict that it has no usable one."""

    if "Label" not in data:
        return _seam()._IdentityVerdict("", _seam().RunnerLaunchAgentInertError(
            f"LaunchAgent plist {path} parses but has no Label key at all, so launchd cannot "
            "load it and it manages no runner"
        ))
    label = data.get("Label")
    # A PRESENT Label is never proven inert, however unusable it looks to us:
    # launchd accepts any non-empty control-character-free string, so " " loads
    # as a job that may own this runner yet is invisible to the
    # whitespace-delimited ``launchctl list`` scan. Ownership is UNKNOWN here
    # (rc=2), which keeps the ownership scan from skipping a possible owner.
    if not isinstance(label, str) or not label.strip():
        return _seam()._IdentityVerdict("", _seam().RunnerLaunchAgentError(
            f"LaunchAgent plist {path} has Label={label!r}, which this verifier cannot "
            "compare against a runner service label; ownership is UNKNOWN"
        ))
    return _seam()._IdentityVerdict(label, None)


def _plist_program(
    data: dict[str, object], path: Path, label: str
) -> tuple[str, str, RunnerLaunchAgentError | None]:
    """The executable launchd will run, as ``(source, raw value, error)``."""

    configured_program = data.get("Program")
    if configured_program is not None:
        if not isinstance(configured_program, str) or not configured_program:
            return "", "", _seam().RunnerLaunchAgentError(
                f"LaunchAgent {label} at {path} has non-executable "
                f"Program={configured_program!r}"
            )
        return "Program", configured_program, None
    program_arguments = data.get("ProgramArguments")
    if (
        not isinstance(program_arguments, list)
        or not program_arguments
        or not isinstance(program_arguments[0], str)
        or not program_arguments[0]
    ):
        return "", "", _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} has no executable ProgramArguments.0"
        )
    return "ProgramArguments.0", program_arguments[0], None


def _names_runner_service(
    data: dict[str, object], program: Path, expected_program: Path
) -> bool:
    """True when ANY word of the invocation is this runner's own service.

    ``_plist_program`` reports only the executable, which for a WRAPPED service
    is the interpreter: ``Program=/bin/bash`` with ``ProgramArguments`` of
    ``["/bin/bash", "<root>/runsvc.sh"]`` runs THIS runner while reporting
    ``/bin/bash``. Every argument is therefore examined, not just argv0.

    The asymmetry is deliberate and is the whole point. Absence of the spelling
    still proves NOTHING -- a wrapper can compute the path it execs -- so this
    never makes a plist foreign. Presence anywhere in the invocation is a
    positive identity match, and a positive match is what the declaration
    fallback may not overturn (hstack#1542).
    """

    if program == expected_program:
        return True
    arguments = data.get("ProgramArguments")
    if not isinstance(arguments, list):
        return False
    for argument in arguments:
        # A relative word is skipped: canonicalizing it against this verifier's
        # CWD would invent a location launchd never resolves that way, which is
        # the same reason ``_decide_identity`` refuses a relative program.
        if not isinstance(argument, str) or not argument:
            continue
        if not Path(argument).is_absolute():
            continue
        try:
            resolved = _seam()._canonical(argument)
        except ValueError:
            # An embedded NUL, which a binary plist can carry and which
            # ``os.path.expanduser`` refuses. Skipping is not a judgement call:
            # no file on this platform has a NUL in its name, so the argument
            # cannot BE this runner's service, and absence is already the
            # non-answer this function returns for every argument it does not
            # recognise. What must not happen is the traceback and exit 1 this
            # produced, which the calling shell reads as a failed inspection
            # with no diagnostic to act on (hstack#1542).
            continue
        if resolved == expected_program:
            return True
    return False


def _skippable_or(context: _IdentityContext, message: str) -> RunnerLaunchAgentError:
    """The observation's verdict where the static proof fails closed, else ``message``.

    Consulted only where the static proof below would otherwise fail CLOSED as
    ownership-UNKNOWN. Every verdict that proof already reaches -- owned,
    expected-runner-root mismatch, relative paths -- is left exactly as it was.
    """

    verdict, reason = _classify_by_observation(
        context.label,
        context.path,
        context.canonical_runner_root,
        context.skip_list,
    )
    if verdict is not None:
        return verdict
    return _seam().RunnerLaunchAgentError(
        f"{message}; and this plist is not skippable on any other ground, because {reason}"
    )


def _owned_verdict(context: _IdentityContext, data: dict[str, object]) -> _IdentityVerdict:
    """The final checks once WorkingDirectory has bound this plist to THIS root."""

    # A custom label is still an owner (or at minimum ambiguous ownership), so
    # it must return rc=2 rather than the skippable proven-foreign rc=3.
    if not context.label.startswith("actions.runner."):
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent plist {context.path} has non-GitHub runner Label={context.label!r} "
            f"but targets runner root {context.canonical_runner_root}"
        ))
    if context.program != context.expected_program:
        # A custom wrapper can still launch that runner, so this is UNKNOWN/
        # ambiguous ownership (exit 2), never proven foreign (exit 3).
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {context.label} at {context.path} runs "
            f"{context.program_source}={context.program}, expected GitHub runner service "
            f"program {context.expected_program}"
        ))
    if data.get("RunAtLoad") is not True:
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {context.label} at {context.path} must preserve GitHub's "
            "RunAtLoad=true field"
        ))
    return _seam()._IdentityVerdict(context.label, None)


def _bound_root_verdict(
    context: _IdentityContext, data: dict[str, object], configured_root: str
) -> _IdentityVerdict:
    """The verdict once WorkingDirectory is a usable absolute path."""

    try:
        canonical_configured_root = _seam()._canonical(configured_root)
    except ValueError as exc:
        # The same NUL guard the Program value carries. A binary plist may hold
        # an absolute NUL-bearing WorkingDirectory, and ``os.path.realpath``
        # raises on it -- which escaped ``_service_identity``'s guarded exit and
        # killed ``verify-identity`` with a traceback and rc=1, a code the
        # calling shell reads as "failed to inspect" rather than as the
        # fail-closed UNKNOWN this is (hstack#1542 review round 15 HIGH).
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {context.label} at {context.path} has "
            f"WorkingDirectory={configured_root!r}, which cannot be canonicalised "
            f"({exc}); ownership is UNKNOWN"
        ))
    # Executable identity is authoritative over WorkingDirectory: if the launchd
    # invocation names THIS runner's own runsvc.sh anywhere, the job runs this
    # runner regardless of a differing WorkingDirectory -- e.g. a plist whose
    # WorkingDirectory (or its runsvc.sh) symlinks back here. Only an invocation
    # that never names our runsvc.sh can be proven foreign by WorkingDirectory;
    # misclassifying an owned second service as foreign (rc=3) makes the
    # ownership scan skip it and lets svc.sh install create duplicate ownership.
    if canonical_configured_root != context.canonical_runner_root:
        if not context.names_expected_program:
            return _foreign_root_verdict(context, canonical_configured_root, configured_root)
        # The invocation NAMES this runner's ``runsvc.sh`` but WorkingDirectory canonically
        # resolves to a DIFFERENT runner root. A WorkingDirectory that merely
        # symlinks back here already canonicalized EQUAL above, so this is a
        # genuinely foreign cwd bound to our service program: ambiguous ownership
        # (rc=2), never cleanly owned. ``verify_loaded_launchagent_snapshot``
        # calls this same function, so accepting it would let ``start`` select and
        # LOAD the plist and only then reject it post-mutation. Fail before
        # mutation; rc=2 keeps the ownership scan from skipping a genuinely-owned
        # second service (hstack#1457).
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {context.label} at {context.path} runs this runner's service "
            f"program {context.expected_program} but binds "
            f"WorkingDirectory={configured_root!r} to a different runner root "
            f"{canonical_configured_root}; ownership is ambiguous (expected runner root "
            f"{context.canonical_runner_root})"
        ))
    return _owned_verdict(context, data)


def _foreign_root_verdict(
    context: _IdentityContext, canonical_configured_root: Path, configured_root: str
) -> _IdentityVerdict:
    """The verdict for a plist bound to a DIFFERENT runner root by WorkingDirectory."""

    expected_configured_program = _seam()._canonical(canonical_configured_root / "runsvc.sh")
    if context.program != expected_configured_program:
        return _seam()._IdentityVerdict(context.label, _skippable_or(
            context,
            f"LaunchAgent {context.label} at {context.path} targets "
            f"WorkingDirectory={configured_root!r}, but "
            f"{context.program_source}={context.program} does not directly invoke that "
            f"runner's service {expected_configured_program}; an arbitrary wrapper may "
            f"still launch requested runner service {context.expected_program}, so foreign "
            "ownership cannot be proven",
        ))
    return _seam()._IdentityVerdict(context.label, _seam().RunnerIdentityMismatchError(
        f"LaunchAgent {context.label} at {context.path} directly targets foreign runner "
        f"root WorkingDirectory={configured_root!r} via {expected_configured_program}, "
        f"expected runner root {context.canonical_runner_root}",
        label=context.label,
    ))


def _resolved_program(
    *, program_raw: str, program_source: str, label: str, path: Path
) -> tuple[Path | None, RunnerLaunchAgentError | None]:
    """The plist's executable as a canonical path, or why it has none.

    launchd does not resolve executable identity against WorkingDirectory:
    Program must be absolute, while a relative ProgramArguments.0 is looked up
    using launchd's executable-search semantics. Canonicalizing either relative
    value against this verifier's CWD could therefore prove one runner while
    launchd executes another binary.

    A NUL is the other way this value stops naming anything -- and here it
    cannot be skipped past the way an unrecognised argument is, because this
    value IS the identity the verdict is about. Ownership is UNKNOWN, the
    fail-closed answer, reported through this module's contract rather than as
    a traceback and exit 1 that the calling shell reads as a failed inspection
    (hstack#1542).
    """
    if not Path(program_raw).is_absolute():
        return None, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} has relative "
            f"{program_source}={program_raw!r}; executable identity must be "
            "absolute and cannot be inferred from WorkingDirectory"
        )
    try:
        return _seam()._canonical(program_raw), None
    except ValueError as exc:
        return None, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} has "
            f"{program_source}={program_raw!r}, which cannot be canonicalised "
            f"({exc}); ownership is UNKNOWN"
        )


def _unstable_note(
    unstable: str, declaration: _SkipDeclaration | None, skip_list: _SkipList
) -> str:
    """Why an unstable observation refuses, and that a declaration was withheld.

    The refusal is right either way -- nothing may speak for a process that
    cannot be proven to be the job's. But an operator who wrote a skip-list line and
    sees the plist refused anyway needs to be told the line was found and
    deliberately not applied, otherwise the only reading left is that the
    declaration was ignored by accident (hstack#1542).
    """

    if declaration is None:
        return unstable
    return (
        f"{unstable}; operator skip list {skip_list.source} line {declaration.line} declares "
        "this plist, and the declaration is WITHHELD rather than applied, because nothing may "
        "speak for a process the probes could not prove is the one the job runs"
    )


def _classify_by_observation(
    label: str,
    path: Path,
    canonical_runner_root: Path,
    skip_list: _SkipList,
) -> tuple[RunnerLaunchAgentError | None, str]:
    """Observe first, then let a declaration speak only for what was not observed.

    An operator declaration is an observation-failure fallback, never an
    override, and it is matched to a candidate by PLIST PATH, never by Label
    (hstack#1542). The cases are resolved in this order:

    1. the launchd/kernel checks always run, whatever the skip list says;
    2. a positive observation that the job reaches the runner root wins, and
       CONTRADICTS a declaration if there is one -- refused (exit 5), because
       neither a live observation nor a standing operator statement may be
       discarded silently;
    3. an observation whose job identity (launchd pid + start time) did not
       hold across the probes is UNDETERMINED and nothing speaks for it,
       declaration included -- a churning CHILD set is not this case
       (hstack#1752);
    4. otherwise nothing was established, which is what a declaration may speak
       for -- if launchd bound this plist to a loaded job. If it did not, the
       declaration is WITHHELD and the candidate stays UNDETERMINED.

    A declared path whose plist no longer carries the declared label is handled
    at the single exit of ``_service_identity``, which covers every route rather
    than this one.

    The contradiction is RETURNED, never raised: an exception thrown from here
    would be a verdict that left the module without passing that exit.
    """

    observation = _seam()._observe(label, path, canonical_runner_root)
    declaration = _seam()._declaration_for(path, skip_list)
    if observation.inside_root:
        if declaration is not None:
            return _seam()._declaration_contradicted(
                label, path, skip_list, declaration.line, observation.inside_root
            ), ""
        return None, observation.inside_root
    if observation.unstable:
        return None, _unstable_note(observation.unstable, declaration, skip_list)
    if declaration is None:
        return None, observation.inconclusive
    if not observation.bound:
        return None, _seam()._declaration_withheld(declaration, skip_list, observation.inconclusive)
    return _seam()._declared_skip(label, path, skip_list, declaration.line, observation.inconclusive), ""


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_bound_root_verdict', '_classify_by_observation', '_foreign_root_verdict', '_names_runner_service',
    '_owned_verdict', '_plist_label', '_plist_program', '_resolved_program', '_skippable_or', '_unstable_note',
)
