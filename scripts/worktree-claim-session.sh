#!/usr/bin/env bash
# worktree-claim helpers: the claiming SESSION's token and shared read capture.
#
# Sourced by ``worktree-claim-locks.sh`` (split out of it to keep both files
# under the size cap, #1489); not intended for standalone execution. Reads the
# globals the main script defines: claim_token_env_var_name, REPO, WORKTREE_ROOT.

# Path of the persisted session token readable from the CURRENT cwd, or empty.
#
# Factored out of ``_session_token`` so that function and
# ``_session_token_source`` cannot drift on the one question "where would the
# token come from from here" -- they answered it independently before.
#
# ``git rev-parse --show-toplevel`` returns the current worktree's root for
# linked worktrees too, which is what lets a release invoked from ``backend/``
# or ``frontend/`` still authenticate as the owning session; fall back to CWD
# when not inside a git tree at all.
_persisted_session_token_path() {
  local toplevel=""
  if command -v git >/dev/null 2>&1; then
    toplevel="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  fi
  if [[ -n "$toplevel" && -f "$toplevel/.hstack-session-token" ]]; then
    printf '%s\n' "$toplevel/.hstack-session-token"
  elif [[ -f .hstack-session-token ]]; then
    printf '%s\n' ".hstack-session-token"
  fi
}

# The persisted token that is actually USABLE from here, or nothing.
#
# A file that EXISTS is not a token. An empty, whitespace-only or unreadable
# ``.hstack-session-token`` makes ``cat`` yield a token that matches no lock,
# which is the ownership-NOT-PROVEN case -- indistinguishable in its effect
# from having no file at all, and the opposite of a foreign owner. Existence
# and usability are asked here ONCE so ``_session_token_source`` and
# ``_session_token`` cannot answer them differently again.
_persisted_session_token_value() {
  local path value
  path="$(_persisted_session_token_path)"
  [[ -n "$path" ]] || return 1
  # Readability is asked by the READ, not by a separate -r test: a redundant
  # test would drift from what cat actually does, and cat already fails for
  # every unreadable file (verified by mutation -- the -r line changed nothing).
  value="$(cat "$path" 2>/dev/null)" || return 2
  # Whitespace-only is empty for this purpose: it cannot equal a lock token.
  [[ -n "${value//[[:space:]]/}" ]] || return 3
  printf '%s\n' "$value"
}

# Which source ``_session_token`` WOULD draw from here:
# env|persisted|unusable-token-file|generated.
#
# ``generated`` is the load-bearing one: it means NO token was resolvable, so
# ``_session_token`` mints a fresh UUID that cannot match ANY lock. Ownership
# was then never PROVEN -- it was not disproven -- and a caller must say so
# rather than assert a different owner. ``unusable-token-file`` is the SAME
# evidential state reached by a different route: a token file is present but
# yields nothing to compare, so it must not be reported as ``persisted``
# either (agent review of hstack#1861).
_session_token_source() {
  if [[ -n "$(resolve_first_nonempty_env "$claim_token_env_var_name" "HSTACK_CLAIM_TOKEN" "")" ]]; then
    printf 'env\n'
  elif _persisted_session_token_value >/dev/null; then
    printf 'persisted\n'
  elif [[ -n "$(_persisted_session_token_path)" ]]; then
    printf 'unusable-token-file\n'
  else
    printf 'generated\n'
  fi
}

