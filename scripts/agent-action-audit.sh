#!/usr/bin/env bash
# agent-action-audit.sh — log every PR-write action with the originating
# agent so "who merged/commented/pushed this?" is answerable from a
# single tail.
#
# Why it exists: agents (claude bash daemon, codex Python daemon,
# interactive ``claude``/``codex`` CLI sessions, ad-hoc scripts) ALL
# authenticate to GitHub via the operator's PAT, so ``merged_by`` and
# ``committer`` fields on the merge commit are identical across
# sources — UI clicks AND ``gh pr merge`` from agents both show as
# ``hadrien-de-march`` author + ``web-flow`` committer. The forensic
# trail is otherwise indistinguishable.
#
# This wrapper inserts a per-action audit-log entry BEFORE the actual
# gh/git command runs, recording:
#
#   * UTC timestamp
#   * PR number
#   * action: merge | comment | push | reopen | close | edit
#   * agent identity (best-effort: env vars + process tree)
#   * pid + ppid
#   * hostname
#   * cmd argv (so the exact gh/git invocation is in the trail)
#
# Append-only log at $HSTACK_AGENT_AUDIT_LOG (default:
# ``~/.hstack/agent-audit/actions.log``). Read with ``tail -f`` to
# watch live; ``grep "pr=<N>"`` to find every action against a
# specific PR.
#
# Usage:
#   agent-action-audit.sh <action> <pr> -- <real-cmd> [args...]
#
# Examples:
#   agent-action-audit.sh merge 780 -- gh pr merge 780 --repo hadrien-de-march/hstack --squash
#   agent-action-audit.sh comment 780 -- gh pr comment 780 --body "..."
#
# Failure mode: if the audit-log write fails (disk full, permission),
# this script LOGS to stderr and proceeds with the wrapped command.
# Auditing must NOT block real work; missing-entries are acceptable,
# silently-blocked-actions are not.
#
# Exit code: forwards the wrapped command's exit code.

set -euo pipefail

if [[ $# -lt 3 ]]; then
  cat >&2 <<'USAGE'
Usage: agent-action-audit.sh <action> <pr> -- <real-cmd> [args...]

  <action>   merge | comment | push | reopen | close | edit | other
  <pr>       PR number (or "-" if not applicable)
  --         delimiter; everything after is the real command + args

Exit code: forwards the wrapped command's exit code.
USAGE
  exit 1
fi

ACTION="$1"
PR="$2"
shift 2
if [[ "$1" != "--" ]]; then
  echo "agent-action-audit: expected '--' delimiter as third arg, got '$1'" >&2
  exit 1
fi
shift

# Compute agent identity. Multiple env vars carry the agent slug
# depending on which daemon/session spawned us; pick the first one
# that's set.
agent_id="${OWN_PR_DAEMON_AGENT_SLUG:-${HSTACK_AGENT_SLUG:-${CODEX_DAEMON_AGENT:-${CLAUDE_DAEMON_AGENT:-unknown}}}}"
engine="${OWN_PR_DAEMON_ENGINE:-${HSTACK_AGENT_ENGINE:-manual}}"
# Carry the writer-lease holder if present — disambiguates between
# concurrent agents under the same agent slug.
lease_pr="${HSTACK_PR_WRITER_LEASE_PR:-}"
lease_token="${HSTACK_PR_WRITER_LEASE_TOKEN:-}"
lease_token_short=""
if [[ -n "$lease_token" ]]; then
  lease_token_short="${lease_token:0:8}"
fi
# Best-effort: name the parent process so post-hoc forensics can
# walk the chain (daemon-loop → spawned LLM → gh invocation).
parent_cmd=""
if [[ -n "${PPID:-}" ]]; then
  parent_cmd="$(ps -p "$PPID" -o comm= 2>/dev/null | tr -d '\n' || true)"
fi

log_dir="${HSTACK_AGENT_AUDIT_DIR:-$HOME/.hstack/agent-audit}"
log_file="${HSTACK_AGENT_AUDIT_LOG:-$log_dir/actions.log}"
mkdir -p "$log_dir" 2>/dev/null || true

ts="$(date -u +%FT%TZ)"
host="$(hostname -s 2>/dev/null || echo unknown)"

# Quote the cmd so it's parseable as a single field even when it
# contains spaces. Use a printf format that escapes embedded
# single-quotes for shell-level greppability.
cmd_quoted="$(printf '%q ' "$@")"

# One-line append. Field separator: ' | ' so cmd can contain spaces.
{
  printf '%s | pr=%s | action=%s | agent=%s | engine=%s | host=%s | pid=%s | ppid=%s | parent=%s | lease=%s/%s | cmd=%s\n' \
    "$ts" "$PR" "$ACTION" "$agent_id" "$engine" "$host" "$$" "${PPID:-?}" "${parent_cmd:-?}" "$lease_pr" "$lease_token_short" "$cmd_quoted"
} >> "$log_file" 2>/dev/null || {
  echo "agent-action-audit: failed to write to $log_file (continuing with wrapped command)" >&2
}

# Run the real command; forward its exit code.
"$@"
