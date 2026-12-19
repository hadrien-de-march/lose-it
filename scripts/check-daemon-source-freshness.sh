#!/usr/bin/env bash
# Daemon source-freshness gate (Phase 2b of daemon-fleet-roadmap).
#
# The bash and codex own-pr daemons execute whatever code is on disk at
# process-start. $HSTACK_REPO is Dropbox-synced and another machine's
# commits arrive asynchronously, so the local main pointer can lag
# origin/main by hours or days. On 2026-05-22 that drift hid a stale-
# lease fix from every running daemon for ~3 hours.
#
# This helper is called by each daemon's start path. It asks
# origin/main how many commits the local HEAD is behind and, depending
# on the selected mode, either refuses to start (default), attempts a
# fast-forward pull, or merely reports.
#
# Usage:
#   check-daemon-source-freshness.sh <source-dir> [refuse|pull|report]
#
# Exit codes:
#   0  fresh, OR mode=pull successfully fast-forwarded, OR mode=report
#   7  stale in refuse mode, OR pull-mode preconditions blocked the
#      auto-pull (dirty worktree, not on main, diverged)
#   8  source-dir not a git repo, fetch failed, or other git error
#   9  usage / invalid args
set -euo pipefail

SCRIPT_NAME="$(basename "$0")"
RECENT_COMMITS_TO_LOG=5
FETCH_TIMEOUT_SECONDS=30

usage() {
  printf 'usage: %s <source-dir> [refuse|pull|report]\n' "$SCRIPT_NAME" >&2
  printf '  refuse (default): exit 7 if behind origin/main\n' >&2
  printf '  pull:             attempt git pull --ff-only on main; exit 7 if blocked\n' >&2
  printf '  report:           print the gap (informational), always exit 0\n' >&2
}

log_err() { printf '%s: %s\n' "$SCRIPT_NAME" "$*" >&2; }

if [[ $# -lt 1 || $# -gt 2 ]]; then
  usage
  exit 9
fi

source_dir="$1"
mode="${2:-refuse}"

case "$mode" in
  refuse|pull|report) ;;
  *)
    log_err "invalid mode '$mode' (expected refuse|pull|report)"
    usage
    exit 9
    ;;
esac

if [[ ! -d "$source_dir" ]]; then
  log_err "source dir does not exist: $source_dir"
  exit 8
fi

if ! git -C "$source_dir" rev-parse --git-dir >/dev/null 2>&1; then
  log_err "source dir is not a git repository: $source_dir"
  exit 8
fi

# Probe network freshness. ``timeout`` is not POSIX but is available on
# both macOS (via coreutils, or GNU timeout when installed) and Linux.
# Fall back to a plain fetch if the binary is missing; daemon hosts
# that lack ``timeout`` are rare enough that swallowing the network-
# stall risk for them is acceptable.
# Under the clone's host fetch lock, retrying only a lost ref-lock race (hstack#5742).
fetch_cmd=(bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/git-fetch-locked.sh" -C "$source_dir" fetch origin main --quiet)
if command -v timeout >/dev/null 2>&1; then
  fetch_cmd=(timeout "${FETCH_TIMEOUT_SECONDS}s" "${fetch_cmd[@]}")
fi

fetch_rc=0
"${fetch_cmd[@]}" || fetch_rc=$?
if [[ $fetch_rc -ne 0 ]]; then
  log_err "git fetch origin main failed in $source_dir (exit $fetch_rc)"
  log_err "  hint: check network, remote auth, or ${FETCH_TIMEOUT_SECONDS}s timeout"
  exit 8
fi

# Count how far HEAD lags origin/main. Use HEAD (not main) because a
# detached HEAD or feature-branch checkout should still be evaluated
# against the canonical reference branch.
behind=$(git -C "$source_dir" rev-list HEAD..origin/main --count 2>/dev/null || echo "")
if [[ -z "$behind" || ! "$behind" =~ ^[0-9]+$ ]]; then
  log_err "could not compute HEAD..origin/main commit gap in $source_dir"
  exit 8
fi

if [[ "$behind" -eq 0 ]]; then
  exit 0
fi

# Build a human-readable preview of the missed commits. Bounded length
# so log files stay manageable even when the gap is large.
recent_subjects=$(git -C "$source_dir" log HEAD..origin/main --oneline -n "$RECENT_COMMITS_TO_LOG" 2>/dev/null || echo "")

case "$mode" in
  report)
    printf 'source %s is %s commits behind origin/main\n' "$source_dir" "$behind"
    if [[ -n "$recent_subjects" ]]; then
      printf 'recent commits on origin/main not present locally:\n%s\n' "$recent_subjects"
    fi
    exit 0
    ;;
  refuse)
    log_err "source $source_dir is $behind commits behind origin/main"
    if [[ -n "$recent_subjects" ]]; then
      log_err "  recent commits on origin/main not present locally:"
      while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        log_err "    $line"
      done <<<"$recent_subjects"
    fi
    log_err "  resolve: cd $source_dir && git pull --ff-only origin main"
    log_err "  or set HSTACK_DAEMON_AUTO_PULL=1 before starting the daemon"
    exit 7
    ;;
  pull)
    # Auto-pull preconditions. Each refusal names the specific blocker
    # so the operator can resolve without guessing.
    current_branch=$(git -C "$source_dir" rev-parse --abbrev-ref HEAD 2>/dev/null || echo "")
    if [[ "$current_branch" != "main" ]]; then
      log_err "auto-pull blocked: $source_dir is on branch '$current_branch', not main"
      log_err "  switch to main manually: cd $source_dir && git checkout main"
      exit 7
    fi
    if [[ -n "$(git -C "$source_dir" status --porcelain 2>/dev/null || echo "dirty")" ]]; then
      log_err "auto-pull blocked: $source_dir has uncommitted changes"
      log_err "  resolve manually: cd $source_dir && git status"
      exit 7
    fi
    if ! git -C "$source_dir" pull --ff-only origin main --quiet; then
      log_err "auto-pull failed: $source_dir cannot fast-forward origin/main"
      log_err "  local main has diverged; resolve manually: cd $source_dir && git status"
      exit 7
    fi
    printf '%s: pulled %s commits into %s\n' "$SCRIPT_NAME" "$behind" "$source_dir"
    exit 0
    ;;
esac

# Unreachable — the case above is exhaustive over the validated mode
# set. Kept as a defense-in-depth fail-loud if a future edit adds a
# mode without an exit.
log_err "internal error: fell through mode dispatch (mode=$mode)"
exit 9
