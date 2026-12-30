#!/usr/bin/env bash
# Sourced by gc-merged-pr-worktrees.sh: is anyone still USING this worktree?
# Split out beside gc_worktree_locked.sh at the fleet file-size cap.
#
# A merged PR and a clean tree say nothing about whether a session is still
# standing in the checkout. Measured downstream (2026-10-07): a reclaimer
# released an ACTIVE deploy worktree whose claim PID was dead -- the session
# had re-parented, the tree was clean, and the deploy was mid-flight. So no
# single signal authorises a removal here; each of these only VETOES one:
#
#   keep-marker  a ``.<name>-keep`` file at the worktree root (``.hstack-keep``,
#                or a consumer's own spelling such as ``.<project>-keep``) -- a
#                active intent, whether or not git ignores it; an EMPTY one (no
#                ``until=``, no ``pr=``) expires after --keep-marker-expire-days
#   live-process any process with its cwd or an open file inside the tree
#   claimed      ``.hstack-claim-pid`` names a live process (worktree-claim.sh)
#   occupancy-unprovable  a probe that could not answer -- KEPT, never "free"
#
# A DEAD claim PID is never a reason to remove: it only stops vetoing, and the
# tree still has to be clean, unoccupied and PR-authorised like any other.
#
# Two depths. The unlocked survey runs the full probe (any open file in the
# tree; occupancy_holders may have to walk it). The locked re-check, which runs
# under the host-wide mutation mutex, runs a cwd-only process scan instead so
# the mutex is not held across a tree walk; the marker and claim checks are
# local at both depths; named-PR state is queried only by the unlocked survey.

# The claim-pid file worktree-claim.sh writes into a claimed worktree; "0" is
# its "no caller pid" sentinel.
GC_CLAIM_PID_FILE=".hstack-claim-pid"

# occupancy_reason <path> <full|cwd|survey>: print a keep reason and return 0 when the
# worktree must be kept; return 1 when nothing vetoes its removal. ``survey`` is the
# cheap first pass: the markers and the claim only. Measured on the shared host
# (2026-12-07, load ~48): an ``lsof +D`` on every tree BEFORE its PR verdict decided 25
# of 115 trees in 1500 s, so the process probe runs only on a tree the verdict would
# remove (``occupancy_dispose``).
occupancy_reason() {
  local path="$1" depth="$2"
  occupancy_marker_reason "$path" "${depth/survey/full}" && return 0
  occupancy_claim_reason "$path" && return 0
  [ "$depth" = survey ] && return 1
  occupancy_process_reason "$path" "$depth" && return 0
  return 1
}

# occupancy_dispose <path> <branch> <state>: the recent-activity grace (gc_worktree_activity.sh), then the full
# process probe (``lsof +D``) of a tree the PR verdict authorised, then ``dispose``; either one keeps it.
occupancy_dispose() {
  local reason
  recent_activity_vetoes "$1" "$2" && return 0
  if reason="$(occupancy_process_reason "$1" full)"; then
    note_kept "$reason" "$1" "$2"
    return 0
  fi
  dispose "$@"
}

# A ``.<name>-keep`` file (any name) directly at the worktree root. An EMPTY one older than
# KEEP_MARKER_EXPIRE_DAYS (set by gc_worktree_markers.sh; unset means 0, never, for a caller that
# does not load that file) no longer vetoes (hstack#4478).
occupancy_marker_reason() {
  local path="$1" depth="$2" out rc=0
  out="$(python3 "$_self_dir/gc_keep_markers.py" --path "$path" --phase "$depth" \
    --repo "$SLUG" --proof "$GC_MARKER_PROOF_FILE" --report "$GC_MARKER_REPORT_FILE" \
    --stale-days "$KEEP_MARKER_STALE_DAYS" --expire-days "${KEEP_MARKER_EXPIRE_DAYS:-0}" 2>&1)" || rc=$?
  if [ "$rc" -eq 0 ]; then
    case "$out" in
      clear) return 1 ;;
      keep-marker|keep-marker-stale) printf '%s' "$out"; return 0 ;;
    esac
  fi
  warn keep-marker-unprovable "$path" "marker reader failed (rc=$rc): $out; kept"
  printf 'occupancy-unprovable'
  return 0
}

# shellcheck source=worktree-slot-populating.sh
. "${BASH_SOURCE[0]%/*}/worktree-slot-populating.sh"

