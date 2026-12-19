#!/usr/bin/env bash
# worktree-claim helpers: lock-dir + heartbeat primitives.
#
# Sourced by ``worktree-claim.sh``; not intended for standalone execution.
# Functions here read globals defined in the main script:
#   LOCK_PREFIX, REPO, WORKTREE_ROOT, HEARTBEAT_STALE_MINUTES,
#   claim_token_env_var_name, HSTACK_WORKTREE_AGENTS, REPO/.hstack.yaml,
#   plus _compact_diag (defined here) consumed by classify/sidecar helpers.

# The session-token helpers live in a sibling file; source it from THIS file's
# directory so every sourcer of this lib (worktree-claim.sh, test harnesses) gets them.
# shellcheck source=worktree-claim-session.sh
source "$(dirname "${BASH_SOURCE[0]}")/worktree-claim-session.sh"
# shellcheck source=worktree-claim-readonly.sh
source "$(dirname "${BASH_SOURCE[0]}")/worktree-claim-readonly.sh"
# shellcheck source=worktree-claim-maintenance.sh
source "$(dirname "${BASH_SOURCE[0]}")/worktree-claim-maintenance.sh"

_slot_name() {
  local agent="$1" idx="$2"
  if [[ "$idx" -eq 0 ]]; then echo "$agent"; else echo "${agent}-${idx}"; fi
}

# ``normalize_agent_slug`` and ``_known_agents`` live in the main script
# alongside the env-prefix / repo-identity resolver they belong to — see
# worktree-claim.sh for both definitions.

_lock_dir() {
  echo "${LOCK_PREFIX}-$1.lock"
}

_lock_fingerprint() {
  local slot_dir="$1" token_diag wt_path_diag slot_root_diag
  local token wt_path slot_root hb_mtime hb_mtime_diag hb_first_diag
  _worktree_capture token token_diag cat "$slot_dir/token" || {
    echo "token-read-error:$(printf '%s' "$token_diag" | _compact_diag)"
    return 1
  }
  _worktree_capture wt_path wt_path_diag cat "$slot_dir/worktree_path" || {
    echo "worktree-path-read-error:$(printf '%s' "$wt_path_diag" | _compact_diag)"
    return 1
  }
  if [[ -e "$slot_dir/slot_root_path" ]]; then
    _worktree_capture slot_root slot_root_diag cat "$slot_dir/slot_root_path" || {
      echo "slot-root-path-read-error:$(printf '%s' "$slot_root_diag" | _compact_diag)"
      return 1
    }
  else
    slot_root=""
  fi
  _worktree_capture hb_mtime hb_first_diag stat -f%m "$slot_dir/heartbeat" \
    || _worktree_capture hb_mtime hb_mtime_diag stat -c%Y "$slot_dir/heartbeat" || {
    echo "heartbeat-stat-error:$(printf '%s' "${hb_first_diag}${hb_mtime_diag:+$'\n'$hb_mtime_diag}" | _compact_diag)"
    return 1
  }
  printf '%s|%s|%s|%s\n' "$token" "$wt_path" "$slot_root" "$hb_mtime"
}

_changed_lock_fingerprint_fields() {
  local expected="$1" observed="$2" field
  for field in token worktree_path slot_root_path heartbeat; do
    if [[ "${expected%%|*}" != "${observed%%|*}" ]]; then
      printf '%s ' "$field"
    fi
    expected="${expected#*|}"
    observed="${observed#*|}"
  done
}

_stale_lock_is_unchanged() {
  local ld="$1" expected="$2" observed
  if ! observed="$(_lock_fingerprint "$ld")"; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    echo "worktree-claim: REFUSAL_REASON=CLAIM_CHANGED refusing stale-slot mutation for '$ld': lock metadata read failed: $observed" >&2
    return 1
  fi
  if [[ "$observed" != "$expected" ]]; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    echo "worktree-claim: REFUSAL_REASON=CLAIM_CHANGED refusing stale-slot mutation for '$ld': changed fingerprint fields: $(_changed_lock_fingerprint_fields "$expected" "$observed"); preserve the current owner." >&2
    return 1
  fi
  if ! _is_stale "$(_slot_from_lock_dir "$ld")"; then
    WORKTREE_CLAIM_AUTO_CLEAN_REFUSED=1
    echo "worktree-claim: REFUSAL_REASON=CLAIM_CHANGED refusing stale-slot mutation for '$ld': heartbeat or claim grace window is no longer stale." >&2
    return 1
  fi
  return 0
}

