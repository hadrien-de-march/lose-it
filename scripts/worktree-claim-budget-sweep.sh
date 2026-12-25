# shellcheck shell=bash
# worktree-claim: the ONE sweep shared by the claims that are over their disk budget. Sourced by worktree-claim-budget.sh; not
# executable on its own.
#
# Measured in a consumer repository on 2026-12-23, 21:12 to 00:10 Paris, at load ~500 on 16 cores: eight claims over budget
# each ran the whole auto-safe sweep of the same 120 to 220 folders, at the same time. One took about three hours, freed
# three folders and was then refused. The sweeps were part of the load they waited on, and none said what it was doing.
#
#  * ONE sweep per pool root. It runs in a process of its own, started through worktree_clean_flight.py, whose kernel
#    lock lets one start at a time. A claim that finds one running waits for its result, and one that finds a result
#    of at most CLAIM_BUDGET_SWEEP_FRESH_SECONDS uses it. Neither sweeps again.
#  * A sweep that died leaves its record (pid and start time). The next claim takes over once no process has both, never
#    because the record is old. A process whose start time cannot be read is taken as alive.
#  * CLAIM_BUDGET_SWEEP_LIMIT bounds what the CLAIM waits, not the sweep: at the limit the claim checks its budget and
#    refuses, and the sweep goes on for the next claim. So the limit never meets a removal, and a pool that takes an hour
#    to survey is surveyed to its end instead of being started again from its first folder by every claim.
#  * WHICH folder may go is decided by ``clean --auto-safe`` alone, as before, restricted to the pool root.
#  * A claim inside a caller's mutex transaction cannot wait for a sweep that needs that mutex: it uses a fresh result,
#    or sweeps in its own process under the mutex it holds, and the limit then stops that sweep between two folders.
#
# State, per pool root, in ${LOCK_PREFIX}-budget-sweep-<checksum of the root>/, private to this user:
#   flight     the kernel lock's file          progress   "<surveyed> <folders> <released> <freed KiB>"
#   sweeper    the sweep's pid, start time     result     end (epoch), status, summary
#   sweep.log  the output of the latest sweeps, a line per folder; emptied by _claim_budget_begin_log

# UNVALIDATED: ten minutes. A folder becomes reapable after hours without a heartbeat and the measure is hourly, so a
# second survey this soon finds what the first one found; a release meanwhile is credited by the check itself.
CLAIM_BUDGET_SWEEP_FRESH_SECONDS=600
# UNVALIDATED: 240 s, long enough for a sweep on a quiet host, short enough that a refused agent hears it in minutes.
claim_budget_sweep_limit_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_BUDGET_SWEEP_LIMIT_SECONDS"
CLAIM_BUDGET_SWEEP_LIMIT="${!claim_budget_sweep_limit_env_var_name:-${HSTACK_WORKTREE_BUDGET_SWEEP_LIMIT_SECONDS:-240}}"
CLAIM_BUDGET_SWEEP_SAY_EVERY=30
# worktree_clean_flight.ALREADY_RUNNING_RC: another sweep of this pool root holds the flight.
CLAIM_BUDGET_SWEEP_RUNNING_RC=8
# How long a claim that lost the start waits for the winner's record before it tries again: on a loaded host the
# winner takes a while to load.
CLAIM_BUDGET_SWEEP_RETRY_SECONDS=15
CLAIM_SWEEP_DIR="" CLAIM_SWEEP_PID="" CLAIM_SWEEP_LAUNCHED="" CLAIM_SWEEP_RETRY_AT=0 CLAIM_SWEEP_SAID=""
CLAIM_SWEEP_REAPED=""  # how the refusal names the reap: "after reaping", or that it is not finished