# Explain a token mismatch HONESTLY. The two causes have OPPOSITE remedies, and
# naming the wrong one sends the reader hunting a peer that does not exist.
#
# Measured on lose-it 2026-09-10: a ``release`` invoked from the
# SHARED repo root reported "slot owned by different session" for a slot the
# caller genuinely owned (the lock's token was byte-identical to the
# ``.hstack-session-token`` at the worktree root). Both the owning session and
# the operator read that as a live peer and stopped; the operator's next step
# would have been ``--force``, which is the one thing that must never be
# reached for on a guess. The refusal itself was CORRECT -- ownership could not
# be proven from that cwd -- but the message asserted a fact the code had not
# established.
_session_token_mismatch_reason() {
  local slot="${1:-}" source
  source="$(_session_token_source)"
  if [[ "$source" == "unusable-token-file" ]]; then
    printf "ownership of slot '%s' could NOT BE PROVEN from this directory: %s exists but is unreadable or holds no token, so a throwaway token was used that cannot match any lock. This is NOT evidence that another session owns the slot. Repair or remove that file and re-run from inside the worktree, or export %s / HSTACK_CLAIM_TOKEN. Reach for --force only after confirming the recorded owner is not alive." "$slot" "$(_persisted_session_token_path)" "$claim_token_env_var_name"
  elif [[ "$source" == "generated" ]]; then
    printf "ownership of slot '%s' could NOT BE PROVEN from this directory: no %s / HSTACK_CLAIM_TOKEN in the environment and no .hstack-session-token at the git toplevel, so a throwaway token was used that cannot match any lock. This is NOT evidence that another session owns the slot. Re-run from inside the worktree (where .hstack-session-token lives), or export the claim token. Reach for --force only after confirming the recorded owner is not alive." "$slot" "$claim_token_env_var_name"
  else
    printf "slot '%s' is held by a DIFFERENT session token. Reach for --force only after confirming the recorded owner is not alive." "$slot"
  fi
}

_session_token() {
  # Priority:
  #   1. repo-scoped or HSTACK_CLAIM_TOKEN — set by a prior `claim` in this shell; enables idempotent reclaim.
  #   2. .hstack-session-token — persisted at the worktree's git toplevel
  #      when the slot was first claimed; re-enters it from any
  #      subdirectory inside the worktree (e.g., backend/, frontend/).
  #   3. Freshly generated UUID per invocation — ensures two sub-agents sharing the same
  #      parent env (same TERM_SESSION_ID) do NOT collide on a single pool slot.
  # TERM_SESSION_ID is NOT used as a fallback: it is inherited by parallel sub-processes
  # and caused agents to claim the same physical worktree despite the pool having free slots.
  local token
  token="$(resolve_first_nonempty_env "$claim_token_env_var_name" "HSTACK_CLAIM_TOKEN" "")"
  if [[ -n "$token" ]]; then
    echo "$token"
    return
  fi
  # Resolve the persisted token from the worktree root so a release
  # invoked from ``backend/`` or ``frontend/`` still authenticates as
  # the owning session. ``git rev-parse --show-toplevel`` returns the
  # current worktree's root for linked worktrees too; fall back to CWD
  # when not inside a git tree at all.
  local persisted
  if persisted="$(_persisted_session_token_value)"; then
    printf '%s\n' "$persisted"
    return
  fi
  # A token file that is PRESENT but yields nothing is a broken credential, and
  # the fallback below hides it: the claim succeeds, and the operator meets the
  # problem later as an ownership refusal that could equally mean a live peer.
  # Say it here, where the cause is still known.
  #
  # Deliberately NOT deduplicated. Every caller resolves the token inside a
  # command substitution, so a once-per-process flag set here would live in a
  # subshell and be discarded; the honest options are a repeated line or
  # silence, and silence is the defect being fixed. A missing file stays quiet:
  # it is the ordinary case for a fresh session, not a broken credential.
  local unusable_path
  unusable_path="$(_persisted_session_token_path)"
  if [[ -n "$unusable_path" ]]; then
    printf 'worktree-claim: %s exists but is unreadable or holds no token; using a throwaway token for this invocation, so ownership of an already-claimed slot cannot be proven from here. Repair or remove that file, or export %s / HSTACK_CLAIM_TOKEN.\n' \
      "$unusable_path" "$claim_token_env_var_name" >&2
  fi
  if command -v uuidgen >/dev/null 2>&1; then
    uuidgen
  else
    echo "$$-$(date +%s)-$RANDOM-$RANDOM"
  fi
}

