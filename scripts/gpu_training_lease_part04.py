"""Part of ``gpu-training-lease``, split out for the size cap (#1489).

``gpu-training-lease`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``gpu-training-lease.<name>``.
"""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from types import ModuleType

_HOST: ModuleType  # set by gpu-training-lease._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``gpu-training-lease`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _anchor_legacy_runner_dir(raw_dir: str, args: argparse.Namespace) -> Path:
    """Resolve one v1 relative runner path without using the release CWD."""

    recorded = Path(raw_dir).expanduser()
    base = _validated_v1_recovery_base(raw_dir, recorded, args)
    # A v1 claim made with ``--actions-runners-base .`` persisted each child
    # runner as a single component (for example ``actions-runner-hstack``).
    # The recovery anchor names the POOL, so first map that component beneath
    # the explicit base. Also retain compatibility with a v1 claim whose base
    # was the runner directory itself: that shape is usable only when the
    # explicit base has the same basename and is structurally a runner.
    candidate_options = _seam()._v1_runner_candidates(raw_dir, recorded, base)
    return _seam()._single_registered_runner(raw_dir, base, candidate_options)


def _validated_v1_recovery_base(raw_dir: str, recorded: Path, args: argparse.Namespace) -> Path:
    """The explicit, absolute, resolvable pool anchor a relative v1 runner path may be recovered under."""
    if any(part in ("", ".", "..") for part in recorded.parts):
        raise _seam().LeaseResumeError(
            "version-1 lease has unsafe relative runner dir "
            f"{raw_dir!r}; keep the lease and repair its yield_actions[].dir manually"
        )
    configured_base, explicit_base = _seam()._actions_runners_base(args)
    if not explicit_base or not configured_base.is_absolute():
        raise _seam().LeaseResumeError(
            "version-1 lease has relative runner dir "
            f"{raw_dir!r}; retry with an explicit absolute --actions-runners-base "
            "pointing at the original pool so the stopped runner is not guessed from "
            "the release working directory"
        )
    try:
        base = configured_base.resolve()
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            f"configured runner base {configured_base} cannot be resolved "
            f"({_seam()._resolution_failure_detail(exc)}); keeping lease for recovery"
        ) from exc
    if len(recorded.parts) > 1:
        if recorded.parent.name != base.name:
            raise _seam().LeaseResumeError(
                "version-1 relative runner dir parent does not match the explicit "
                f"recovery anchor: recorded={raw_dir!r}, anchor={base}"
            )
    return base


