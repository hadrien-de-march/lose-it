"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import errno
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import NoReturn

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _failure_exit_code(exc: BaseException) -> int:
    """Which status a yield/resume failure reports.

    A host-identity failure keeps its own code everywhere it can surface — claim,
    dry run, release, resume and reconcile alike. Mapping it to
    EXIT_COMMAND_FAILED on some paths and EXIT_POOL_PREFIX_UNRESOLVED on others
    breaks the distinct-status contract for exactly the callers that branch on it
    (hstack#1508 review MEDIUM).
    """
    if isinstance(exc, _seam().PoolPrefixUnresolvedError):
        return _seam().EXIT_POOL_PREFIX_UNRESOLVED
    return _seam().EXIT_COMMAND_FAILED


def _runner_pool_env_prefix(base_env: dict[str, str], maintain_bin: Path) -> str:
    """The runner-pool namespace, from the ONE shared resolver.

    Resolved from the resolver beside the MAINTAINER that will actually be run, not
    beside this script. ``--runner-maintain-bin`` (and the maintainer path persisted
    into the lease) can name a canonical maintainer in a DIFFERENTLY-prefixed
    checkout, and it is the child that reads the namespace — so resolving here left
    an ambient child-prefixed root untouched while the legacy name was set to the
    lease's root, which is the split-brain the child then refuses, leaving the
    recorded runner stopped (hstack#1508 review HIGH). The maintainer's own sibling
    resolver is the one whose answer the child will agree with.

    Shells out to ``host_ci_config.sh`` rather than re-reading ``.hstack.yaml`` here:
    a second YAML read is a second thing to drift, and the resolver already owns the
    precedence (environment override, then config, then HSTACK).

    A resolver failure ABORTS. An earlier revision printed the cause and continued
    with a guessed prefix, which is worse than it looks: the guess decides which
    ``<PREFIX>_RUNNERS_ROOT`` the ``runner-maintain`` child is handed, so guessing
    wrong hands it conflicting namespace values — and a yield-host dry run would
    exit 0 after that integrity failure, reporting success for a pool it never
    identified (hstack#1508 review MEDIUM). There is no answer here that is safe to
    invent, so the failure propagates as a nonzero CLI result naming the captured
    cause.
    """
    resolver = maintain_bin.resolve().parent / "host_ci_config.sh"
    if not resolver.is_file():
        return _declared_prefix_without_resolver(base_env, resolver)
    return _prefix_from_resolver(resolver, base_env)


def _abort_unresolved_pool_prefix(resolver: Path, cause: str) -> NoReturn:
    print(
        f"gpu-training-lease: could not resolve the runner-pool env prefix from "
        f"{resolver} ({cause}). The prefix decides which <PREFIX>_RUNNERS_ROOT the "
        f"runner-maintain child is given, so continuing would hand it a GUESSED "
        f"namespace and either operate on the wrong pool or be refused as a "
        f"conflicting root. Fix the resolver error above, place a "
        f"host_ci_config.sh beside the maintainer, or set one of "
        f"{', '.join(_seam().POOL_PREFIX_ENV_NAMES)} to name this host's pool "
        f"explicitly.",
        file=sys.stderr,
    )
    raise _seam().PoolPrefixUnresolvedError(cause)


