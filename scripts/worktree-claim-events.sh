# shellcheck shell=bash
# worktree-claim: the per-host worktree event log (programme actor-budgets-2026-12, row 1; docs/plans/actor-budgets-2026-12.md).
# Sourced by worktree-claim-classify-registration.sh, so every caller of the removal helpers has it; not executable
# on its own.
#
# Every claim, release and reap appends one JSON line through worktree_events.py (beside this file) to
# HSTACK_WORKTREE_EVENTS_LOG, default ~/.hstack/worktree-claim/events.jsonl. A release or reap carries the tree's
# private bytes, measured BEFORE git removes it and bounded in time (HSTACK_WORKTREE_EVENTS_MEASURE_TIMEOUT).
# A failed write NEVER fails the claim, release or reap: it warns on stderr naming the log, and the caller goes on.
# Nothing here writes to stdout, which a claim's caller evals.

WORKTREE_EVENTS_DIR="${BASH_SOURCE[0]%/*}"
[[ "$WORKTREE_EVENTS_DIR" != "${BASH_SOURCE[0]}" ]] || WORKTREE_EVENTS_DIR=.
[[ "$WORKTREE_EVENTS_DIR" == /* ]] || WORKTREE_EVENTS_DIR="$PWD/$WORKTREE_EVENTS_DIR"

# The path of the Python helper <name>: beside this library, or in the main checkout once a removal has moved away the
# very slot this script runs from (``cd <slot> && bash scripts/worktree-claim.sh release <slot>``). Without the second
# place such a release lost its event and never started its reaper, so its checkout stayed on disk with rc 0.
_wc_helper_py() {
  local dir="$WORKTREE_EVENTS_DIR"
  [[ -f "$dir/$1" || ! -f "${REPO:-}/scripts/$1" ]] || dir="$REPO/scripts"
  printf '%s\n' "$dir/$1"
}

# Print a tree's private bytes, ``absent`` when there is no tree, or ``null:<reason>``; always returns 0.
_wc_event_measure() {
  local out rc=0
  out="$(python3 "$(_wc_helper_py worktree_events.py)" measure "$1")" || rc=$?
  if [[ "$rc" -ne 0 || -z "$out" ]]; then
    out="null:worktree_events.py measure failed (rc=$rc)"
  fi
  printf '%s\n' "$out"
}

# Append one event: _wc_event <claim|release|reap> <path> [<private>] [--reused 0|1]. Warns, never fails.
_wc_event() {
  local event="$1" path="$2" private="${3:-}" rc=0
  python3 "$(_wc_helper_py worktree_events.py)" record --event "$event" --path "$path" --private "$private" \
    --repo "${repo_slug:-}" --repo-root "${REPO:-}" --pid "$$" "${@:4}" >&2 || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "WARNING: worktree-claim: the ${event} event of ${path} was not logged (worktree_events.py rc=${rc}, log ${HSTACK_WORKTREE_EVENTS_LOG:-${HOME:-~}/.hstack/worktree-claim/events.jsonl}); the ${event} itself goes on." >&2
  fi
  return 0
}

# After a removal succeeded: a ``release`` when the caller's context is a release, else a ``reap``. A tree that was
# not on disk (``absent``) freed nothing and is not logged.
_wc_event_removed() {
  local context="$1" path="$2" private="$3" event=reap
  [[ "$private" != absent ]] || return 0
  [[ "$context" != release* ]] || event=release
  _wc_event "$event" "$path" "$private"
}