def _recorded_pool_prefix(action: dict[str, object]) -> str | None:
    """The pool prefix journalled with a runner action, validated.

    Absent on a lease written before this field existed; those resume by
    resolving, exactly as they always did. A PRESENT value has to be a usable
    prefix, because it is handed straight to a ``<PREFIX>_RUNNERS_ROOT`` name --
    a corrupt one would point the maintainer at a pool nobody named.
    """
    recorded = action.get("pool_prefix")
    if recorded is None:
        return None
    if not isinstance(recorded, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", recorded):
        raise _seam().LeaseResumeError(
            f"corrupt lease runner action has invalid pool_prefix={recorded!r}; "
            "keeping lease for recovery"
        )
    return recorded


def _pool_prefix_for_resume(
    action: dict[str, object],
    runner_maintain: Path,
    resolved: dict[str, str],
) -> tuple[str, bool]:
    """The prefix this runner action resumes under; re-derive it AND journal it.

    Returns the prefix and whether it had to be re-derived, so the caller folds
    it into the ONE migration write that already precedes every mutation.

    A lease written before this field existed carries no prefix, so releasing it
    has to ask the resolver -- and the resolver is fallible. Keeping that answer
    only in the releasing process left the journal exactly as it was found: a
    release that resolved, then failed to start a runner, retained a lease whose
    NEXT release paid the same fallible call again, so a resolver that had since
    become unavailable left the remaining runner stopped although the required
    value had already been produced once (hstack#1508 review round 17 HIGH).
    Backfilling it makes the derivation happen at most once per action for the
    lifetime of the lease -- the same shape as the v1 dir/bin migrations above,
    recorded by the same single write.

    Re-derived ONCE per DISTINCT maintainer bin: ``resolved`` memoises the answer
    across actions that share a maintainer. Nothing is invented when resolution
    fails -- ``_runner_pool_env_prefix`` aborts, and the lease is kept unwritten
    rather than backfilled with a placeholder that would name no real pool.

    The backfilled value is read back through ``_recorded_pool_prefix`` so it is
    held to exactly the validation a claim-time value gets: a prefix this journal
    would refuse to READ must never be written into it.
    """
    recorded = _recorded_pool_prefix(action)
    if recorded is not None:
        return recorded, False
    key = str(runner_maintain)
    if key not in resolved:
        resolved[key] = _seam()._runner_pool_env_prefix(os.environ.copy(), runner_maintain)
    action["pool_prefix"] = resolved[key]
    backfilled = _recorded_pool_prefix(action)
    if backfilled is None:
        raise AssertionError("backfilled pool prefix vanished from the runner action")
    return backfilled, True


def _validated_lease_version(data: dict[str, object]) -> int:
    if "version" not in data:
        raise _seam().LeaseResumeError(
            "corrupt lease file: missing required version metadata; keeping lease "
            "for manual recovery"
        )
    version = data["version"]
    if type(version) is not int or version not in (1, _seam().LEASE_VERSION):
        raise _seam().LeaseResumeError(
            f"unsupported GPU training lease version {version!r}; keeping lease for manual recovery"
        )
    return version


def _validated_yield_actions(data: dict[str, object]) -> list[object]:
    if "yield_actions" not in data:
        raise _seam().LeaseResumeError(
            "corrupt lease file: missing required yield_actions recovery journal; "
            "keeping lease for manual recovery"
        )
    actions_raw = data["yield_actions"]
    if not isinstance(actions_raw, list):
        raise _seam().LeaseResumeError(
            "corrupt lease file: yield_actions must be a list, got "
            f"{type(actions_raw).__name__}; keeping lease for recovery"
        )
    return actions_raw


def _validated_action(index: int, action: object) -> tuple[str, dict[str, object]]:
    """``(kind, row)`` of one journalled yield action, refusing a malformed row."""
    if not isinstance(action, dict):
        raise _seam().LeaseResumeError(
            f"corrupt lease yield_actions[{index}] must be an object, got "
            f"{type(action).__name__}; keeping lease for recovery"
        )
    kind = action.get("kind")
    if kind not in ("runner", "colima"):
        raise _seam().LeaseResumeError(
            f"corrupt lease yield_actions[{index}] has unknown kind={kind!r}; "
            "keeping lease for recovery"
        )
    return str(kind), action


def _explicit_colima_bin(args: argparse.Namespace) -> Path:
    replacement_colima = _seam()._colima_bin(args)
    if replacement_colima is None:
        raise _seam().LeaseResumeError(
            "explicit Colima recovery helper unexpectedly resolved to none"
        )
    return replacement_colima


def _prepare_absolute_colima_action(
    action: dict[str, object],
    args: argparse.Namespace,
    colima_bin: str,
    colima_path: Path,
    configured_colima: object,
) -> bool:
    """Re-anchor an absolute Colima action; ``True`` when its recorded helper changed."""
    if configured_colima:
        replacement_colima = _explicit_colima_bin(args)
        action["bin"] = str(replacement_colima)
        return str(replacement_colima) != colima_bin
    try:
        action["bin"] = str(
            _seam()._validate_colima(colima_path.resolve())
        )
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            f"recorded Colima helper {colima_path} cannot be "
            f"resolved ({_seam()._resolution_failure_detail(exc)}); "
            "keeping lease for recovery"
        ) from exc
    return False


def _prepare_runner_action(
    action: dict[str, object],
    args: argparse.Namespace,
    version: int,
    resolved_prefixes: dict[str, str],
) -> tuple[tuple[Path, Path, str], bool]:
    """``((runner dir, runner-maintain bin, pool prefix), migrated)`` for one runner action."""
    runner_dir, dir_migrated = _prepared_runner_dir(action, args, version)
    runner_maintain, bin_migrated = _prepared_runner_maintain(action, args, version)
    pool_prefix, backfilled = _pool_prefix_for_resume(
        action, runner_maintain, resolved_prefixes
    )
    return (runner_dir, runner_maintain, pool_prefix), dir_migrated or bin_migrated or backfilled


def _prepared_runner_dir(
    action: dict[str, object], args: argparse.Namespace, version: int
) -> tuple[Path, bool]:
    raw_dir = action.get("dir")
    if not isinstance(raw_dir, str) or not raw_dir:
        raise _seam().LeaseResumeError(
            f"corrupt lease runner action has invalid dir={raw_dir!r}; keeping lease"
        )
    runner_dir = Path(raw_dir).expanduser()
    if not runner_dir.is_absolute():
        if version != 1:
            raise _seam().LeaseResumeError(
                f"version-{version} lease violates the absolute runner-dir contract: {raw_dir!r}"
            )
        runner_dir = _anchor_legacy_runner_dir(raw_dir, args)
        action["dir"] = str(runner_dir)
        return runner_dir, True
    return _canonical_recorded_runner_dir(action, version, raw_dir, runner_dir)


