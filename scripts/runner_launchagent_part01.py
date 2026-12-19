"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
from pathlib import Path
from types import ModuleType
from typing import cast
from xml.parsers.expat import ExpatError

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


MAINTENANCE_AUTH_ENV = "HSTACK_RUNNER_MAINTAIN_DRAINED"


# Safety-critical identity tools are pinned to absolute system paths so a
# caller-controlled PATH or environment cannot substitute a stub that hides a
# live Worker (pgrep) or forges kernel-loaded executable authentication (lsof).
# This is the same hardening the ``runner-maintain.sh`` KILL_BIN/PGREP_BIN/
# LSOF_BIN bindings apply; the shipped module carries NO override. The unit-test
# harness swaps these literal seams in a generated private copy
# (see test_runner_maintain.py / test_runner_launchagent.py).
_PGREP_BIN = "/usr/bin/pgrep"


_LSOF_BIN = "/usr/sbin/lsof"


# Read-only: pairs a pid with its start time so a recycled pid is never taken
# for the process launchd reported (hstack#1752).
_PS_BIN = "/bin/ps"


# launchctl is deliberately NOT pinned the same way, and this is the one place
# the difference is worth stating: ``runner-maintain.sh`` -- the only caller of
# the mutating paths -- pins PATH to the trusted system directories before it
# invokes this helper, so a by-name launchctl cannot resolve through a
# caller-controlled directory. The pinned pgrep/lsof paths above predate that
# pin and are kept as belt-and-braces on the two probes that decide whether a
# live Worker exists. Named as a constant so both call sites, and the test
# harness, refer to one spelling.
_LAUNCHCTL_BIN = "launchctl"


# Read-only: re-parses a plist ``plistlib`` rejects, through the CoreFoundation
# parser launchd itself uses (hstack#1537). Pinned for the same reason as lsof.
_PLUTIL_BIN = "/usr/bin/plutil"


class RunnerLaunchAgentError(RuntimeError):
    """Raised when a runner plist cannot be trusted or inspected."""


class RunnerLaunchAgentInertError(RunnerLaunchAgentError):
    """The plist PARSES cleanly but launchd can never load it, so it owns nothing.

    ``Label`` is what launchd addresses a job by; a plist without the key at all
    is rejected at load time and can therefore never be the service managing any
    runner. That is a PROVEN non-owner, not an unknown, so ``verify-identity``
    maps it to exit code 4 rather than to the fail-closed exit code 2 reserved
    for plists whose ownership could not be determined.

    Why the distinction is load-bearing (hstack#1536): an ownership scan walks
    EVERY plist in ``~/Library/LaunchAgents``, including third-party ones. A
    stale Dropbox updater plist whose whole content was an empty dict made every
    runner-maintain operation on this host refuse — so a runner that had dropped
    its Actions broker connection and entered a 13,468-second backoff could not
    be restarted, while GitHub kept routing jobs to it and each one hung until
    its timeout cancelled the run. One inert third-party file must not disable
    runner maintenance for the whole pool.

    The narrowness matters as much as the fix, in two directions. A plist that
    cannot be parsed at all still raises the base error and still fails closed,
    because its contents — and therefore its ownership — remain unknown. And a
    plist whose ``Label`` is merely UNUSABLE-looking is not inert either:
    launchd's own validator accepts any non-empty string without control
    characters, so ``Label=" "`` loads as a real job that could own this runner
    while vanishing from the whitespace-delimited ``launchctl list`` scan. Only
    an ABSENT key is proven inert.
    """


class RunnerIdentityMismatchError(RunnerLaunchAgentError):
    """The plist is READABLE and may be skipped by an ownership scan.

    Exactly two routes reach this verdict, and neither rests on a sampled
    observation of running processes (hstack#1542).

    The first is a POSITIVE static proof: a different canonical
    WorkingDirectory combined with a direct invocation of that directory's
    canonical ``runsvc.sh``. The launchd ``Program`` key is authoritative when
    present; otherwise ``ProgramArguments.0`` supplies the executable. An
    absent WorkingDirectory or a custom executable never proves foreign
    ownership because an arbitrary wrapper may launch this runner by absolute
    path. This is a property of how the job is REGISTERED, so it does not
    expire between one instant and the next.

    The second is an explicit operator DECLARATION naming this plist's path,
    which applies ONLY where observation came back inconclusive and which says
    so in its message. It cannot outrank an observation -- a declaration the
    kernel contradicts, or one whose recorded label no longer matches the file,
    raises ``RunnerSkipDeclarationConflictError`` (exit 5) instead.

    Observation itself never reaches this verdict. It can refuse (a path inside
    the runner root is a positive fact) and it can fail to decide, but "I
    looked and saw nothing inside" is an absence over a sampled window: any
    process may chdir or exec into the root after its own probe, and a process
    forked after the list was taken is never probed. Nothing is ever concluded
    from the ABSENCE of a runner-root spelling in a plist or in an executable's
    bytes either; a program can assemble that path while it runs.

    A plist that is READABLE but launchd can never load raises
    ``RunnerLaunchAgentInertError`` and maps to exit code 4 instead — it is also
    a proven non-owner, but it has no label for callers to compare.

    Both routes apply only to IN-SCOPE plists. An ordinary third-party agent
    that never mentions a runner is never asked for this proof: it raises
    ``RunnerLaunchAgentOutOfScopeError`` (exit 6) before any of it runs, so the
    skip list is no longer how such an agent gets past a scan (hstack#1537).

    ``verify-identity`` maps this to exit code 3 so shell callers can
    distinguish "proven foreign — safe to skip in an ownership scan" from
    exit code 2, which covers unreadable/malformed plists whose ownership is
    UNKNOWN and must therefore be treated as a fatal inspection failure by
    any caller about to signal a process."""

    def __init__(self, message: str, *, label: str) -> None:
        super().__init__(message)
        self.label = label


