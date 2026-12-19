#!/usr/bin/env bash
# Claude own-pr daemon — polls open PRs every $INTERVAL seconds and drives each
# actionable PR via `claude --dangerously-skip-permissions -p "/own-pr <pr>"`.
#
# This is the Claude executor counterpart to ``codex-own-pr-daemon.sh``.
# The two daemons are NOT interchangeable: codex burns OpenAI tokens via the
# OpenAI ``codex`` CLI; this daemon spawns Anthropic's ``claude`` CLI and
# bills the operator's Anthropic account. ``status`` line 1 is always
# ``executor: claude`` so an operator scanning logs cannot conflate them
# (see hstack#484).
#
# Subcommands: start | stop | status | restart | watch {add|remove|list}
#
# State directory: ~/.claude/<env_var_prefix-lowercase>-pr-daemon/
#   daemon.pid     PID file (single-instance lock)
#   daemon.log     poll-loop log
#   active/        one file per PR currently being driven (contents = child PID)
#   watch.txt      newline-delimited PR numbers (empty = drive every open PR)
#   pr-<N>.log     per-PR child session log
#
# Environment overrides (all optional — defaults derive from .hstack.yaml):
#   <PREFIX>_REPO              absolute path to the synced repo checkout.
#   <PREFIX>_DAEMON_REPO_ROOT  optional claimed worktree path to run from
#     while ``<PREFIX>_REPO`` remains the shared checkout for token
#     discovery and worktree-claim maintenance.
#   <PREFIX>_REPO_REMOTE       GitHub slug; defaults to repo.github in .hstack.yaml.
#   CLAUDE_DAEMON_CHILD_WORKTREE_AGENT  worktree-claim agent slug used to
#     allocate the per-child EXTERNAL worktree each ``/own-pr`` session runs
#     in (default ``claude-own-pr``). The child NEVER runs in the shared
#     Dropbox checkout — a ``git checkout`` there corrupts every other
#     agent's working copy via Dropbox sync (hstack#1330).
#   CLAUDE_DAEMON_INTERVAL     poll-loop seconds (default 60).
#   CLAUDE_DAEMON_MAX_CONCURRENT  cap on concurrent driven PRs (default 2,
#     matched to the usual 2 general self-hosted runner slots: 3 drivers on
#     2 runners oversubscribe the pool and thrash CI — the extra driver's
#     force-pushes cancel in-flight reviews and re-queue lanes that never
#     drain, so fewer concurrent PRs actually MERGE more per hour. Raise it
#     only on a host with more general runners; set 1 to fully serialize).
#   CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES  per-PR retries for the CI_FAILED
#     action before escalating to USERBLOCKED (default 2). The counter
#     lives in one PR-scoped file; head-branch resolution is retained
#     only for logging/prompt context, so transient ``headRefName``
#     lookup failures cannot fork or reset the retry budget.
#   HSTACK_DAEMON_INFRA_RETRY_CAP  Phase 3d: per-PR consecutive infra
#     CI failures (ENOSPC, runner offline, queue eviction, etc.) the
#     daemon will auto-re-run via ``gh run rerun --failed`` before
#     escalating to USERBLOCKED. Default 5. Infra retries do NOT burn
#     CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES — they have their own counter
#     so a bad runner can't park healthy PRs.
#   HSTACK_DAEMON_CANCEL_RERUN_CAP  Phase 3d: per-PR consecutive
#     ``cancelled_no_failure`` CI runs the daemon will re-run as a
#     whole run via ``gh run rerun <id>`` before escalating. Default 2.
#     This tight budget is separate from HSTACK_DAEMON_INFRA_RETRY_CAP
#     so recurring cancelled-only runs surface as likely workflow
#     timeouts instead of consuming the generic infra budget.
#   HSTACK_DAEMON_INFRA_RERUN_DISABLED  Phase 3d paranoid mode. When
#     ``=1`` the daemon STILL classifies infra failures but does NOT
#     invoke ``gh run rerun --failed`` — it just logs the classification
#     and falls through to today's CI_FAILED behavior. Useful for
#     diagnosing a classifier false-positive without disabling the
#     auto-rerun path code-wise.
#   HSTACK_DAEMON_INFRA_CANCEL_WALLTIME_SECONDS  Phase 3d. A cancelled
#     job whose wall-time is under this threshold is classified as
#     infra (queue eviction / runner removal). Default 600s. Tune
#     UP to be more conservative; DOWN to catch faster-cancelling
#     environments.

