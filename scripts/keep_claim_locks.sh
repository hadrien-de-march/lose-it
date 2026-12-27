#!/usr/bin/env bash
# Keep the worktree claim locks of this account out of reach of the host's temp cleaner.
#
# Usage: keep_claim_locks.sh [folder]    default: ${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}, as worktree-claim.sh reads it
#
# A claim records its owner in small files under <folder>/hstack-worktree-<repo>-<slot>.lock. macOS deletes every night
# the files of /tmp that were last READ days ago (/usr/libexec/tmp_cleaner) and leaves their folders: on 2026-12-27 nine
# locks of one pool had lost their owner, session and claim time while their slots were still held. Reading them does
# not save them: APFS moves a file's read time only when it is older than its last write. This step sets the read time
# alone (touch -a), so every heartbeat and sweep, which grade a lock by its modification time, sees what it saw before.
# A lock removed meanwhile is no failure, and nothing is ever created.
#
# Exit 0: done, also with no lock at all. 1: a lock could not be kept; find or touch names it on stderr. 2: no folder.
set -euo pipefail

folder="${1:-${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}}"
[[ -d "$folder" ]] || { echo "keep_claim_locks: no folder '${folder}'" >&2; exit 2; }
kept=0 failed=0
shopt -s nullglob
for lock in "$folder"/hstack-worktree-*.lock "$folder"/hstack-incidents-*; do
  [[ -d "$lock" && ! -L "$lock" && -O "$lock" ]] || continue
  if find "$lock" -type f -exec touch -a -c {} +; then
    kept=$((kept + 1))
  elif [[ -d "$lock" ]]; then
    failed=$((failed + 1))
  fi
done
echo "keep_claim_locks: ${kept} claim locks under ${folder} kept from the temp cleaner, ${failed} failed"
[[ "$failed" -eq 0 ]]