def _declared_prefix_without_resolver(base_env: dict[str, str], resolver: Path) -> str:
    """An operator-declared prefix when no resolver sits beside the maintainer; otherwise abort."""
    # The recovery the message above advertises has to be REACHABLE from here:
    # a custom --runner-maintain-bin with no sibling resolver used to exit 7
    # whatever the operator set, because the abort fired before anything
    # consulted the variable it named (hstack#1546). An explicitly-set prefix
    # is not the guess this function refuses to make -- it is the operator
    # stating the answer -- and it is what the resolver itself would have
    # returned, since these are its own first two resolution steps.
    declaration = _seam()._declared_pool_env_prefix(base_env)
    if declaration is not None:
        declared, source = declaration
        # ASCII-uppercase-only, like ``_host_ci_normalize_pool_prefix``: it
        # does not trim either, so a blank declaration is rejected here
        # exactly as the resolver rejects it rather than being read as
        # "unset".
        normalized = declared.translate(_seam()._ASCII_UPPERCASE)
        if _seam()._POOL_PREFIX_RE.fullmatch(normalized):
            return normalized
        _abort_unresolved_pool_prefix(
            resolver,
            f"{source}={declared!r} does not match the "
            f"{_seam()._POOL_PREFIX_RE.pattern} shape host_ci_config.sh requires of a pool "
            f"prefix, and there is no helper at {resolver} to resolve one instead",
        )
    _abort_unresolved_pool_prefix(resolver, f"helper not found at {resolver}")


def _prefix_from_resolver(resolver: Path, base_env: dict[str, str]) -> str:
    try:
        probe = _seam()._probe_pool_prefix(resolver, base_env)
    except OSError as exc:
        _abort_unresolved_pool_prefix(resolver, f"could not spawn the resolver: {exc}")
    stderr = " ".join(probe.stderr.split()) or "no stderr"
    resolved = probe.stdout.strip().upper()
    if probe.returncode != 0:
        _abort_unresolved_pool_prefix(resolver, f"resolver exited {probe.returncode}: {stderr}")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", resolved):
        _abort_unresolved_pool_prefix(resolver, f"resolver printed an unusable prefix {resolved!r}: {stderr}")
    return resolved


def _runner_pool_env_for_prefix(
    base_env: dict[str, str], runners_root: str, prefix: str
) -> dict[str, str]:
    """Point a runner-maintain child at ``runners_root``, given a RESOLVED prefix.

    The pool root is resolved family-wide by ``host_ci_config.sh``
    (``resolve_runner_pool_root``): ``<PREFIX>_RUNNERS_ROOT`` wins over the
    legacy ``HSTACK_RUNNERS_ROOT``, and the two set to DIFFERENT values is a
    split-brain that fails loud. Setting only the legacy name would therefore be
    either overridden or rejected whenever the ambient environment already
    carries a prefixed root, so BOTH names are set to the SAME value: the child
    resolves this root under either precedence, and the equality check passes.

    The prefix is obtained from the resolver itself, not from the environment. The
    config-derived path is the NORMAL one on a consumer host — the prefix lives in
    ``.hstack.yaml``, and nothing puts it in this process's environment — so reading
    only ``HSTACK_HOST_CI_ENV_PREFIX`` left an ambient ``<PREFIX>_RUNNERS_ROOT``
    untouched while this set the legacy name to the lease's root. The child then saw
    two DIFFERENT roots, refused as a split-brain, and left the runner stopped
    (hstack#1508 review HIGH). Asking the shared resolver keeps ONE definition of the
    prefix rather than a second, drifting copy of the YAML read.

    It takes the prefix rather than resolving it because resolving RUNS the
    maintainer's resolver, and that can fail. A caller that has already stopped a
    runner must be able to build the next environment — and the rollback
    environment — from a value resolved BEFORE the first mutation, never by
    re-running a call that can fail exactly as the forward path just did
    (hstack#1523).
    """
    env = dict(base_env)
    env["HSTACK_RUNNERS_ROOT"] = runners_root
    if prefix != "HSTACK":
        env[f"{prefix}_RUNNERS_ROOT"] = runners_root
    # The prefix travels WITH the roots, as the documented bootstrap override.
    # Pinning only the roots left the CHILD to resolve the namespace itself, and
    # its resolver reads `.hstack.yaml` — so a config that became unreadable
    # after the first stop failed the second stop AND the rollback start, which
    # is the hstack#1523 wedge one level down the call chain (hstack#1508 review
    # round 14 HIGH). With this set, `resolve_runner_pool_env_prefix` in the
    # child returns before it reads any file, so recovery depends on nothing the
    # forward path has not already resolved.
    #
    # EVERY name in that resolver's precedence chain is overwritten, not just the
    # bootstrap override. `HOST_CI_ENV_PREFIX` OUTRANKS
    # `HSTACK_HOST_CI_ENV_PREFIX` there, so setting only the latter left an
    # operator shell that exports the former free to outrank the prefix
    # journalled with the claim: a release from such a shell resolved that OTHER
    # namespace, read its `<OTHER>_RUNNERS_ROOT`, and the child refused the
    # mismatch against the root pinned above — lease retained, runner left
    # stopped (hstack#1508 review round 14b HIGH). Assigning both to the SAME
    # value makes the child agree with the journal under either precedence, which
    # is the same reason both root names are set above.
    for name in _seam().POOL_PREFIX_ENV_NAMES:
        env[name] = prefix
    return env


