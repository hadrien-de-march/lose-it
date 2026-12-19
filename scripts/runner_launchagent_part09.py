"""Part of ``runner_launchagent``, split out for the size cap (#1489).

``runner_launchagent`` loads one private copy of this module per instance of itself (``_load_split_part``) and
re-binds every name defined here, so callers and tests keep using ``runner_launchagent.<name>``.
"""

from __future__ import annotations

import argparse
import os
import sys
from types import ModuleType

_HOST: ModuleType  # set by runner_launchagent._load_split_part before this module runs


def _seam() -> ModuleType:
    """The ``runner_launchagent`` instance that loaded this copy, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split (#1489), so it
    must keep seeing the patched attribute."""
    return _HOST  # noqa: F821 -- injected by the loading script before this module runs


def _run_apply(args: argparse.Namespace) -> int:
    if os.environ.get(_seam().MAINTENANCE_AUTH_ENV) != "1":
        raise _seam().RunnerLaunchAgentError(
            "direct LaunchAgent reconfiguration is forbidden; use "
            "scripts/runner-maintain.sh so the runner is drained and unloaded first"
        )
    plist = _seam()._absolute(args.plist)
    root = _seam()._absolute(args.runner_root)
    _seam()._assert_apply_preconditions(plist, root)
    label, changed = _seam().apply_keepalive(plist, root)
    state = "updated" if changed else "already configured"
    print(
        f"runner-launchagent: {label} {state}: KeepAlive=true at {plist}; "
        "all other service fields preserved"
    )
    return 0


def _run_verify(args: argparse.Namespace) -> int:
    plist = _seam()._absolute(args.plist)
    root = _seam()._absolute(args.runner_root)
    label = _seam().verify_keepalive(plist, root)
    print(f"runner-launchagent: {label} verified KeepAlive=true at {plist}")
    return 0


def _run_verify_identity(args: argparse.Namespace) -> int:
    plist = _seam()._absolute(args.plist)
    root = _seam()._absolute(args.runner_root)
    try:
        # Inside the try because a declaration naming a plist that no
        # longer exists is a STALE declaration, reported through the
        # same exit code 5 as any other contradiction rather than
        # silently ignored (hstack#1542).
        skip_list = _seam()._load_skip_list(args.skip_list)
        data = _seam()._load_declared_plist(plist, skip_list)
        label = _seam()._service_identity(data, plist, root, skip_list)
    except _seam().RunnerSkipDeclarationConflictError as exc:
        # Exit 5, its own code: something WAS observed and it disagrees
        # with the operator skip list. Distinct from the fail-closed
        # exit 2 (nothing could be observed) because the resolution
        # differs -- the operator edits the skip list, and re-running
        # the scan unchanged will keep refusing (hstack#1542).
        print(exc.label)
        print(f"runner-launchagent: {exc}", file=sys.stderr)
        return 5
    except _seam().RunnerIdentityMismatchError as exc:
        # Exit 3 = READABLE plist proven to belong to another runner
        # root. Emit its internal launchd label on stdout so ownership
        # scans can still reject a foreign-root label collision before
        # they skip the otherwise proven-foreign plist.
        print(exc.label)
        print(f"runner-launchagent: {exc}", file=sys.stderr)
        return 3
    except _seam().RunnerLaunchAgentOutOfScopeError as exc:
        # Exit 6, NOT 3: the plist is not a plausible runner service,
        # which is a scope decision rather than a proof of foreignness
        # (hstack#1537). The Label goes to stdout as it does for rc=3,
        # so a caller can still refuse a collision with its selected
        # label.
        print(exc.label)
        print(f"runner-launchagent: {exc}", file=sys.stderr)
        return 6
    except _seam().RunnerLaunchAgentInertError as exc:
        # Exit 4, NOT 3: a proven-foreign plist carries a label its
        # callers compare against the selected one to catch a foreign-root
        # label collision, and an inert plist has no label to give them.
        # Its own code lets a caller skip it without attempting a
        # comparison that cannot be made, instead of reading an empty
        # label as a malformed rc=3.
        print(f"runner-launchagent: {exc}", file=sys.stderr)
        return 4
    print(f"runner-launchagent: {label} verified runner identity at {plist}")
    return 0


def _run_health(args: argparse.Namespace) -> int:
    launchagents_dir = _seam()._absolute(args.launchagents_dir)
    problems = _seam().health(
        launchagents_dir,
        args.label_prefix,
        require_keepalive=args.require_keepalive,
    )
    if problems:
        for problem in problems:
            print(f"runner-launchagent-health: {problem}")
        return 1
    print(
        f"runner-launchagent-health: healthy prefix={args.label_prefix} "
        f"launchagents={launchagents_dir}"
    )
    return 0


# The names the loading script binds back onto itself.
__all_moved__ = (
    '_run_apply', '_run_health', '_run_verify', '_run_verify_identity',
)