def _canonical_recorded_runner_dir(
    action: dict[str, object], version: int, raw_dir: str, runner_dir: Path
) -> tuple[Path, bool]:
    try:
        resolved_runner_dir = runner_dir.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            f"recorded runner dir {raw_dir!r} cannot be resolved: {exc}; "
            "keeping lease for recovery"
        ) from exc
    if version != 1 and resolved_runner_dir != runner_dir:
        raise _seam().LeaseResumeError(
            f"version-{version} recorded runner dir changed canonical identity: "
            f"recorded={runner_dir}, resolved={resolved_runner_dir}; keeping lease "
            "instead of restarting a different runner"
        )
    if version == 1 and resolved_runner_dir != runner_dir:
        # v1 allowed an absolute symlink spelling.  Persist its
        # canonical identity before upgrading the schema so a failed
        # first restart leaves a valid v2 action instead of an alias
        # that the next retry must reject as identity drift.
        action["dir"] = str(resolved_runner_dir)
        return resolved_runner_dir, True
    return resolved_runner_dir, False


def _prepared_runner_maintain(
    action: dict[str, object], args: argparse.Namespace, version: int
) -> tuple[Path, bool]:
    recorded_bin = action.get("bin")
    _validate_recorded_runner_maintain_bin(recorded_bin, version)
    explicit_override = bool(
        args.runner_maintain_bin or os.environ.get("HSTACK_RUNNER_MAINTAIN_BIN")
    )
    if version == 1 and recorded_bin is None and not explicit_override:
        raise _seam().LeaseResumeError(
            "version-1 lease runner action is missing its runner-maintain bin; "
            "retry with an explicit absolute --runner-maintain-bin pointing at "
            "the original recovery helper instead of selecting today's default"
        )
    if explicit_override:
        # An explicit release-time override is a deliberate recovery
        # anchor.  Persist it as part of the v1-to-v2 migration below.
        runner_maintain = _seam()._runner_maintain_bin(args)
    else:
        runner_maintain = _recorded_runner_maintain(recorded_bin)
    if version == 1:
        # A v1 compatibility override is part of the schema migration, not
        # ambient state for this one invocation. Persist the exact helper
        # selected during validation so a failed start leaves an
        # independently replayable v2 lease.
        action["bin"] = str(runner_maintain)
        return runner_maintain, True
    return runner_maintain, False


def _validate_recorded_runner_maintain_bin(recorded_bin: object, version: int) -> None:
    if recorded_bin is not None and (
        not isinstance(recorded_bin, str) or not recorded_bin
    ):
        raise _seam().LeaseResumeError(
            f"corrupt lease runner action has invalid bin={recorded_bin!r}; "
            "keeping lease for recovery"
        )
    if version != 1 and recorded_bin is None:
        raise _seam().LeaseResumeError(
            f"version-{version} lease runner action is missing required bin; "
            "keeping lease for recovery instead of selecting a different helper"
        )
    if version != 1 and recorded_bin is not None:
        versioned_path = Path(str(recorded_bin)).expanduser()
        if not versioned_path.is_absolute():
            raise _seam().LeaseResumeError(
                f"version-{version} lease violates the absolute runner-maintain "
                f"bin contract: {recorded_bin!r}; keeping lease for recovery"
            )


def _recorded_runner_maintain(recorded_bin: object) -> Path:
    if recorded_bin is None:
        raise AssertionError("missing runner-maintain bin escaped validation")
    recorded_path = Path(str(recorded_bin)).expanduser()
    if not recorded_path.is_absolute():
        raise _seam().LeaseResumeError(
            "version-1 lease has relative runner-maintain bin "
            f"{recorded_bin!r}; retry with an explicit absolute "
            "--runner-maintain-bin instead of resolving it from the release CWD"
        )
    try:
        resolved_maintainer = recorded_path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise _seam().LeaseResumeError(
            "recorded runner-maintain bin cannot be resolved: "
            f"{recorded_path}: {_seam()._resolution_failure_detail(exc)}; "
            "keeping lease for recovery"
        ) from exc
    return _seam()._validate_runner_maintain(resolved_maintainer)


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_anchor_legacy_runner_dir', '_canonical_recorded_runner_dir', '_explicit_colima_bin',
    '_pool_prefix_for_resume', '_prepare_absolute_colima_action', '_prepare_runner_action', '_prepared_runner_dir',
    '_prepared_runner_maintain', '_recorded_pool_prefix', '_recorded_runner_maintain',
    '_validate_recorded_runner_maintain_bin', '_validated_action', '_validated_lease_version',
    '_validated_v1_recovery_base', '_validated_yield_actions',
)