class RunnerSkipDeclarationConflictError(RunnerLaunchAgentError):
    """A live observation CONTRADICTS the operator's standing skip declaration.

    An operator declaration says "this agent may be skipped"; it is an
    OBSERVATION-FAILURE FALLBACK whose only job is to convert "I could not tell"
    into "the operator has told me". It is not an override, so it never
    short-circuits the launchd/kernel checks (hstack#1542).

    When those checks DO decide, and what they observed is that the job reaches
    this runner root, the declaration and the evidence disagree. Neither may
    silently win. Letting the observation win discards an operator statement
    that may encode something this verifier genuinely cannot see; letting the
    declaration win is the exact bug this class exists to stop -- a stale
    declaration, or a Label adopted by a second plist, would report an agent
    that owns this runner as proven-foreign, the ownership scan would skip the
    real owner, and ``svc.sh install`` would add a duplicate service on a shared
    host.

    So the verifier refuses and names both sides. This is its own exit code (5),
    distinct from the fail-closed exit code 2, because the resolution is
    different in kind: exit 2 says nothing could be observed, while exit 5 says
    something WAS observed and it disagrees with a file the operator wrote. The
    operator fixes it by removing the now-wrong line from the skip list, not by
    re-running the scan.
    """

    def __init__(self, message: str, *, label: str) -> None:
        super().__init__(message)
        self.label = label


class RunnerLaunchAgentOutOfScopeError(RunnerLaunchAgentError):
    """The plist is not a plausible runner service, so the ownership scan ignores it.

    This is NOT a proof of foreignness, and it is reported under its own exit
    code (6) so nobody reads it as one. It is a SCOPE decision (hstack#1537,
    option 3, decided by the operator 2026-09-26): an ownership scan considers
    only plists whose Label is ``actions.runner.*`` or which mention a runner
    root or ``runsvc.sh`` anywhere in their parsed content. Everything else --
    Homebrew services, sync clients, editors -- is out of scope by
    construction; see "Which plists an ownership scan considers" below for the
    rule and its one residual blind spot.
    """

    def __init__(self, message: str, *, label: str) -> None:
        super().__init__(message)
        self.label = label


def _absolute(path: str | Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(str(path))))


def _canonical(path: str | Path) -> Path:
    """Resolve symlinks for runner-ownership comparisons."""

    return Path(os.path.realpath(os.path.expanduser(str(path))))


# What ``plistlib`` raises on bytes it cannot parse. ``ExpatError`` is not a
# ``ValueError``: an XML plist with ``--`` inside a comment escaped as a
# traceback and exit 1 instead of the fail-closed exit 2 (hstack#1537).
_PLIST_PARSE_ERRORS = (plistlib.InvalidFileException, ExpatError, TypeError, ValueError)