_claim_budget_check_sweep_limit() {
  [[ ! "$CLAIM_BUDGET_SWEEP_LIMIT" =~ ^[1-9][0-9]{0,5}$ ]] || return 0
  echo "ERROR: worktree-claim: ${claim_budget_sweep_limit_env_var_name} (or HSTACK_WORKTREE_BUDGET_SWEEP_LIMIT_SECONDS) must be a whole number of seconds from 1 to 999999; got '${CLAIM_BUDGET_SWEEP_LIMIT}'. Nothing was claimed." >&2
  return 1
}

# Set CLAIM_SWEEP_DIR, making it. Returns 1, said on stderr, when it is not a directory of this user's own.
_claim_budget_sweep_dir() {
  local key
  key="$(printf '%s' "${WORKTREE_ROOT%/}" | cksum)" || return 1
  CLAIM_SWEEP_DIR="${LOCK_PREFIX}-budget-sweep-${key%% *}"
  (umask 077 && mkdir -p -- "$CLAIM_SWEEP_DIR") || return 1  # -p: several claims may make it at once
  [[ -L "$CLAIM_SWEEP_DIR" || ! -O "$CLAIM_SWEEP_DIR" ]] || return 0
  echo "ERROR: worktree-claim: '${CLAIM_SWEEP_DIR}', where claims share a sweep of ${WORKTREE_ROOT}, is a link or another user's directory; no sweep is started." >&2
  return 1
}

# ``_claim_budget_write <file> <line>...``: replace a state file whole, so a reader never sees half of one.
_claim_budget_write() {
  local file="${CLAIM_SWEEP_DIR}/$1"
  printf '%s\n' "${@:2}" > "${file}.$$" && mv -f -- "${file}.$$" "$file"
}

_claim_budget_start_time() {
  LC_ALL=C TZ=UTC ps -o lstart= -p "$1"
}

# 0 when the recorded sweep is running, its pid in CLAIM_SWEEP_PID. The record is this user's, so a pid this user cannot
# signal is another process. A record removed between the test and the read is a sweep that just ended.
_claim_budget_sweeper() {
  local pid="" start="" now=""
  CLAIM_SWEEP_PID=""
  [[ -f "${CLAIM_SWEEP_DIR}/sweeper" ]] || return 1
  { IFS= read -r pid && IFS= read -r start; } 2>/dev/null < "${CLAIM_SWEEP_DIR}/sweeper" || return 1
  [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  now="$(_claim_budget_start_time "$pid")" || now=""
  [[ -z "$now" || -z "$start" || "$now" == "$start" ]] || return 1
  CLAIM_SWEEP_PID="$pid"
}

# 0 when a sweep that ended with status $1 surveyed every folder: a copy that failed or a size that could not be read is
# reported at the end, any other failure stops the sweep where it is.
_claim_budget_complete_status() {
  case "$1" in
    0 | "$CLEAN_PRESERVE_FAILED_RC" | "$CLEAN_SIZE_UNMEASURED_RC") return 0 ;;
    *) return 1 ;;
  esac
}

# 0 when a complete sweep of this pool root ended recently enough to use, told in CLAIM_SWEEP_SAID. A time ahead of the clock is
# no proof of freshness.
_claim_budget_fresh_result() {
  local ended="" status="" summary="" age
  [[ -f "${CLAIM_SWEEP_DIR}/result" ]] || return 1
  { IFS= read -r ended && IFS= read -r status && IFS= read -r summary; } < "${CLAIM_SWEEP_DIR}/result" || return 1
  [[ "$ended" =~ ^[1-9][0-9]{0,11}$ ]] || return 1
  _claim_budget_complete_status "$status" || return 1  # an earlier version recorded partial surveys too
  age=$(($(date +%s) - ended))
  ((age >= 0 && age <= CLAIM_BUDGET_SWEEP_FRESH_SECONDS)) || return 1
  CLAIM_SWEEP_SAID="the shared sweep of that pool ended ${age} s ago with status ${status} (${summary}; log ${CLAIM_SWEEP_DIR}/sweep.log)"
}