# Capture a read without letting successful stderr become data: stdout lands in the variable named by $1,
# stderr in the variable named by $2, and the command's exit status is returned. Caller variable names must
# not start with _wc_capture_. On failure the diagnostic includes stdout too, preserving command error
# details. On success the command's warnings are forwarded to stderr: they are not data, and not dropped.
_worktree_capture() {
  local _wc_capture_value_var="$1" _wc_capture_diag_var="$2" _wc_capture_file
  local _wc_capture_value="" _wc_capture_diag="" _wc_capture_rc=0
  shift 2
  printf -v "$_wc_capture_value_var" '%s' ""
  if ! _wc_capture_file="$(mktemp "${TMPDIR:-/tmp}/hstack-wt-capture.XXXXXX")"; then
    _wc_capture_diag="mktemp failed creating worktree read stderr file under ${TMPDIR:-/tmp}"
    printf -v "$_wc_capture_diag_var" '%s' "$_wc_capture_diag"
    printf '%s\n' "worktree-claim: $_wc_capture_diag" >&2
    return 125
  fi
  _wc_capture_value="$("$@" 2>"$_wc_capture_file")" || _wc_capture_rc=$?
  _worktree_capture_collect
  if [[ "$_wc_capture_rc" -eq 0 && -n "$_wc_capture_diag" ]]; then printf '%s\n' "$_wc_capture_diag" >&2; fi
  printf -v "$_wc_capture_value_var" '%s' "$_wc_capture_value"
  printf -v "$_wc_capture_diag_var" '%s' "$_wc_capture_diag"
  return "$_wc_capture_rc"
}

# Read, then remove, the stderr file of the read _worktree_capture just ran. Sets that CALLER's locals
# (_wc_capture_diag, _wc_capture_rc): bash scopes locals dynamically. A file that cannot be read or removed
# fails the read (125) and is named in the diagnostic, never skipped.
_worktree_capture_collect() {
  if ! _wc_capture_diag="$(< "$_wc_capture_file")"; then
    _wc_capture_diag="cannot read worktree stderr file '$_wc_capture_file'"
    _wc_capture_rc=125
  fi
  if [[ "$_wc_capture_rc" -ne 0 && -n "$_wc_capture_value" ]]; then
    _wc_capture_diag="${_wc_capture_value}${_wc_capture_diag:+$'\n'$_wc_capture_diag}"
  fi
  if ! rm -f -- "$_wc_capture_file"; then
    _wc_capture_diag+="${_wc_capture_diag:+$'\n'}cannot remove worktree read stderr file '$_wc_capture_file'"
    _wc_capture_rc=125
  fi
}

# Run a command with at most 4096 open files allowed to it, or the caller's own limit when that is lower. For lsof: it
# closes every descriptor up to the limit before it starts, and a CI box allows 1,048,576, so each call took 1.18 s
# there against 0.07 s (run 51739497226). The subshell body keeps the limit from everything else the claim runs.
_wc_few_files() (
  own="$(ulimit -Sn)"
  if [[ "$own" == unlimited || "$own" -gt 4096 ]]; then ulimit -Sn 4096; fi
  "$@"
)

# The process number a claim records as the holder of its slot: the caller, or 0, the readers' "no caller pid", when
# that caller has already ended. A process whose parent ended is handed to process 1, which never holds a slot: a
# recorded 1 kept the slot for ever and left every clean-up sweep that met it INCOMPLETE.
_claim_holder_pid() {
  local pid="${HSTACK_WORKTREE_MUTATION_CALLER_PID:-${PPID:-0}}"
  [[ "$pid" != 1 ]] || pid=0
  echo "$pid"
}

