"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import os
import plistlib
import re
import stat
import subprocess
import tempfile
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # names this part gets at runtime by injection or through _seam()
    from runner_launchagent_part02 import _SkipList
    from runner_launchagent_part05 import _IdentityContext, _IdentityVerdict

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _decide_identity(
    data: dict[str, object], path: Path, runner_root: Path, skip_list: _SkipList
) -> _IdentityVerdict:
    """Every identity outcome as a value. This function never raises a verdict."""

    labelled = _seam()._plist_label(data, path)
    # An absent Label is proven inert whatever the plist mentions (hstack#1536),
    # so that stronger verdict is kept ahead of the scope rule.
    if isinstance(labelled.error, _seam().RunnerLaunchAgentInertError):
        return labelled
    out_of_scope = _seam()._out_of_scope_error(data, path, runner_root)
    if out_of_scope is not None:
        return _seam()._IdentityVerdict(labelled.label, out_of_scope)
    if labelled.error is not None:
        return labelled
    program_source, program_raw, error = _seam()._plist_program(data, path, labelled.label)
    if error is not None:
        return _seam()._IdentityVerdict(labelled.label, error)
    program, program_error = _seam()._resolved_program(
        program_raw=program_raw,
        program_source=program_source,
        label=labelled.label,
        path=path,
    )
    if program is None:
        return _seam()._IdentityVerdict(labelled.label, program_error)
    context = _identity_context(
        data, label=labelled.label, path=path, runner_root=runner_root, program=(program_source, program),
        skip_list=skip_list,
    )
    return _working_directory_verdict(context, data)


def _identity_context(
    data: dict[str, object],
    *,
    label: str,
    path: Path,
    runner_root: Path,
    program: tuple[str, Path],
    skip_list: _SkipList,
) -> _IdentityContext:
    """Bundle a resolved program with the runner root it is judged against."""

    program_source, resolved = program
    canonical_runner_root = _seam()._canonical(runner_root)
    expected_program = _seam()._canonical(canonical_runner_root / "runsvc.sh")
    return _seam()._IdentityContext(
        label=label,
        path=path,
        canonical_runner_root=canonical_runner_root,
        program=resolved,
        program_source=program_source,
        expected_program=expected_program,
        names_expected_program=_seam()._names_runner_service(data, resolved, expected_program),
        skip_list=skip_list,
    )


def _working_directory_verdict(
    context: _IdentityContext, data: dict[str, object]
) -> _IdentityVerdict:
    """The verdict from WorkingDirectory, which is what binds a plist to a root."""

    configured_root = data.get("WorkingDirectory")
    if not isinstance(configured_root, str):
        # ProgramArguments.0 alone cannot prove a service foreign: a wrapper at
        # any path can exec this runner's runsvc.sh by absolute path.
        unbound = (
            f"LaunchAgent {context.label} at {context.path} has no string "
            f"WorkingDirectory; {context.program_source}={context.program} cannot prove "
            f"foreign ownership because it may wrap runner service "
            f"{context.expected_program}"
        )
        if context.names_expected_program:
            # The declaration fallback is NOT reached when the invocation NAMES
            # this runner's own service. That is a positive identity match, and a
            # declaration may only speak where observation could not decide --
            # here it could. Consulting the skip list turned a real owner into
            # the skippable rc=3 on nothing but an operator statement, so the
            # ownership scan walked past the very service it was looking for
            # and `svc.sh install` added a duplicate. The verdict stays the
            # ambiguous rc=2 it already was without a declaration; what changes
            # is that a declaration can no longer overturn it (hstack#1542).
            return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(unbound))
        return _seam()._IdentityVerdict(context.label, _seam()._skippable_or(context, unbound))
    if not configured_root or not Path(configured_root).is_absolute():
        return _seam()._IdentityVerdict(context.label, _seam().RunnerLaunchAgentError(
            f"LaunchAgent {context.label} at {context.path} has non-absolute "
            f"WorkingDirectory={configured_root!r}; runner ownership cannot "
            "depend on verifier CWD"
        ))
    return _seam()._bound_root_verdict(context, data, configured_root)