def _reparsed_by_plutil(path: Path, first: Exception) -> object:
    """Re-read a plist ``plistlib`` rejected through CoreFoundation, launchd's parser family.

    ``plistlib`` rejects plists launchd loads: the OpenStep text format, and XML
    that CoreFoundation's parser tolerates (a ``--`` inside a comment -- measured
    2026-09-26 on a LOADED agent in ``~/Library/LaunchAgents``). Failing closed
    on those would keep the ownership scan refusing on a plist that merely
    confused this reader. ``plutil`` converts to canonical XML on stdout and
    never writes the file. If it cannot run or also rejects the bytes, the
    plist fails closed as before, with both parsers' reasons.
    """

    unreadable = f"cannot read LaunchAgent plist {path}: {first}"
    try:
        result = subprocess.run(
            [_PLUTIL_BIN, "-convert", "xml1", "-o", "-", "--", str(path)],
            capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RunnerLaunchAgentError(
            f"{unreadable}; the CoreFoundation re-parse via {_PLUTIL_BIN} could not run ({exc})"
        ) from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip() or "no diagnostic"
        raise RunnerLaunchAgentError(
            f"{unreadable}; {_PLUTIL_BIN} rejects it too (rc={result.returncode}: {detail})"
        )
    try:
        return plistlib.loads(result.stdout)
    except _PLIST_PARSE_ERRORS as exc:
        raise RunnerLaunchAgentError(
            f"{unreadable}; {_PLUTIL_BIN} converted it but the result is unreadable too: {exc}"
        ) from exc


def _load_plist(path: Path, *, reparse_with_plutil: bool = False) -> dict[str, object]:
    try:
        with path.open("rb") as handle:
            loaded = plistlib.load(handle)
    except OSError as exc:
        raise RunnerLaunchAgentError(f"cannot read LaunchAgent plist {path}: {exc}") from exc
    except _PLIST_PARSE_ERRORS as exc:
        # Only the read-only ownership scan re-parses; ``apply`` rewrites the
        # file it loads and must never round-trip bytes plistlib cannot read.
        if not reparse_with_plutil:
            raise RunnerLaunchAgentError(f"cannot read LaunchAgent plist {path}: {exc}") from exc
        loaded = _reparsed_by_plutil(path, exc)
    if not isinstance(loaded, dict):
        raise RunnerLaunchAgentError(
            f"LaunchAgent plist {path} has root type {type(loaded).__name__}, expected dict"
        )
    return cast(dict[str, object], loaded)


_RUNNER_LABEL_PREFIX = "actions.runner."


_RUNNER_SERVICE_NAME = "runsvc.sh"


# Any one of these makes a sibling directory a runner root: ``.runner`` is
# written by ``config.sh``, ``runsvc.sh`` by ``svc.sh install``, and the
# Listener binary ships in every runner tarball.
_RUNNER_ROOT_MARKERS = (".runner", _RUNNER_SERVICE_NAME, "bin/Runner.Listener")


def _root_name(root: Path) -> str:
    # ``/`` has no name; its full spelling is then the needle, which matches
    # every absolute path and so puts everything in scope -- the safe side.
    return root.name or str(root)


def _sibling_runner_roots(runner_root: Path) -> tuple[list[Path], str]:
    """Directories next to ``runner_root`` that carry a runner marker, or why unknown."""

    parent = _absolute(runner_root).parent
    try:
        entries = sorted(parent.iterdir())
    except OSError as exc:
        return [], (
            f"cannot list {parent} to find the runner roots beside {runner_root} ({exc}); "
            "the set of runner roots a plist could mention is unknown, so its scope is too"
        )
    # ``os.path.lexists`` never raises: a marker it cannot stat reads as absent.
    return [
        entry for entry in entries
        if any(os.path.lexists(entry / marker) for marker in _RUNNER_ROOT_MARKERS)
    ], ""


def _scope_needles(runner_root: Path) -> tuple[tuple[str, ...], str]:
    """Every casefolded text whose presence puts a plist in scope, and why incomplete.

    The needles for THIS root and ``runsvc.sh`` are returned even when the
    siblings could not be listed: a mention of either still decides "in scope",
    and only an out-of-scope conclusion needs the complete set.
    """

    siblings, incomplete = _sibling_runner_roots(runner_root)
    needles = {_RUNNER_SERVICE_NAME}
    for root in (runner_root, *siblings):
        needles.add(_root_name(_absolute(root)))
        needles.add(_root_name(_canonical(root)))
    return tuple(sorted(needle.casefold() for needle in needles)), incomplete


def _plist_strings(data: object) -> list[str]:
    """Every string in a parsed plist, keys included, at any nesting depth.

    Iterative rather than recursive so a deeply nested plist cannot end the
    scan in a ``RecursionError`` traceback instead of a verdict.
    """

    found: list[str] = []
    pending: list[object] = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, bytes):
            found.append(value.decode("utf-8", "replace"))
        elif isinstance(value, dict):
            for key, item in value.items():
                pending.extend((key, item))
        elif isinstance(value, list):
            pending.extend(value)
    return found


def _mentions_a_runner(data: dict[str, object], needles: tuple[str, ...]) -> bool:
    """True when the Label is ``actions.runner.*`` or any string holds a needle."""

    label = data.get("Label")
    if isinstance(label, str) and label.casefold().startswith(_RUNNER_LABEL_PREFIX):
        return True
    return any(
        needle in text.casefold() for text in _plist_strings(data) for needle in needles
    )


# The names the loading script binds back onto itself.
__all_moved__ = (
    'MAINTENANCE_AUTH_ENV', 'RunnerIdentityMismatchError', 'RunnerLaunchAgentError', 'RunnerLaunchAgentInertError',
    'RunnerLaunchAgentOutOfScopeError', 'RunnerSkipDeclarationConflictError', '_LAUNCHCTL_BIN', '_LSOF_BIN',
    '_PGREP_BIN', '_PLIST_PARSE_ERRORS', '_PLUTIL_BIN', '_PS_BIN', '_RUNNER_LABEL_PREFIX', '_RUNNER_ROOT_MARKERS',
    '_RUNNER_SERVICE_NAME', '_absolute', '_canonical', '_load_plist', '_mentions_a_runner', '_plist_strings',
    '_reparsed_by_plutil', '_root_name', '_scope_needles', '_sibling_runner_roots',
)