def _run_command(
    argv: list[str],
    *,
    dry_run: bool,
    env: dict[str, str] | None = None,
) -> None:
    if dry_run:
        print("[dry-run] " + " ".join(argv))
        return
    subprocess.run(argv, check=True, capture_output=True, text=True, env=env)


def _command_failure_summary(exc: BaseException) -> str:
    if not isinstance(exc, subprocess.CalledProcessError):
        return str(exc)
    details = [str(exc)]
    for label, raw in (("stdout", exc.stdout), ("stderr", exc.stderr)):
        if raw is None:
            continue
        if isinstance(raw, bytes):
            text = raw.decode(errors="replace").strip()
        else:
            text = str(raw).strip()
        if text:
            details.append(f"{label}={text!r}")
    return "; ".join(details)


def _resolution_failure_detail(exc: OSError | RuntimeError) -> str:
    """Normalize Path.resolve loop wording while retaining the native cause."""

    if isinstance(exc, RuntimeError) or (
        isinstance(exc, OSError) and exc.errno == errno.ELOOP
    ):
        return f"symlink resolution loop: {exc}"
    return str(exc)


def _validate_colima(path: Path) -> Path:
    try:
        path_stat = path.stat()
    except FileNotFoundError as exc:
        raise _seam().LeaseResumeError(
            "gpu-training-lease: Colima helper is missing or not executable: "
            f"{path}; filesystem inspection failed: {exc}; set --colima-bin "
            "to the absolute executable"
        ) from exc
    except OSError as exc:
        raise _seam().LeaseResumeError(
            f"gpu-training-lease: failed to inspect configured Colima helper {path}: {exc}"
        ) from exc
    if not stat.S_ISREG(path_stat.st_mode) or not os.access(path, os.X_OK):
        raise _seam().LeaseResumeError(
            "gpu-training-lease: Colima helper is missing or not executable: "
            f"{path}; set --colima-bin to the absolute executable"
        )
    return path


def _colima_bin(args: argparse.Namespace) -> Path | None:
    configured = args.colima_bin or os.environ.get("HSTACK_GPU_LEASE_COLIMA_BIN")
    if configured:
        configured_path = Path(str(configured)).expanduser()
        if not configured_path.is_absolute():
            raise _seam().LeaseResumeError(
                "explicit Colima helper must be an absolute path: "
                f"{configured!r}; pass an absolute --colima-bin or "
                "HSTACK_GPU_LEASE_COLIMA_BIN"
            )
        try:
            # A configured recovery executable must exist anyway.  Resolve it
            # strictly so self-referential symlinks fail here on every
            # supported Python version: Python 3.14 may leave a loop
            # unresolved for ``strict=False`` and defer ELOOP until stat(),
            # which made the same fault report through a different branch.
            resolved = configured_path.resolve(strict=True)
        except FileNotFoundError as exc:
            # Preserve the established missing-helper diagnostic for a plain
            # absent path.  A dangling symlink is an identity-resolution
            # failure and must retain its underlying cause instead.
            if not configured_path.is_symlink():
                return _validate_colima(configured_path)
            raise _seam().LeaseResumeError(
                "gpu-training-lease: failed to resolve configured Colima helper "
                f"{configured_path}: {exc}"
            ) from exc
        except (OSError, RuntimeError) as exc:
            raise _seam().LeaseResumeError(
                "gpu-training-lease: failed to resolve configured Colima helper "
                f"{configured_path}: {_resolution_failure_detail(exc)}"
            ) from exc
        return _validate_colima(resolved)
    discovered = shutil.which("colima")
    return _validate_colima(Path(discovered).expanduser().resolve()) if discovered else None