def _service_identity(
    data: dict[str, object],
    path: Path,
    runner_root: Path,
    skip_list: _SkipList | None = None,
) -> str:
    """Verify what this plist is, through exactly ONE exit.

    Every verdict -- owned, inert, statically-proven foreign, ambiguous,
    observed, or a contradicted declaration -- arrives here as a value from
    ``_decide_identity`` and leaves through the single raise/return below.
    Nothing beneath this function raises a verdict of its own.

    That is what makes the declaration guard unskippable rather than merely
    early. Successive review rounds each found another route that produced an
    answer without reaching a check -- the static proof, then the inert plist --
    and each was fixed by moving the check earlier, which the next route then
    bypassed anyway. A guard placed on the one path every verdict must travel
    cannot be bypassed by a route that did not exist when it was written
    (hstack#1542).
    """

    # Only the ownership SCAN (``verify-identity``) walks third-party plists, so
    # only it supplies a skip list. ``apply``/``verify``/``health`` inspect a
    # plist this runner already owns and default to declaring nothing, which
    # keeps an operator declaration from ever sparing a plist about to be
    # mutated.
    declared_skips = skip_list if skip_list is not None else _seam()._SkipList(Path(_seam()._DEFAULT_SKIP_LIST), {})
    verdict = _decide_identity(data, path, runner_root, declared_skips)

    # ---- THE single exit ------------------------------------------------
    # A stale declaration outranks the verdict it would otherwise ride out on,
    # including the inert rc=4 and the static-proof rc=3, because both of those
    # SKIP the plist and a declaration that no longer describes its file must
    # not be what lets them.
    # Both are INDEPENDENTLY detected failures, so the stale declaration
    # OUTRANKS the verdict without REPLACING it: ``or`` discarded a fully built
    # inside-root observation and its evidence whenever a declared plist had
    # also changed label, leaving the operator the one message that says
    # nothing about what the kernel saw (review round 2 of hstack#1542). The
    # combined error keeps the stale error's TYPE, which is what selects exit 5.
    error = _seam()._both_reasons(
        _seam()._stale_declaration_error(verdict.label, path, declared_skips), verdict.error
    )
    if error is not None:
        raise error
    return verdict.label


def _keepalive_is_true(data: dict[str, object], path: Path, label: str) -> bool:
    if "KeepAlive" not in data:
        return False
    keepalive = data["KeepAlive"]
    if type(keepalive) is bool:  # ``1`` must not silently count as plist boolean true.
        return keepalive
    raise _seam().RunnerLaunchAgentError(
        f"LaunchAgent {label} at {path} has KeepAlive={keepalive!r} "
        f"({type(keepalive).__name__}); refusing to replace conditional or malformed semantics"
    )


def _semantic_bytes_without_keepalive(data: dict[str, object]) -> bytes:
    comparable = dict(data)
    comparable.pop("KeepAlive", None)
    return plistlib.dumps(comparable, fmt=plistlib.FMT_BINARY, sort_keys=True)


def verify_keepalive(path: Path, runner_root: Path) -> str:
    """Verify GitHub service identity plus the required persistence policy."""

    data = _seam()._load_plist(path)
    label = _service_identity(data, path, runner_root)
    if not _keepalive_is_true(data, path, label):
        observed = data.get("KeepAlive", "<missing>")
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} is not persistent: "
            f"KeepAlive={observed!r}, expected true"
        )
    return label


def apply_keepalive(path: Path, runner_root: Path) -> tuple[str, bool]:
    """Atomically set ``KeepAlive=true`` while preserving every other field."""

    data = _seam()._load_plist(path)
    label = _service_identity(data, path, runner_root)
    if _keepalive_is_true(data, path, label):
        return label, False

    before = _semantic_bytes_without_keepalive(data)
    data["KeepAlive"] = True
    _write_plist_atomically(path, data, label)
    _assert_keepalive_applied(path, runner_root, label, before)
    return label, True


def _write_plist_atomically(path: Path, data: dict[str, object], label: str) -> None:
    """Replace ``path`` with ``data`` via a same-directory temp file, keeping its mode."""

    original_stat = path.stat()
    temp_path: Path | None = None
    try:
        descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        temp_path = Path(temp_name)
        with os.fdopen(descriptor, "wb") as handle:
            plistlib.dump(data, handle, fmt=plistlib.FMT_XML, sort_keys=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, stat.S_IMODE(original_stat.st_mode))
        os.replace(temp_path, path)
        temp_path = None
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"failed to atomically set KeepAlive=true for LaunchAgent {label} at {path}: {exc}"
        ) from exc
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass


def _assert_keepalive_applied(path: Path, runner_root: Path, label: str, before: bytes) -> None:
    """Re-read the written plist: same service, same other fields, KeepAlive now true."""

    after_data = _seam()._load_plist(path)
    after_label = _service_identity(after_data, path, runner_root)
    if after_label != label or _semantic_bytes_without_keepalive(after_data) != before:
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} changed service fields while applying KeepAlive; "
            "refusing to treat the plist as configured"
        )
    if not _keepalive_is_true(after_data, path, label):
        raise _seam().RunnerLaunchAgentError(
            f"LaunchAgent {label} at {path} still lacks KeepAlive=true after atomic update"
        )


def _runner_process_root_spellings(runner_root: Path) -> tuple[Path, ...]:
    """Return the canonical root plus direct-child aliases in its pool."""

    canonical_runner_root = _seam()._canonical(runner_root)
    pool = canonical_runner_root.parent
    spellings = {canonical_runner_root}
    try:
        candidates = tuple(pool.iterdir())
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"cannot enumerate runner aliases in pool {pool}: {exc}"
        ) from exc
    for candidate in candidates:
        try:
            resolved = candidate.resolve(strict=True)
        except FileNotFoundError:
            continue
        except (OSError, RuntimeError) as exc:
            raise _seam().RunnerLaunchAgentError(
                f"cannot resolve runner alias candidate {candidate}: {exc}"
            ) from exc
        if resolved == canonical_runner_root:
            spellings.add(_seam()._absolute(candidate))
    return tuple(sorted(spellings, key=str))


def _exact_root_argv_pattern(runner_root: Path, process_name: str) -> str:
    """``pgrep -f`` pattern for ``process_name`` under any spelling of this root."""

    escaped_roots = [
        re.escape(str(root)) for root in _seam()._runner_process_root_spellings(runner_root)
    ]
    root_pattern = (
        escaped_roots[0]
        if len(escaped_roots) == 1
        else "(" + "|".join(escaped_roots) + ")"
    )
    return (
        "^"
        + root_pattern
        + rf"/bin[^/]*/{re.escape(process_name)}([[:space:]]|$)"
    )


def _pgrep_pids(
    candidate_pattern: str, *, scope: str, process_name: str, canonical_runner_root: Path
) -> list[str]:
    """Run ``pgrep -f`` and return its validated pids; rc=1 means none."""

    try:
        result = subprocess.run(
            [_seam()._PGREP_BIN, "-f", candidate_pattern], check=False, capture_output=True, text=True)
    except OSError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"cannot inspect {scope} {process_name} for runner "
            f"{canonical_runner_root}: {exc}"
        ) from exc
    if result.returncode == 1:
        return []
    if result.returncode != 0:
        detail = " ".join(result.stderr.split()) or "no stderr"
        raise _seam().RunnerLaunchAgentError(
            f"pgrep failed inspecting {scope} {process_name} for runner "
            f"{canonical_runner_root} (rc={result.returncode}): {detail}"
        )
    pids = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if any(not pid.isdigit() or int(pid) <= 0 for pid in pids):
        raise _seam().RunnerLaunchAgentError(
            f"pgrep returned malformed {scope} {process_name} pid(s) "
            f"for runner {canonical_runner_root}: {pids!r}"
        )
    return pids


def _pid_exited(pid_text: str, process_name: str) -> bool:
    """After lsof rc=1: True when the pid is gone, False when it still exists."""

    try:
        os.kill(int(pid_text), 0)
    except ProcessLookupError:
        return True
    except PermissionError as exc:
        raise _seam().RunnerLaunchAgentError(
            f"cannot prove whether {process_name} pid {pid_text} still "
            f"exists after lsof rc=1: {exc}"
        ) from exc
    return False


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_assert_keepalive_applied', '_decide_identity', '_exact_root_argv_pattern', '_identity_context',
    '_keepalive_is_true', '_pgrep_pids', '_pid_exited', '_runner_process_root_spellings',
    '_semantic_bytes_without_keepalive', '_service_identity', '_working_directory_verdict',
    '_write_plist_atomically', 'apply_keepalive', 'verify_keepalive',
)