# Prints claimed when a claim still populating the slot outside the mutex (hstack#5683) holds it: before its
# claim-pid file exists, whatever its heartbeat says; occupancy-unprovable when the claim locks cannot be listed or
# a marked lock's slot path cannot be read (hstack#5701). Returns 1 otherwise.
occupancy_populating_reason() {
  local real rc=0 locks="${HSTACK_WORKTREE_LOCK_TMPDIR:-/tmp}"
  # A claim's private staging path (worktree-claim-stage.sh): only that claim, or the next one once it is gone, removes it.
  case "$1" in */.claim-staging/*) printf 'claimed'; return 0 ;; esac
  real="$(cd "$1" && pwd -P)" || real="$1"
  # Tracker #5708 (parent #5865): a symlink alias of a staging tree is that tree, so its physical path is vetoed too.
  case "$real" in */.claim-staging/*) printf 'claimed'; return 0 ;; esac
  slot_populating_lock_for "$1" "$real" "$locks" >/dev/null || rc=$?
  case "$rc" in
    0) printf 'claimed' ;;
    1) return 1 ;;
    *) warn claim-lock-unprovable "$1" "cannot list the claim locks under $locks, or read one's slot path (rc=$rc); kept"
       printf 'occupancy-unprovable' ;;
  esac
}

# Prints claimed / occupancy-unprovable and returns 0 when the claim vetoes.
occupancy_claim_reason() {
  occupancy_populating_reason "$1" && return 0
  occupancy_claim_pid_reason "$1"
}

# The recorded claim pid alone: prints claimed when it names a live process,
# occupancy-unprovable when that cannot be decided, and returns 0 in both cases.
occupancy_claim_pid_reason() {
  local path="$1" file pid
  file="$path/$GC_CLAIM_PID_FILE"
  [ -e "$file" ] || return 1
  if ! pid="$(tr -d '[:space:]' <"$file" 2>&1)"; then
    warn claim-pid-unreadable "$path" "cannot read $file: $pid; kept"
    printf 'occupancy-unprovable'; return 0
  fi
  [ "$pid" = "0" ] && return 1
  occupancy_pid_verdict "$path" "$file" "$pid"
}

# The verdict on pid $3, read from $2 for the tree $1; prints and returns as the function above.
occupancy_pid_verdict() {
  local path="$1" file="$2" pid="$3" err
  # Process 1 is no holder: a claim whose caller had already ended recorded it. Who holds the tree is not known, so
  # it is kept; that is a verdict, not a failed probe.
  if [ "$pid" = "1" ]; then printf 'claimed'; return 0; fi
  if ! [[ "$pid" =~ ^[0-9]+$ ]] || [ "$pid" -le 1 ]; then
    warn claim-pid-malformed "$path" "$file holds '$pid', not a process id; kept"
    printf 'occupancy-unprovable'; return 0
  fi
  if err="$(kill -0 "$pid" 2>&1)"; then printf 'claimed'; return 0; fi
  case "$err" in
    *"No such process"*) return 1 ;;
  esac
  # EPERM is another user's LIVE process; anything else cannot be decided.
  warn claim-pid-unprovable "$path" "kill -0 $pid from $file could not decide: ${err:-no diagnostic}; kept"
  printf 'occupancy-unprovable'
  return 0
}

# Prints live-process / occupancy-unprovable and returns 0 when a process vetoes.
occupancy_process_reason() {
  local path="$1" depth="$2" out rc=0 real
  # lsof reports resolved paths (/private/tmp, not /tmp, on macOS).
  if ! real="$(cd "$path" 2>&1 && pwd -P)"; then
    warn live-process-unprovable "$path" "cannot resolve the real path: $real; kept"
    printf 'occupancy-unprovable'; return 0
  fi
  # ``type -P``: gc_worktree_read_bound.sh defines a function of that name, which is no proof of the program.
  type -P lsof >/dev/null || {
    warn live-process-unprovable "$path" "lsof is not installed, so no process scan can prove the tree unused; kept"
    printf 'occupancy-unprovable'; return 0
  }
  case "$depth" in
    full) out="$(occupancy_holders "$path" "$real")" || rc=$? ;;
    cwd) out="$(lsof -a -d cwd -F n 2>&1)" || rc=$? ;;
    *) die "internal error: unknown occupancy depth '$depth'" ;;
  esac
  # A hit still keeps the tree, but its diagnostics must leave the sweep INCOMPLETE.
  occupancy_lsof_hit "$real" "$depth" "$out" && { occupancy_lsof_unanswered "$path" "$depth" "$rc" "$out" "$real" >/dev/null; printf 'live-process'; return 0; }
  occupancy_lsof_unanswered "$path" "$depth" "$rc" "$out" "$real"
}

# occupancy_holders <path> <real path>: lsof's ``p`` record of each process with a file or its cwd in the tree.
# One list of the host's open files answers in 1 to 3 s; ``lsof +D`` stats every file of the tree first (6 to 71 s a
# worktree on a busy Mac, at times past the caller's limit). The list decides ONLY when it is whole: exit 0, at least
# one process, no line beyond its records, and a path lsof prints unescaped. Otherwise the walk answers, as before, and
# stderr says why. That is a note and no ``warn``: a problem would call the sweep INCOMPLETE though the walk answered.
occupancy_holders() {
  local held rc=0
  held="$(occupancy_listed_holders "$2")" || rc=$?
  if [ "$rc" -eq 0 ]; then printf '%s' "$held"; return 0; fi
  printf 'NOTE  %s: the list of open files does not decide (status %s); lsof +D walks the tree\n' "$1" "$rc" >&2
  lsof +D "$1" -F p 2>&1
}

# Status 0 only for a whole list. Else lsof's own status when lsof failed (142: cut at the read limit), or 1 when lsof
# ended well and its list is refused; the reason is on stderr, except where that status is all there is to say.
# Letters compare without case: on a case-insensitive volume git's spelling of a path may differ from the kernel's.
occupancy_listed_holders() (
  local -a ended
  set -o pipefail
  LC_ALL=C
  case "$1" in *[![:print:]]* | *\\*) printf 'NOTE  lsof prints this path escaped: %s\n' "$1" >&2; exit 1 ;; esac
  lsof -n -P -F pn 2>&1 | OCCUPANCY_TREE="$1" LC_ALL=C awk '
    BEGIN { tree = tolower(ENVIRON["OCCUPANCY_TREE"]); below = tree "/" }
    /^p[0-9]/ { pid = $0; seen = 1; next }
    /^f/ || /^$/ { next }
    /^n/ { name = tolower(substr($0, 2)); if (name == tree || index(name, below) == 1) held[pid] = 1; next }
    { if (!broken) print "NOTE  the list of open files says: " $0 > "/dev/stderr"; broken = 1 }
    END {
      if (!broken && !seen) print "NOTE  the list of open files names no process" > "/dev/stderr"
      if (broken || !seen) exit 1
      for (pid in held) print pid
    }' || { ended=("${PIPESTATUS[@]}"); [ "${ended[0]}" -eq 0 ] || exit "${ended[0]}"; exit 1; }
)

# lsof exits 1 when it finds nothing. Any line beyond its -F records --
# including its own WARNINGs, which can be a permission failure scanning a
# subtree of the candidate -- means the scan may be incomplete, so the probe
# did not answer. Prints occupancy-unprovable and returns 0 in that case.
occupancy_lsof_unanswered() {
  local path="$1" depth="$2" rc="$3" out="$4" real="$5" line diag="" count=0 skip_tail=0
  # A shell loop, not a grep pipeline: an early-exiting reader would SIGPIPE
  # the writer on a large warning stream and pipefail would read it as clean.
  while IFS= read -r line; do
    case "$line" in
      p* | f* | n* | '') continue ;;
    esac
    if occupancy_lsof_unrelated_mount "$line" "$real"; then skip_tail=1; continue; fi
    if (( skip_tail )) && [[ "$line" =~ ^[[:space:]]*Output\ information\ may\ be\ incomplete\.?$ ]]; then
      skip_tail=0; continue
    fi
    skip_tail=0; count=$((count + 1)); [ "$count" -le 3 ] && diag="$diag$line "
  done <<<"$out"
  if [ "$rc" -gt 1 ] || [ "$count" -gt 0 ]; then
    warn live-process-unprovable "$path" "lsof ($depth) could not answer (rc=$rc, $count diagnostic line(s)): $diag"
    printf 'occupancy-unprovable'
    return 0
  fi
  return 1
}

# True only for lsof's "can't stat() <type> file system <mount>" warning when
# <mount> is provably disjoint from the candidate: neither the candidate, nor
# one of its ancestors, nor inside it. Such a mount cannot hold the candidate or
# a process cwd inside it (seen on CI as /run/user/0, hstack#3046). Every other
# diagnostic line -- including this shape for a related mount -- still vetoes.
occupancy_lsof_unrelated_mount() {
  local line="$1" real="$2" mount
  [[ "$line" =~ ^lsof:\ WARNING:\ can\'t\ stat\(\)\ [^[:space:]]+\ file\ system\ (/[^[:space:]]*)$ ]] || return 1
  mount="${BASH_REMATCH[1]%/}"
  [[ -n "$mount" ]] || return 1
  [[ "$real" == "$mount" || "$real" == "$mount"/* || "$mount" == "$real"/* ]] && return 1
  return 0
}

# True when lsof's -F output names a process in the tree (full: any ``p``
# record; cwd: an ``n`` record at or below the path).
occupancy_lsof_hit() {
  local path="$1" depth="$2" out="$3" line
  while IFS= read -r line; do
    case "$depth:$line" in
      full:p[0-9]*) return 0 ;;
      cwd:"n$path"|cwd:"n$path/"*) return 0 ;;
    esac
  done <<<"$out"
  return 1
}