# How far the running sweep is, as text. The file goes when a sweep ends, so its figures are never read as the next one's.
_claim_budget_progress() {
  local surveyed="" folders="" released="" freed_kib=""
  [[ ! -f "${CLAIM_SWEEP_DIR}/progress" ]] \
    || read -r surveyed folders released freed_kib 2>/dev/null < "${CLAIM_SWEEP_DIR}/progress" || freed_kib=""
  if [[ ! "$freed_kib" =~ ^[0-9]+$ ]]; then
    printf 'no folder surveyed yet'
    return 0
  fi
  printf '%s of %s folders surveyed, %s released, %s MiB freed' "$surveyed" "$folders" "$released" "$((freed_kib / 1024))"
}

# The number of claimed folders under this pool root. No process per folder: a host holds hundreds.
_claim_budget_count_folders() {
  local lock_dir path count=0
  for lock_dir in "${LOCK_PREFIX}"-*.lock; do
    path=""
    [[ -f "$lock_dir/worktree_path" ]] || continue
    IFS= read -r path < "$lock_dir/worktree_path" || [[ -n "$path" ]] || continue
    [[ "$path" != "${WORKTREE_ROOT%/}/"* ]] || count=$((count + 1))
  done
  printf '%s\n' "$count"
}

# Start this sweep's part of the log. The part before it stays while it is recent: a claim whose sweep failed has just
# named this file, and another claim's worker may start before anyone reads it. A log nobody wrote to for longer than a
# result is fresh is emptied, so it holds the sweeps of one busy stretch, not of every day.
_claim_budget_begin_log() {
  local log="${CLAIM_SWEEP_DIR}/sweep.log"
  if [[ -f "$log" && -n "$(find "$log" -mmin "+$((CLAIM_BUDGET_SWEEP_FRESH_SECONDS / 60))")" ]]; then
    : > "$log" || return 1
  fi
  printf '== sweep of %s by pid %s, started %s\n' "$WORKTREE_ROOT" "$$" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" >> "$log"
}

# ``clean`` as a command: ``--budget-sweep=<pool root>`` is the internal form a claim starts, without the merged-PR step,
# which spans every pool and asks GitHub (worktree-claim-merged.sh).
cmd_clean_command() {
  if [[ "${1:-}" != --budget-sweep=* ]]; then
    CLEAN_RUNS_MERGED_STEP=1
    cmd_clean "$@"
    return
  fi
  if [[ "$#" -ne 1 || "${1#*=}" != "$WORKTREE_ROOT" ]]; then
    echo "ERROR: clean: --budget-sweep is the internal sweep of a claim over its disk budget: it was started for '${1#*=}' and this repository's pool root is '${WORKTREE_ROOT}'; nothing was surveyed." >&2
    return 1
  fi
  _claim_budget_sweep_dir || return 1
  # Read under the flight: two claims can both see no result, and the later worker start once the earlier one is done.
  ! _claim_budget_fresh_result || return 0
  _claim_budget_sweeper || _claim_budget_begin_log || return 1
  _claim_budget_run_sweep
}

# Sweep this pool root in this process, recorded for the claims that wait. Only a survey that reached the last folder
# leaves a result: one that the transaction's limit or a failed locked step stopped would keep the next claim from
# sweeping the rest.
_claim_budget_run_sweep() {
  local rc=0 start="" CLEAN_OWN_ROOT="$WORKTREE_ROOT" CLEAN_PROGRESS_FILE="${CLAIM_SWEEP_DIR}/progress" CLEAN_SLOTS_TOTAL
  if _claim_budget_sweeper; then
    echo "worktree-claim: the sweep of ${WORKTREE_ROOT} by pid ${CLAIM_SWEEP_PID} is still running; no second one is started." >&2
    return "$CLAIM_BUDGET_SWEEP_RUNNING_RC"
  fi
  start="$(_claim_budget_start_time "$$")" || start=""
  _claim_budget_write sweeper "$$" "$start" || return 1
  CLEAN_SLOTS_TOTAL="$(_claim_budget_count_folders)"
  _claim_budget_write progress "0 ${CLEAN_SLOTS_TOTAL} 0 0" || return 1
  cmd_clean --auto-safe || rc=$?
  CLAIM_SWEEP_SAID="$(_claim_budget_progress)"
  if _claim_budget_complete_status "$rc" \
     && [[ -z "${CLEAN_DEADLINE_EPOCH:-}" || "$(date +%s)" -lt "$CLEAN_DEADLINE_EPOCH" ]]; then
    _claim_budget_write result "$(date +%s)" "$rc" "$CLAIM_SWEEP_SAID" || return 1
  fi
  rm -f -- "${CLAIM_SWEEP_DIR}/progress" "${CLAIM_SWEEP_DIR}/sweeper"  # the result is written first: a waiter sees it
  return "$rc"
}