def _actions_runners_base(args: argparse.Namespace) -> tuple[Path, bool]:
    """Return the configured runner base and whether the operator anchored it."""

    cli_value = args.actions_runners_base
    env_value = os.environ.get("HSTACK_ACTIONS_RUNNERS_BASE")
    configured = cli_value or env_value
    explicitly_anchored = bool(configured)
    if not configured:
        configured = str(Path.home() / "VibeCode" / "ActionsRunners")
    return Path(str(configured)).expanduser(), explicitly_anchored


def _runner_stat_or_missing(path: Path, *, context: str) -> os.stat_result | None:
    try:
        return path.stat()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise _seam().LeaseResumeError(
            f"gpu-training-lease: failed to inspect {context} {path}: {exc}"
        ) from exc


def _runner_dir_candidates(base: Path) -> list[Path]:
    """``base`` plus every direct child directory; a dangling child symlink is a refusal, never a skip."""
    try:
        entries = list(base.iterdir())
    except OSError as exc:
        raise _seam().LeaseResumeError(
            f"gpu-training-lease: failed to scan runner base {base}: {exc}"
        ) from exc
    candidates = [base]
    for entry in entries:
        entry_stat = _runner_stat_or_missing(entry, context="runner candidate")
        # A DANGLING direct-child symlink (its target is gone) stats to ENOENT
        # (``_runner_stat_or_missing`` -> None) exactly like a genuine absence, so the
        # ``S_ISDIR`` gate below would silently drop it. But a runner directory
        # exposed only through such an alias can still have a LIVE Worker holding
        # the now-unlinked inode; skipping it lets the host yield stop Colima
        # without draining (hstack#1457). ``is_symlink()`` uses lstat (no
        # follow), so it is true for the broken link. A symlink LOOP already
        # raised inside ``_runner_stat_or_missing`` (ELOOP is an OSError, not ENOENT),
        # so only a genuine dangling link reaches here. Fail loud, do not skip.
        if entry_stat is None and entry.is_symlink():
            raise _seam().LeaseResumeError(
                "gpu-training-lease: runner base child "
                f"{entry} is a dangling symlink (target removed); refusing to "
                "skip a candidate runner directory whose alias target is gone "
                "while a Worker launched through it may still be live"
            )
        if entry_stat is not None and stat.S_ISDIR(entry_stat.st_mode):
            candidates.append(entry)
    return candidates


def _canonical_runner_under(candidate: Path, base: Path) -> Path:
    try:
        canonical = candidate.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            "gpu-training-lease: cannot resolve discovered runner candidate "
            f"{candidate} under managed root {base}: {exc}"
        ) from exc
    if canonical != base and canonical.parent != base:
        raise _seam().LeaseResumeError(
            "gpu-training-lease: discovered runner candidate escapes managed root: "
            f"{candidate} resolves to {canonical}, expected {base} or one of its "
            "direct children"
        )
    return canonical


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_abort_unresolved_pool_prefix', '_actions_runners_base', '_canonical_runner_under', '_colima_bin',
    '_command_failure_summary', '_declared_prefix_without_resolver', '_failure_exit_code', '_prefix_from_resolver',
    '_resolution_failure_detail', '_run_command', '_runner_dir_candidates', '_runner_pool_env_for_prefix',
    '_runner_pool_env_prefix', '_runner_stat_or_missing', '_validate_colima',
)