# Record the caller of a heartbeat as the holder of the slot at $1. A caller that has already ended names nobody, so a
# recorded holder stays recorded unless it is proven gone: one whose probe fails (status 2, with its cause as a
# warning) may still run. A marker with no process number above 1 names no holder.
_claim_refresh_holder() {
  local file="$1/.hstack-claim-pid" pid recorded alive=0
  pid="$(_claim_holder_pid)"
  if [[ "$pid" == 0 && -f "$file" ]]; then
    if ! recorded="$(tr -d '[:space:]' < "$file")"; then
      echo "ERROR: cannot read GC holder marker at $file" >&2
      return 1
    fi
    if [[ "$recorded" =~ ^[0-9]+$ && "$recorded" -gt 1 ]]; then
      _pid_alive_with_start "$recorded" "" || alive=$?
      if [[ "$alive" -ne 1 ]]; then return 0; fi
    fi
  fi
  if ! echo "$pid" > "$file"; then
    echo "ERROR: failed to refresh GC holder marker at $file" >&2
    return 1
  fi
}

# The marker files a claim writes into every slot (worktree-claim-prepare.sh, _claim_stamp_session).
# src/hstack/claim_marker_exclude.py CLAIM_MARKER_FILES mirrors this list for `hstack sync` (hstack#6564); a test pins it.
_CLAIM_MARKER_FILES=".hstack-session-token .hstack-claim-pid"

# hstack#6441: list the claim markers in the repository's SHARED exclude file (info/exclude under the git common
# dir), which covers every linked worktree. A consumer's .gitignore is its own and does not name them, so
# `git add -A` committed the session token, a claim credential. Appends only the missing lines. A failure warns,
# naming the file, and returns 0: the claim must not fail over it. An inspection that cannot read the file (grep
# status above 1, a failing `tail`) is a failure too, never an absent pattern or a terminating newline.
_claim_exclude_warn() {
  echo "WARNING: worktree-claim: cannot $1 '$2'; claim markers (${_CLAIM_MARKER_FILES}) may be staged by 'git add -A', the session token included (hstack#6441)." >&2
}

# Prints the markers missing from $1 (one per line); returns the grep status when $1 cannot be read.
_claim_exclude_missing() {
  local exclude="$1" marker rc
  for marker in $_CLAIM_MARKER_FILES; do
    [[ -f "$exclude" ]] || { printf '%s\n' "$marker"; continue; }
    rc=0
    grep -qxF -- "$marker" "$exclude" || rc=$?
    case "$rc" in
      0) ;;
      1) printf '%s\n' "$marker" ;;
      *) return "$rc" ;;
    esac
  done
}

_claim_exclude_markers() {
  local wt="$1" common exclude missing last sep=""
  if ! common="$(git -C "$wt" rev-parse --git-common-dir)" || [[ -z "$common" ]]; then
    echo "WARNING: worktree-claim: cannot resolve the git common dir of '${wt}'; claim markers (${_CLAIM_MARKER_FILES}) are not excluded and 'git add -A' would commit them (hstack#6441)." >&2
    return 0
  fi
  [[ "$common" == /* ]] || common="$wt/$common"
  exclude="$common/info/exclude"
  missing="$(_claim_exclude_missing "$exclude")" || { _claim_exclude_warn "inspect with grep (exit $?)" "$exclude"; return 0; }
  [[ -n "$missing" ]] || return 0
  missing+=$'\n'
  # A last line without its newline would otherwise swallow the first appended pattern.
  if [[ -s "$exclude" ]]; then
    last="$(tail -c 1 "$exclude")" || { _claim_exclude_warn "read the last byte with tail (exit $?) from" "$exclude"; return 0; }
    [[ -z "$last" ]] || sep=$'\n'
  fi
  if ! { mkdir -p "$common/info" && printf '%s%s' "$sep" "$missing" >> "$exclude"; }; then
    echo "WARNING: worktree-claim: cannot add the claim markers (${_CLAIM_MARKER_FILES}) to '${exclude}'; 'git add -A' in this slot would commit them, the session token included (hstack#6441)." >&2
  fi
  return 0
}
