"""Split out of state to keep both under the size cap (#1489); state re-exports these names."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field

from codex_own_pr._gh_cli import gh_executable
from codex_own_pr._st_env import (
    logger,
)


@dataclass
class DaemonConfig:
    """Configuration for the own-pr daemon."""

    repo_root: str = ""
    state_dir: str = ""
    interval: int = 30
    max_runs_per_pr: int = 40
    max_concurrent_children: int = 4
    child_idle_timeout: int = 900
    child_max_runtime: int = 2700
    all_open: bool = False
    codex_model: str = ""
    extra_instructions: str = ""
    owner_login: str = ""
    platform: str = ""  # "alpaca" etc
    # ``engine`` selects the AI runtime that drives each per-PR run.
    # ``"codex"`` (default) calls ``codex exec``; ``"claude"`` calls
    # ``claude --dangerously-skip-permissions -p``. The choice is
    # persisted so child runs spawned later inherit it without
    # re-passing the flag (hstack#450).
    engine: str = "codex"
    # Infrastructure-GC knobs (Phase 3a/3b/3c). The poll loop runs
    # ``InfrastructureGC.step`` once every ``gc_every_n_cycles`` polls
    # — default 60 polls ≈ 30 min at the default 30s interval. The
    # other knobs configure the helper scripts; defaults match the
    # operator's "10-day + 50 GB" rule from the 2026-05-22 ENOSPC
    # incident. Tunable via the same-named env vars at config-write
    # time so an operator can dial things up on a fast-filling host
    # without editing code.
    gc_every_n_cycles: int = 60
    # Periodic in-loop source-freshness re-check (hstack#1122 follow-up 1).
    # The startup freshness gate is one-shot; a daemon whose checkout goes
    # stale mid-run (origin/main advanced ~N commits) otherwise keeps running
    # stale code and holding leases until restart. The poll loop re-runs the
    # canonical freshness helper once every ``freshness_recheck_every_n_cycles``
    # polls and self-terminates (graceful shutdown → leases released) on a
    # non-zero rc. Same cadence semantics as ``gc_every_n_cycles``; <=0
    # disables. ALWAYS refuse-mode (never auto-pull in-loop) because the daemon
    # modules are already imported — an in-process pull would run stale code
    # against fresh files (see _check_source_freshness).
    freshness_recheck_every_n_cycles: int = 60
    gc_incident_ttl_days: int = 10
    gc_incident_max_gb: float = 50.0
    gc_disk_refuse_pct: int = 95
    gc_disk_warn_pct: int = 90
    gc_port_refuse_pct: int = 90
    gc_port_warn_pct: int = 80
    gc_lock_min_age_hours: int = 1
    # Phase 3d docker-stack GC knobs (hstack#1120). The own-pr / CI path
    # leaks ephemeral ``docker compose`` stacks that nothing tears down on
    # merge/close/worktree-release; ``InfrastructureGC`` measured the disk
    # filling but had no remediation lever. ``gc_docker_enabled`` gates the
    # sweep; ``gc_stale_docker_minutes`` is the newest-mtime staleness
    # window for labelled/allow-listed ephemeral volumes (default 60 min
    # so same-day orphan stacks are reaped before they can crash-loop a
    # shared Docker Desktop VM); ``gc_stale_docker_days`` remains the
    # fallback day window when minutes are disabled; ``gc_docker_image_until_hours``
    # bounds the ``image prune --filter until=`` reap (0 disables image pruning).
    gc_docker_enabled: bool = True
    gc_stale_docker_days: int = 5
    gc_stale_docker_minutes: int = 60
    gc_docker_image_until_hours: int = 120
    # Operator opt-in: extra ANCHORED --allow-prefix globs for consumer-specific
    # ephemeral docker shapes (e.g. per-CI-lane stacks) beyond the baked
    # own-pr-*/codex-fix-issue-* defaults (hstack#1121 cycle-16). Empty by
    # default — the daemon cleans only its own unambiguous debris + anonymous
    # volumes unless an operator widens the scope here.
    gc_docker_allow_prefixes: list[str] = field(default_factory=list)
    # Phase 3e worktree size-cap GC mode (hstack#1221). The live worktree
    # checkouts under the agent buckets accumulate unbounded (the .incidents
    # archive GC reaps only the forensic mirror). "off" (default) skips the
    # phase; "dryrun" logs the oldest clean slots it would evict to bring a
    # bucket under its HSTACK_WORKTREE_CAP_<BUCKET>_GB cap; "enforce" deletes
    # them. Per-bucket caps are read by the ``hstack worktree gc`` CLI, so
    # only the mode is threaded through config here.
    gc_worktree_mode: str = "off"
    # Registry identity (hstack#634 defect 2). These populate the
    # ``(executor, repo_prefix, instance)`` triple the SQLite registry
    # + Phase 2c peer-enforcement key on. They MUST be set so two
    # daemons sharing an on-disk ``state_dir`` (the same logical slot)
    # are recognised as peers while distinct supervised per-agent
    # children (distinct state_dirs) are NOT. Left empty, EVERY codex
    # daemon collapsed to the same ``(codex, "", "")`` triple, so
    # peer-enforcement yielded all-but-one supervised child via
    # ``SystemExit(0)`` before logging — the silent supervisor flap
    # hstack#634 defect 2 covers. ``repo_env_prefix`` is the
    # ``.hstack.yaml`` prefix (e.g. ``QTP``); ``agent`` mirrors the
    # state-dir agent-scope identity (e.g. ``alfred`` /
    # ``alfred-instance-2``), empty for non-agent-scoped single daemons.
    repo_env_prefix: str = ""
    agent: str = ""


@dataclass
class PRState:
    """Per-PR mutable state tracked across daemon cycles."""

    pr_number: int = 0
    run_count: int = 0
    last_success_fingerprint: str = ""
    last_exit: int = -1
    last_attempt_fingerprint: str = ""
    failure_count: int = 0
    # Launch failures are counted separately from ``failure_count``
    # (which bumps on any non-zero completion). A "launch failure" is
    # a child that never ran — ``os.execvpe`` failed, claim helper
    # bailed, fork/env error. Conflating them with runtime failures
    # means a broken environment burns the run-retry budget without
    # ever starting the workflow. The daemon caps this counter
    # independently so a genuinely-broken host gives up on the launch
    # path while still letting runtime failures retry.
    launch_failure_count: int = 0
    # Consecutive times the child's shell exited with the dedicated
    # "worktree-claim pool exhausted" status (``_CLAIM_EXHAUSTION_EXIT``
    # in ``daemon.py``). Tracked separately from ``failure_count`` so
    # the claim-failure backoff can cap at a tighter ceiling than the
    # generic runtime-failure cap, and so the daemon can escalate via
    # a one-shot PR comment after N consecutive exhaustions rather
    # than disappearing into a 5-minute silent-backoff loop the
    # operator never sees. Resets on any non-exhaustion outcome
    # (success, blocked, other failure). hstack#156.
    claim_exhaustion_count: int = 0
    # True once the daemon has posted the "pool exhausted" escalation
    # comment for the current exhaustion streak, so we don't spam the
    # PR thread every retry. Cleared when ``claim_exhaustion_count``
    # resets. hstack#156.
    claim_exhaustion_comment_posted: bool = False
    # Consecutive times ``_check_docker_vm_health()`` returned
    # ``(False, ...)`` and the daemon refused to launch via
    # ``_record_preflight_refusal()``. Tracked SEPARATELY from
    # ``launch_failure_count`` because the two failure modes have
    # different recovery semantics: a launch failure means the child
    # never ran (broken environment, os.execvpe error) and burns the
    # tight ``_LAUNCH_FAILURE_CAP=2`` retry budget; a preflight
    # refusal means the host is temporarily under memory pressure or
    # dockerd is hiccuping and the workflow hasn't even attempted to
    # run. Conflating them retired healthy PRs after two short polls
    # of transient pressure (QTP #1693 round-7 HIGH). The daemon
    # caps this counter at ``_PREFLIGHT_REFUSAL_CAP`` (much higher
    # than the launch-failure cap) so the workflow eventually
    # surfaces a "permanently broken host" blocker without burning
    # the launch budget on transient noise. hstack#338 redesign
    # surfaced by QTP #1693.
    preflight_refusal_count: int = 0
    # Transient daemon-local launch blocker reason persisted when the
    # cross-agent boundary probe itself fails closed (for example:
    # ``gh pr view`` timeout / CLI auth failure). While the retry
    # backoff is active, status surfaces this reason directly instead
    # of looking like an unexplained idle PR. Set by
    # ``record_daemon_probe_failure`` in ``_daemon_launch.py``; reset
    # to "" on a successful preflight + spawn (``launch_for_pr``) or
    # any subsequent successful launch attempt. hstack#372 (QTP#1738)
    # POLICY REVERSAL: cross-agent probe failures used to fail-OPEN
    # (degrade through to launch). Persisting the reason + backoff
    # lets the daemon fail-CLOSED on transient ``gh`` errors without
    # blocking the PR forever.
    daemon_block_reason: str = ""
    next_retry_epoch: float = 0.0
    blocked_on_user_decision: bool = False
    blocked_comment_published_at: str = ""
    blocked_comment_floor_published_at: str = ""
    blocked_comment_anchor_is_synthetic: bool = False
    # Best-effort operator-facing summary of the escalation. Status
    # normally renders the live PR comment body from GitHub; this cache
    # is the fallback when a decision was detected during completion
    # but later status cannot fetch the PR snapshot.
    blocked_comment_summary: str = ""
    blocked_head_oid: str = ""
    # Last child that observed a PR head update after launch. This is
    # informational state for operators and scheduling: such children
    # are allowed to finish their own publish/salvage path, then the
    # daemon immediately relaunches on the newer head instead of treating
    # the old-head completion as a normal crash/backoff. hstack#580.
    superseded_by_head_change_count: int = 0
    last_superseded_old_head_oid: str = ""
    last_superseded_new_head_oid: str = ""
    last_superseded_at: str = ""
    last_superseded_exit: int = 0
    # Phase 3d. Consecutive INFRA-class CI failures we've auto-re-run
    # via ``gh run rerun --failed`` for this PR. Separate from
    # ``failure_count`` and ``launch_failure_count`` so a bad-runner /
    # disk-full episode can't burn the LLM-spawn budget. Capped by
    # ``HSTACK_DAEMON_INFRA_RETRY_CAP`` (default 5); resets to 0 when
    # the snapshot's pre-review checks no longer show failures (CI
    # made it past the gate). See ``_ci_failure_classify.try_infra_rerun``.
    ci_infra_retry_count: int = 0
    # hstack#1251 OPTION A. Consecutive ``cancelled_no_failure`` runs we've
    # auto-re-run for this PR — a SEPARATE budget from ``ci_infra_retry_count``
    # so a concurrency-supersede / workflow-timeout cancel gets a TIGHT cap
    # (``HSTACK_DAEMON_CANCEL_RERUN_CAP``, default 2) without being starved by —
    # or starving — the 5x budget for other infra signals (disk_full, runner
    # offline, …). A real supersede passes on the re-run; a genuine hung-test
    # timeout recurs and, at this cap, escalates to a human. Resets to 0
    # alongside ``ci_infra_retry_count`` when the PR leaves the infra-failure
    # state. See ``_ci_failure_classify.try_infra_rerun``.
    ci_cancel_rerun_count: int = 0
    # Phase 3d. Whether the at-cap USER DECISION REQUIRED escalation
    # comment has already been posted for the CURRENT infra-failure
    # episode. Dedups the cap-escalation comment so the daemon doesn't
    # re-post it on every poll while the runner stays broken (the codex
    # counterpart to the bash daemon's ``ci-infra-cap-comment-<pr>``
    # marker file). Resets to False alongside ``ci_infra_retry_count``
    # whenever the PR leaves the infra-failure state, so a future infra
    # blip can escalate again on a fresh budget.
    ci_infra_cap_comment_posted: bool = False
    # Phase 3d. The GitHub Actions run id / attempt most recently
    # submitted to ``gh run rerun --failed`` for this PR. This prevents
    # a 60s daemon poll from re-issuing the same rerun while GitHub is
    # still queueing or running the retry attempt. Resets alongside the
    # infra retry counter whenever the PR leaves infra-failure handling.
    ci_infra_reran_run_id: int = 0
    ci_infra_reran_run_attempt: int = 0
    ci_infra_reran_at: str = ""


def _repo_identity(repo_root: str) -> tuple[str, str, str]:
    """Return the real repo root, origin URL, and git common dir."""
    real_root = os.path.realpath(repo_root)

    # Get origin URL
    try:
        origin_url = subprocess.check_output(
            ["git", "-C", real_root, "remote", "get-url", "origin"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (subprocess.CalledProcessError, FileNotFoundError):
        origin_url = ""

    # Get git common dir
    try:
        git_common_dir = subprocess.check_output(
            ["git", "-C", real_root, "rev-parse", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        git_common_dir = os.path.realpath(
            os.path.join(real_root, git_common_dir)
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        git_common_dir = ""

    return real_root, origin_url, git_common_dir


def _normalize_agent_slug(raw: str) -> str:
    """Normalize a worktree agent slug to the shell-script format."""
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", raw.strip().lower())).strip("-")


def normalize_agent_identity(raw: str) -> str:
    """Reduce a worktree slot or PR-author identity to its agent prefix.

    Multiple instances of the same agent share a name root: ``morpheus``,
    ``morpheus-1``, ``morpheus-2`` are all the SAME agent for the purpose
    of cross-agent PR boundary checks (hstack#320). Strip any trailing
    ``-N`` suffix where N is a positive integer to collapse them to the
    common prefix. Returns empty string for empty input.
    """
    slug = _normalize_agent_slug(raw)
    if not slug:
        return ""
    return re.sub(r"-\d+$", "", slug)


_FOLLOWUP_HEAD_RE = re.compile(r"^medium-followup-from-(\d+)(?:$|-.*)")


_LEGACY_FOLLOWUP_HEAD_RE = re.compile(r"^(\d+)-medium-followup(?:$|-.*)")


def followup_parent_pr_number_from_head_ref(head_ref: str) -> int | None:
    """Return the parent PR number for a deferred-MEDIUM follow-up branch."""
    trimmed = (head_ref or "").strip()
    for pattern in (_FOLLOWUP_HEAD_RE, _LEGACY_FOLLOWUP_HEAD_RE):
        match = pattern.match(trimmed)
        if match is not None:
            return int(match.group(1))
    return None


def _degraded_followup_lookup(trimmed: str, parent_pr: int, reason: str, *args: object) -> None:
    logger.warning(
        "Follow-up parent owner lookup degraded for head_ref=%r parent_pr=%d: " + reason,
        trimmed,
        parent_pr,
        *args,
    )


def _followup_parent_head_ref(trimmed: str, parent_pr: int) -> str | None:
    """The parent PR's head branch; ``None`` after a named warning when the lookup degrades."""
    try:
        result = subprocess.run(
            [
                gh_executable(), "pr", "view", str(parent_pr),
                "--json", "headRefName", "--jq", ".headRefName",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except FileNotFoundError as exc:
        _degraded_followup_lookup(trimmed, parent_pr, "'gh' is not on PATH: %s", exc)
        return None
    except subprocess.TimeoutExpired as exc:
        _degraded_followup_lookup(trimmed, parent_pr, "gh pr view timed out after %ss: %s", exc.timeout, exc)
        return None
    if result.returncode != 0:
        stderr = result.stderr.strip() or "<empty stderr>"
        _degraded_followup_lookup(
            trimmed, parent_pr, "gh pr view exited rc=%d stderr=%s", result.returncode, stderr
        )
        return None
    parent_head_ref = result.stdout.strip()
    if not parent_head_ref:
        _degraded_followup_lookup(trimmed, parent_pr, "gh pr view returned an empty headRefName")
        return None
    return parent_head_ref