_remove_lock_dir_nonrecursive() {
  local slot_dir="$1"
  case "$slot_dir" in
    "${LOCK_PREFIX}"-*.lock) ;;
    *)
      echo "ERROR: refusing to remove unexpected lock path '$slot_dir' (LOCK_PREFIX=$LOCK_PREFIX)." >&2
      return 1
      ;;
  esac
  [[ -d "$slot_dir" ]] || return 0
  rm -f \
    "$slot_dir/token" \
    "$slot_dir/worktree_path" \
    "$slot_dir/slot_root_path" \
    "$slot_dir/heartbeat" \
    "$slot_dir/claimed_at" \
    "$slot_dir/failed_at" \
    "$slot_dir/fail_reason" \
    "$slot_dir/blocked_by_path" \
    "$slot_dir/session_pid" \
    "$slot_dir/session_pid_start" \
    "$slot_dir/session_id" \
    "$slot_dir/state" \
    "$slot_dir/populating_pid" \
    "$slot_dir/populating_pid_start" \
    "$slot_dir/reserved_kib"
  rmdir "$slot_dir"
}

_claim_session_pid() {
  local line_diag
  # The LONG-LIVED agent process holding a claim: $CLAUDE_PID, else the first
  # ancestor of $PPID whose command is claude|codex|grok. $PPID itself is the
  # short-lived Bash-tool shell, dead seconds after the claim.
  if [[ "${CLAUDE_PID:-}" =~ ^[0-9]+$ ]]; then
    echo "$CLAUDE_PID"
    return 0
  fi
  local pid="${PPID:-0}" line ppid comm hops=0
  while [[ "$pid" =~ ^[0-9]+$ && "$pid" -gt 1 && "$hops" -lt 64 ]]; do
    _worktree_capture line line_diag ps -o ppid=,comm= -p "$pid" || {
      echo "ps failed for pid $pid: $(printf '%s' "$line_diag" | tr '\n' ' ')"
      return 1
    }
    read -r ppid comm <<< "$line"
    case "$(basename "${comm:-}")" in
      claude|claude-*|codex|codex-*|grok|grok-*) echo "$pid"; return 0 ;;
    esac
    pid="$ppid"
    hops=$((hops + 1))
  done
  echo "no claude/codex/grok ancestor of PPID=${PPID:-?} and CLAUDE_PID unset"
  return 1
}

_record_claim_session() {
  # session_pid_start is `ps -o lstart=` under LC_ALL=C TZ=UTC, the one
  # canonical form every reader compares in, so a locale or timezone change
  # between claim and clean can never read as PID reuse.
  # Best-effort: a missing session record only makes clean --auto-safe fall
  # back to its recency probes, which still keep a recently used slot.
  local ld="$1" sp
  echo "${CLAUDE_CODE_SESSION_ID:-${CODEX_SESSION_ID:-}}" > "$ld/session_id" \
    || echo "WARNING: worktree-claim: could not write $ld/session_id" >&2
  if ! sp="$(_claim_session_pid)"; then
    echo "WARNING: worktree-claim: no session pid recorded in $ld ($sp); clean --auto-safe will rely on its recency probes for this slot." >&2
    return 0
  fi
  if ! echo "$sp" > "$ld/session_pid" \
     || ! LC_ALL=C TZ=UTC ps -o lstart= -p "$sp" > "$ld/session_pid_start"; then
    echo "WARNING: worktree-claim: could not record session pid $sp in $ld" >&2
  fi
  return 0
}

_slot_from_lock_dir() {
  local slot_dir="$1"
  local base_name prefix_with_dash
  base_name="$(basename "${slot_dir%.lock}")"
  prefix_with_dash="$(basename "${LOCK_PREFIX}")-"
  echo "${base_name#${prefix_with_dash}}"
}

_heartbeat_file() {
  echo "$(_lock_dir "$1")/heartbeat"
}

_lock_dir_age_seconds() {
  local ld="$1"
  if [[ ! -d "$ld" ]]; then
    echo 0
    return 0
  fi
  echo $(( $(date +%s) - $(stat -f%m "$ld" 2>/dev/null || stat -c%Y "$ld" 2>/dev/null || echo 0) ))
}

