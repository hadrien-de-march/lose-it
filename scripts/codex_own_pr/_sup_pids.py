"""Split out of _supervisor to keep both under the size cap (#1489); _supervisor re-exports these
names.
"""

from __future__ import annotations

import argparse
import importlib
import os
import shlex
import subprocess
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING, Any

from codex_own_pr._sup_core import (
    _assign_unowned_prs_to_cover_agent,
    _coerce_pid,
    _configured_supervisor_agents,
)
from codex_own_pr._sup_spawn import (
    _child_stop_result_is_stale,
)

if TYPE_CHECKING:
    import types



def _seam() -> ModuleType:
    """``codex_own_pr._supervisor``, looked up at call time.

    Tests monkeypatch names on it, and this code lived there before the size-cap split
    (#1489), so it must keep seeing the patched attribute."""
    return importlib.import_module("codex_own_pr._supervisor")


def _stop_started_children_after_start_failure(
    *,
    repo_root: str,
    children_meta: list[dict[str, Any]],
) -> tuple[list[str], list[tuple[str, int, str]]]:
    stopped_agents: list[str] = []
    failures: list[tuple[str, int, str]] = []
    for child in children_meta:
        agent = str(child.get("agent") or "")
        if not agent:
            continue
        try:
            rc, stdout, stderr = _seam().stop_child_daemon(
                repo_root=repo_root,
                agent=agent,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            failures.append((agent, -1, str(exc)))
            continue
        if rc == 0 or _child_stop_result_is_stale(rc, stdout, stderr):
            stopped_agents.append(agent)
            continue
        failures.append((agent, rc, stderr.strip() or stdout.strip()))
    return stopped_agents, failures


def _is_pid_running(pid: int) -> bool:
    """Return True when ``pid`` is alive on the current host."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _supervised_child_pid_is_active(child: dict[str, Any]) -> bool:
    """Return True when supervisor child metadata still points at a daemon loop."""
    from codex_own_pr._orphan_gc import (
        _pid_alive_as_codex_loop,
        _supervised_child_state_dir,
    )

    pid, expected_state_dir = _supervised_child_state_dir(child)
    if pid is None or expected_state_dir is None:
        return False
    alive_codex, cmdline, probe_error = _pid_alive_as_codex_loop(
        pid, expected_state_dir=expected_state_dir
    )
    if cmdline is None:
        raise RuntimeError(
            "failed to inspect supervised child "
            f"pid={pid} state_dir={expected_state_dir}: "
            f"{probe_error or 'unknown ps failure'}"
        )
    return alive_codex


def _raw_pid_probe_is_active(pid: object) -> bool:
    """Fallback liveness probe for transitional no-``_orphan_gc`` installs."""
    coerced_pid = _coerce_pid(pid)
    return coerced_pid > 0 and _seam()._is_pid_running(coerced_pid)


def _raw_supervised_child_pid_is_active(child: dict[str, Any]) -> bool:
    """Legacy child liveness fallback when richer orphan-GC probes are unavailable."""
    return _raw_pid_probe_is_active(child.get("pid", 0))


def _is_expected_missing_orphan_gc_import(exc: ImportError) -> bool:
    """Return True only for the transitional no-``_orphan_gc`` module case."""
    return (
        isinstance(exc, ModuleNotFoundError)
        and getattr(exc, "name", "") == "codex_own_pr._orphan_gc"
    )


def _read_pid_cmdline(pid: int) -> tuple[str | None, str]:
    """Return ``(cmdline, detail)`` for ``pid``.

    ``cmdline is None`` means ``ps`` inspection failed and ``detail``
    names the error. ``cmdline == ""`` means the probe succeeded but
    reported no command line (dead PID, blank response, or unrelated
    process without the expected tokens).
    """
    if pid <= 0:
        return "", ""
    try:
        proc = subprocess.run(
            ["ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    return (proc.stdout or "").strip(), ""


def _pid_matches_tokens(
    pid: int,
    *token_sets: tuple[str, ...],
) -> tuple[bool | None, str]:
    """Return whether ``pid``'s cmdline matches any token set.

    ``True``: cmdline matched one token set.
    ``False``: cmdline probe succeeded but matched none of them.
    ``None``: cmdline probe itself failed.
    """
    cmdline, detail = _read_pid_cmdline(pid)
    if cmdline is None:
        return None, detail
    if not cmdline:
        return False, ""
    try:
        argv = shlex.split(cmdline)
    except ValueError:
        # ``ps`` emits raw argv text, not shell-escaped source. A trailing
        # free-form extra-instructions token can therefore contain unmatched
        # quotes that defeat ``shlex.split`` even though the earlier
        # state-dir/bootstrap flags are intact. Fall back to whitespace
        # tokenization so exact-token PID guards still work on real daemons.
        argv = cmdline.split()
    for token_set in token_sets:
        token_iter = iter(token_set)
        expected = next(token_iter, None)
        for arg in argv:
            if expected is None:
                break
            if arg == expected:
                expected = next(token_iter, None)
        if expected is None:
            return True, cmdline
    return False, cmdline


def _read_existing_supervisor(supervisor_path: str) -> dict[str, Any] | None:
    """Delegate state metadata while retaining original patch bindings."""
    from codex_own_pr._supervisor_metadata import _read_existing_supervisor as implementation

    return implementation(supervisor_path)


def _probe_supervisor_pid_started_at(pid: int) -> float:
    """Delegate state metadata while retaining original patch bindings."""
    from codex_own_pr._supervisor_metadata import _probe_supervisor_pid_started_at as implementation

    return implementation(pid)


@dataclass
class _SupervisorPlan:
    """What ``cmd_supervisor_start`` resolved before spawning any child."""

    all_open: bool
    explicit_refs: set[int]
    extra_instructions: str
    by_owner: dict[str, list[int]]
    unowned: list[tuple[int, str]]
    unowned_assigned_to: str | None
    unowned_refs_assigned: list[int]


@dataclass(frozen=True)
class _ChildSpawnSettings:
    """The finalized ``daemon start`` knobs every child is spawned with."""

    interval: int
    max_runs: int
    max_concurrent: int
    model: str
    engine: str

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> _ChildSpawnSettings:
        return cls(
            interval=int(args.interval),
            max_runs=int(args.max_runs),
            max_concurrent=int(args.max_concurrent),
            model=(args.model or "").strip(),
            engine=(getattr(args, "engine", "codex") or "codex").strip(),
        )


def _plan_supervisor_children(
    args: argparse.Namespace, cli: types.ModuleType, repo_root: str, coordinator_agent: str
) -> _SupervisorPlan:
    """Resolve the requested refs and the open PRs per owner; exit when nothing can be covered."""
    all_open, explicit_refs, extra_instructions = _requested_supervisor_refs(args, cli)

    # Enumerate before forking children so a transient gh failure
    # surfaces as a single supervisor-level error instead of N
    # mysterious per-child crashes. Pass ``repo_root`` so the gate
    # filters resolved owners through the configured agent roster
    # (``fix/foo`` → owner ``"fix"`` lands in ``unowned`` instead of
    # spawning a stray ``OWN_PR_DAEMON_AGENT=fix`` child) (#425
    # review HIGH).
    include_refs = None if all_open else set(explicit_refs)
    by_owner, unowned = _seam().enumerate_open_pr_owners(
        repo_root=repo_root,
        include_refs=include_refs,
    )
    if all_open:
        for agent in _configured_supervisor_agents(repo_root):
            by_owner.setdefault(agent, [])
    plan = _SupervisorPlan(all_open, explicit_refs, extra_instructions, by_owner, unowned, None, [])
    _assign_unowned_to_coordinator(plan, repo_root, coordinator_agent)
    _refuse_unmatched_explicit_refs(plan)
    _exit_when_no_owned_prs(plan)
    return plan


def _requested_supervisor_refs(args: argparse.Namespace, cli: types.ModuleType) -> tuple[bool, set[int], str]:
    """``(all_open, explicit refs, extra instructions)``; exit 2 when neither refs nor --all-open was given."""
    # Initial enumeration still gives each child its current owner-specific
    # refs, but --all-open must stay live inside the child so newly opened
    # same-owner PRs are discovered without restarting the supervisor.
    all_open = bool(args.all_open)
    explicit_refs: set[int] = set()
    raw_refs, raw_extra = cli._split_refs_and_extra(
        list(args.positional),
        list(getattr(args, "extra_tokens", [])),
    )
    if raw_refs:
        explicit_refs = set(cli._collect_valid_pr_refs(raw_refs, source=""))
    extra_instructions = " ".join(raw_extra)
    if not all_open and not explicit_refs:
        print("No PRs provided. Use explicit refs or --all-open.", file=sys.stderr)
        sys.exit(2)
    return all_open, explicit_refs, extra_instructions


def _assign_unowned_to_coordinator(plan: _SupervisorPlan, repo_root: str, coordinator_agent: str) -> None:
    # hstack#636: auto-cover unowned-prefix PRs by routing them to the
    # coordinator child. Pre-fix, ``unowned`` PRs were silently parked
    # (one-line warning at startup, then no progress) — operators saw
    # green "running" children with ``run_count=0`` forever. With the
    # coordinator now adopting them and a ``watch_override_refs.json``
    # pre-seeded inside its state dir, the cross-agent guard lets the
    # child drive them. ``--strict-agent-prefix`` (legacy single-agent
    # mode, hstack#578) opts out of supervisor mode entirely, so the
    # auto-cover only applies in supervisor mode where ``coordinator``
    # is the natural catch-all identity.
    if plan.all_open and plan.unowned:
        plan.unowned_refs_assigned = _assign_unowned_prs_to_cover_agent(
            repo_root=repo_root,
            cover_agent=coordinator_agent,
            unowned=plan.unowned,
            by_owner=plan.by_owner,
        )
        if plan.unowned_refs_assigned:
            plan.unowned_assigned_to = coordinator_agent


def _refuse_unmatched_explicit_refs(plan: _SupervisorPlan) -> None:
    if not plan.all_open and plan.explicit_refs:
        open_owned_refs = sorted({ref for refs in plan.by_owner.values() for ref in refs})
        unmatched_refs = sorted(plan.explicit_refs - set(open_owned_refs))
        if unmatched_refs:
            print(
                "supervisor: requested PR refs did not all match open "
                "same-repo PRs owned by configured agents. Refusing to "
                "start a partial supervisor so no requested PR is silently "
                "left uncovered. "
                f"requested_refs={sorted(plan.explicit_refs)} "
                f"unmatched_refs={unmatched_refs} "
                f"open_owned_refs={open_owned_refs} "
                f"unowned_prs={plan.unowned}",
                file=sys.stderr,
            )
            sys.exit(1)


def _exit_when_no_owned_prs(plan: _SupervisorPlan) -> None:
    if not plan.by_owner:
        if plan.unowned:
            print(
                "supervisor: no open PRs match a configured agent "
                "identity. Unowned (head_ref prefix not in agents "
                f"roster): {plan.unowned}",
                file=sys.stderr,
            )
        else:
            print("supervisor: no open PRs to cover", file=sys.stderr)
        sys.exit(2)


def _report_unowned_prs(plan: _SupervisorPlan) -> None:
    unowned = plan.unowned
    if not unowned:
        return
    if plan.unowned_assigned_to and plan.unowned_refs_assigned:
        # hstack#636: the cover assignment is the answer the
        # operator wants — name it FIRST so they don't think the
        # PRs were silently parked.
        print(
            f"supervisor: covering {len(plan.unowned_refs_assigned)} unowned-prefix "
            f"PR(s) {plan.unowned_refs_assigned} via the coordinator child "
            f"``{plan.unowned_assigned_to}``. Head refs: "
            f"{[(n, h) for n, h in unowned if n in set(plan.unowned_refs_assigned)]}. "
            "Pre-seeded the cover child's watch_override_refs so the "
            "cross-agent boundary check lets these branches through. "
            "Restart with ``--strict-agent-prefix`` to opt back into the "
            "legacy single-agent --all-open behaviour (#636).",
            file=sys.stderr,
        )
    else:
        # Defensive fallback: should only fire if the coordinator
        # state-dir write failed silently (it shouldn't — we let
        # OSError propagate). Keep the legacy message text so logs
        # are searchable.
        print(
            "supervisor: NOTE — the following open PRs are not owned "
            f"by any agent in the configured roster: {unowned}. They "
            "will not be covered by any spawned child. Resolve by "
            "renaming the head branch to ``<agent>/...`` or by "
            "starting a single-agent daemon manually.",
            file=sys.stderr,
        )