# Start the sweep in a session of its own: it outlives this claim, and writes nothing to the stdout the claim's caller
# evals. It runs from the main checkout: the caller's folder may be a slot, removed while the sweep goes on.
_claim_budget_launch_sweep() {
  local entry="$_wc_entry" from="$REPO"
  [[ "$entry" == /* ]] || entry="${PWD}/${entry}"
  [[ "$WORKTREE_ROOT" == /* ]] || from=.  # a relative pool root means something only from here
  (cd -- "$from" && exec python3 "$_wc_dir/worktree_clean_flight.py" --new-session "${CLAIM_SWEEP_DIR}/flight" \
    "$BASH" "$entry" clean "--budget-sweep=${WORKTREE_ROOT}") </dev/null >> "${CLAIM_SWEEP_DIR}/sweep.log" 2>&1 &
  CLAIM_SWEEP_LAUNCHED=$!
}

# One look while waiting: 0 while a sweep runs or was just started; 1 when the one this claim started ended with no
# result, told in CLAIM_SWEEP_SAID.
_claim_budget_keep_sweep() {
  local rc=0
  if [[ -n "$CLAIM_SWEEP_LAUNCHED" ]]; then
    ! kill -0 "$CLAIM_SWEEP_LAUNCHED" 2>/dev/null || return 0
    wait "$CLAIM_SWEEP_LAUNCHED" || rc=$?
    CLAIM_SWEEP_LAUNCHED=""
    ! _claim_budget_fresh_result || return 0
    if [[ "$rc" -ne "$CLAIM_BUDGET_SWEEP_RUNNING_RC" ]]; then
      CLAIM_SWEEP_REAPED="before the end of the reap of"
      CLAIM_SWEEP_SAID="the sweep this claim started ended with status ${rc} and no result (log ${CLAIM_SWEEP_DIR}/sweep.log)"
      return 1
    fi
    CLAIM_SWEEP_RETRY_AT=$((SECONDS + CLAIM_BUDGET_SWEEP_RETRY_SECONDS))
  fi
  ! _claim_budget_sweeper || return 0
  [[ "$SECONDS" -lt "$CLAIM_SWEEP_RETRY_AT" ]] || _claim_budget_launch_sweep
}

# Wait for the shared sweep's result, at most CLAIM_BUDGET_SWEEP_LIMIT seconds; CLAIM_SWEEP_SAID says how it ended.
_claim_budget_await_sweep() {
  local began="$SECONDS" said="$SECONDS" waited=0
  while ! _claim_budget_fresh_result; do
    waited=$((SECONDS - began))
    if [[ "$waited" -ge "$CLAIM_BUDGET_SWEEP_LIMIT" ]]; then
      CLAIM_SWEEP_REAPED="before the end of the reap of"
      CLAIM_SWEEP_SAID="the shared sweep of that pool did not end within the ${CLAIM_BUDGET_SWEEP_LIMIT} s a claim waits (${claim_budget_sweep_limit_env_var_name}): $(_claim_budget_progress). It goes on without this claim (pid ${CLAIM_SWEEP_PID:-${CLAIM_SWEEP_LAUNCHED:-unknown}}, log ${CLAIM_SWEEP_DIR}/sweep.log) and the next claim uses its result"
      return 0
    fi
    _claim_budget_keep_sweep || return 0
    if [[ $((SECONDS - said)) -ge "$CLAIM_BUDGET_SWEEP_SAY_EVERY" ]]; then
      said="$SECONDS"
      echo "worktree-claim: still sweeping: $(_claim_budget_progress); waited ${waited} s of at most ${CLAIM_BUDGET_SWEEP_LIMIT} s." >&2
    fi
    sleep 1
  done
}

# Get this pool root swept once, by this claim or by another one, within the limit. Never fails the claim: the budget
# check that follows decides, and CLAIM_SWEEP_SAID says what happened.
_claim_budget_share_sweep() {
  _claim_budget_sweep_dir || { CLAIM_SWEEP_REAPED="without a reap of" CLAIM_SWEEP_SAID="no sweep was started (the cause is above)"; return 0; }
  if _claim_budget_fresh_result; then
    echo "worktree-claim: ${CLAIM_SWEEP_SAID}; it is not swept again within ${CLAIM_BUDGET_SWEEP_FRESH_SECONDS} s." >&2
  elif [[ -n "${HSTACK_WORKTREE_MUTATION_FD+x}" ]]; then
    _claim_budget_sweep_in_transaction
  else
    local how
    how="starting the sweep of its $(_claim_budget_count_folders) folders"
    ! _claim_budget_sweeper || how="a sweep is already running (pid ${CLAIM_SWEEP_PID}, $(_claim_budget_progress))"
    echo "worktree-claim: ${how}; waiting at most ${CLAIM_BUDGET_SWEEP_LIMIT} s (log ${CLAIM_SWEEP_DIR}/sweep.log)." >&2
    _claim_budget_await_sweep
    echo "worktree-claim: ${CLAIM_SWEEP_SAID}." >&2
  fi
  return 0
}

# Inside a caller's transaction: this claim holds the mutex a separate sweep would need at every folder.
_claim_budget_sweep_in_transaction() {
  local rc=0
  if _claim_budget_sweeper; then
    CLAIM_SWEEP_REAPED="before the end of the reap of"
    CLAIM_SWEEP_SAID="a sweep of that pool is running (pid ${CLAIM_SWEEP_PID}, $(_claim_budget_progress)) and needs the mutex this claim's caller holds, so it was not waited for"
    return 0
  fi
  echo "worktree-claim: sweeping its $(_claim_budget_count_folders) folders under the mutex its caller holds, at most ${CLAIM_BUDGET_SWEEP_LIMIT} s." >&2
  CLEAN_DEADLINE_EPOCH=$(($(date +%s) + CLAIM_BUDGET_SWEEP_LIMIT))
  _claim_budget_run_sweep >&2 || rc=$?
  CLEAN_DEADLINE_EPOCH=""
  CLAIM_SWEEP_SAID="its own sweep, inside its caller's transaction, ended with status ${rc} (${CLAIM_SWEEP_SAID})"
}

# The claim is refused whatever a sweep frees: have one run for the next measure, without waiting for it.
_claim_budget_start_sweep_unwaited() {
  CLAIM_SWEEP_SAID="no sweep was started"
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" ]] || return 0
  _claim_budget_sweep_dir || return 0
  ! _claim_budget_fresh_result || return 0
  if _claim_budget_sweeper; then
    CLAIM_SWEEP_SAID="a sweep of its idle slots is running (pid ${CLAIM_SWEEP_PID}, $(_claim_budget_progress))"
    return 0
  fi
  _claim_budget_launch_sweep
  CLAIM_SWEEP_SAID="a sweep of its idle slots was started in the background (log ${CLAIM_SWEEP_DIR}/sweep.log)"
}