_compact_diag() {
  # Collapse whitespace runs to '_' for single-line log safety, then bound the
  # length to 400 chars. Diagnostics are typically "<path>: <reason>" — e.g. a
  # failed redirect surfaces "<script>: line N: <path>: Is a directory" — where
  # the TRAILING reason is the most actionable part. Head-only truncation drops
  # it once the path-heavy prefix exceeds the cap: a 200-char cut once lost
  # ``Permission_denied`` (hstack#652, bumped to 400), and the 400 cut then lost
  # "directory" off "Is a directory" inside the deeper codex-fix worktree paths
  # (``RUNNER_TEMP/codex-fix-worktrees/<run_id>/codex-fix-issue-<n>/…``),
  # reddening test_worktree_claim_sidecar_git_pointer_rewrite_failure_surfaces_stderr.
  # A bigger fixed cap only defers the next depth, so elide the MIDDLE instead —
  # keeping BOTH the leading path and the trailing reason, still bounded.
  local s
  s="$(sed -E 's/[[:space:]]+/_/g; s/_$//')"
  local cap=400
  if (( ${#s} <= cap )); then
    printf '%s' "$s"
    return 0
  fi
  local marker='...'
  local keep=$(( (cap - ${#marker}) / 2 ))
  printf '%s%s%s' "${s:0:keep}" "$marker" "${s: -keep}"
}

_realpath_even_if_missing() {
  local target="${1:-}"
  [[ -n "$target" ]] || return 1
  if [[ "$target" != /* ]]; then
    target="${PWD%/}/${target}"
  fi

  local dir_part base_part resolved_dir
  dir_part="$(dirname -- "$target")" || return 1
  base_part="$(basename -- "$target")" || return 1

  resolved_dir="$(cd "$dir_part" 2>/dev/null && pwd -P)" || return 1
  if [[ "$base_part" == "." ]]; then
    printf '%s\n' "$resolved_dir"
    return 0
  fi
  if [[ "$resolved_dir" == "/" ]]; then
    printf '/%s\n' "$base_part"
    return 0
  fi
  printf '%s/%s\n' "$resolved_dir" "$base_part"
}

_is_stale() {
  local ld
  ld="$(_lock_dir "$1")"
  local hb="$(_heartbeat_file "$1")"
  # Grace window: a lock dir younger than 30s is considered a claim in
  # progress, never stale. This prevents a racing sibling from rm -rf'ing
  # a sibling's fresh mkdir between its mkdir and its first heartbeat touch.
  if [[ -d "$ld" ]]; then
    local dir_age
    dir_age="$(_lock_dir_age_seconds "$ld")"
    if [[ "$dir_age" -lt 30 ]]; then
      return 1
    fi
  fi
  # hstack#5683: a claim populating its slot outside the mutex holds it, whatever its heartbeat says.
  ! _slot_populating "$ld" || return 1
  [[ ! -f "$hb" ]] && return 0
  local age=$(( ($(date +%s) - $(stat -f%m "$hb" 2>/dev/null || stat -c%Y "$hb" 2>/dev/null || echo 0)) / 60 ))
  [[ "$age" -gt "$HEARTBEAT_STALE_MINUTES" ]]
}

_touch_heartbeat() {
  local sname="$1"
  local hb="$(_heartbeat_file "$sname")"
  [[ -f "$hb" ]] && touch "$hb"
}

_auto_heartbeat() {
  # Iterate EVERY lock dir regardless of whether reading individual
  # ``worktree_path`` files succeeds — this runs before command
  # dispatch on every invocation, so a single corrupted sibling
  # lock must NOT prevent healthy worktrees from refreshing their
  # heartbeat. Aborting the loop on one unreadable slot caused
  # live claims to miss their heartbeat refresh and get reclaimed
  # while still in use (review round 2 HIGH on #208).
  #
  # ``_read_slot_worktree_path_loud`` would return 1 with a loud
  # error on a read failure; in the heartbeat context we want the
  # quieter fallback so a transient I/O error is just "skip this
  # sibling, keep going". The explicit ``cat`` + ``|| continue``
  # keeps the heartbeat for healthy slots working.
  local cwd="${PWD}" caller_token
  caller_token="$(_session_token)"
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    local wt_path cat_err
    # Distinguish "file missing" (nothing to heartbeat for this
    # slot — skip silently) from "file unreadable" (log a warning
    # naming the slot so operators can investigate a slot whose
    # heartbeat is silently stopping, but keep iterating so
    # healthy siblings still refresh). review round 3 MEDIUM on
    # #208.
    if [[ ! -e "$slot_dir/worktree_path" ]]; then
      continue
    fi
    cat_err="${TMPDIR:-/tmp}/hstack-wt-hb-$$.err"
    : >"$cat_err"
    if ! wt_path="$(cat "$slot_dir/worktree_path" 2>"$cat_err")"; then
      local hb_sname
      hb_sname="$(_slot_from_lock_dir "$slot_dir")"
      echo "worktree-claim: _auto_heartbeat: skipping slot '$hb_sname' — worktree_path read failed:" >&2
      cat "$cat_err" >&2 || true
      rm -f "$cat_err"
      continue
    fi
    rm -f "$cat_err"
    if [[ -n "$wt_path" && "$cwd" == "$wt_path"* ]]; then
      local tok
      tok=$(cat "$slot_dir/token" 2>/dev/null || echo "")
      if [[ "$tok" == "$caller_token" ]]; then
        _auto_heartbeat_touch "$slot_dir" "$caller_token"
      fi
    fi
  done
}