set -euo pipefail

# The rest of this script lives in sibling parts (size cap, #1489), sourced below in their original order so
# every statement runs exactly as before, in this shell. Every part is checked before any loads: a missing one
# stops the run before anything partial executes. The directory is found without dirname (test harnesses run
# this script under a PATH holding only the tools they stub) and made absolute.
_claude_own_pr_daemon_dir="${BASH_SOURCE[0]%/*}"
[[ "$_claude_own_pr_daemon_dir" != "${BASH_SOURCE[0]}" ]] || _claude_own_pr_daemon_dir=.
[[ "$_claude_own_pr_daemon_dir" == /* ]] || _claude_own_pr_daemon_dir="$PWD/$_claude_own_pr_daemon_dir"
for _claude_own_pr_daemon_part in setup gc-and-slots slot-swap-and-startup-claim child-claims child-records ci-retry refusals-and-stop child-markers-and-keepalive keepalive stranded-children child-signals child-identity pid-and-status status-and-actionable actionable-ci-and-issues orchestrate-defer defer-steps lifeline-and-wrapper drive-pr-dispatch drive-pr drive-pr-child drive-pr-session-and-followups followup-quarantine-and-loop loop loop-startup-and-cli; do
  if [[ ! -f "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-$_claude_own_pr_daemon_part.sh" ]]; then
    printf 'claude-own-pr-daemon: required part %s is missing; refusing to run partially\n' "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-$_claude_own_pr_daemon_part.sh" >&2
    exit 1
  fi
done
unset _claude_own_pr_daemon_part
# shellcheck source=claude-own-pr-daemon-setup.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-setup.sh"
# shellcheck source=claude-own-pr-daemon-gc-and-slots.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-gc-and-slots.sh"
# shellcheck source=claude-own-pr-daemon-slot-swap-and-startup-claim.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-slot-swap-and-startup-claim.sh"
# shellcheck source=claude-own-pr-daemon-child-claims.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-child-claims.sh"
# shellcheck source=claude-own-pr-daemon-child-records.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-child-records.sh"
# shellcheck source=claude-own-pr-daemon-ci-retry.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-ci-retry.sh"
# shellcheck source=claude-own-pr-daemon-refusals-and-stop.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-refusals-and-stop.sh"
# shellcheck source=claude-own-pr-daemon-child-markers-and-keepalive.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-child-markers-and-keepalive.sh"
# shellcheck source=claude-own-pr-daemon-keepalive.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-keepalive.sh"
# shellcheck source=claude-own-pr-daemon-stranded-children.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-stranded-children.sh"
# shellcheck source=claude-own-pr-daemon-child-signals.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-child-signals.sh"
# shellcheck source=claude-own-pr-daemon-child-identity.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-child-identity.sh"
# shellcheck source=claude-own-pr-daemon-pid-and-status.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-pid-and-status.sh"
# shellcheck source=claude-own-pr-daemon-status-and-actionable.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-status-and-actionable.sh"
# shellcheck source=claude-own-pr-daemon-actionable-ci-and-issues.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-actionable-ci-and-issues.sh"
# shellcheck source=claude-own-pr-daemon-orchestrate-defer.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-orchestrate-defer.sh"
# shellcheck source=claude-own-pr-daemon-defer-steps.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-defer-steps.sh"
# shellcheck source=claude-own-pr-daemon-lifeline-and-wrapper.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-lifeline-and-wrapper.sh"
# shellcheck source=claude-own-pr-daemon-drive-pr-dispatch.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-drive-pr-dispatch.sh"
# shellcheck source=claude-own-pr-daemon-drive-pr.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-drive-pr.sh"
# shellcheck source=claude-own-pr-daemon-drive-pr-child.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-drive-pr-child.sh"
# shellcheck source=claude-own-pr-daemon-drive-pr-session-and-followups.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-drive-pr-session-and-followups.sh"
# shellcheck source=claude-own-pr-daemon-followup-quarantine-and-loop.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-followup-quarantine-and-loop.sh"
# shellcheck source=claude-own-pr-daemon-loop.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-loop.sh"
# shellcheck source=claude-own-pr-daemon-loop-startup-and-cli.sh
source "$_claude_own_pr_daemon_dir/claude-own-pr-daemon-loop-startup-and-cli.sh"
