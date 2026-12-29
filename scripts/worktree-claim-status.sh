#!/usr/bin/env bash
# worktree-claim helpers: operational subcommands (list/status/prune/...).
#
# Sourced by ``worktree-claim.sh``; not intended for standalone execution.
# This file holds the subcommands the operator drives directly EXCEPT
# ``claim`` (which lives in the main script alongside the dispatcher), the
# incident sidecar UX (``incidents``, ``sidecar-migrate-stale`` — defined in
# worktree-claim-sidecar.sh) and ``clean`` / ``release`` / ``sweep-orphans``
# (worktree-claim-clean.sh / -release.sh / -sweep.sh, split out for the
# size cap, #1489). Globals read: REPO, WORKTREE_ROOT,
# LOCK_PREFIX, POOL_SIZE (empty = no per-name cap), plus helpers from the locks/classify/sidecar
# layers.















cmd_list() {
  local filter="${1:-}"
  local -a agents_to_list=()
  local __r__list_resolve_agents=''
  _list_resolve_agents
  [[ -z "$__r__list_resolve_agents" ]] || return "$__r__list_resolve_agents"

  printf "%-20s %-10s %-40s %s\n" "SLOT" "STATUS" "PATH" "HEARTBEAT"
  local -a orphan_warnings=()
  if [[ -n "$POOL_SIZE" ]]; then
    for i in $(seq 0 $((POOL_SIZE - 1))); do
      for agent in "${agents_to_list[@]}"; do
        _list_slot_row
      done
    done
  else
    _list_uncapped_rows
  fi
  if [[ "${#orphan_warnings[@]}" -gt 0 ]]; then
    echo >&2
    echo "Unlocked slot paths needing attention:" >&2
    local w
    for w in "${orphan_warnings[@]}"; do
      echo "$w" >&2
    done
  fi
}

# With no per-name cap (the default) there is no fixed range to walk: report the slots each agent actually holds,
# or a single free row for an agent that holds none. Split out of cmd_list, called in place.
_list_uncapped_rows() {
  local indices idx
  for agent in "${agents_to_list[@]}"; do
    indices="$(_agent_slot_indices "$agent")" || return 1
    [[ -n "$indices" ]] || indices=0
    while IFS= read -r idx; do
      i="$idx"
      _list_slot_row
    done <<< "$indices"
  done
  return 0
}

# The agents cmd_list reports: the filter if given, else the configured roster (refused when empty)
# Split out of cmd_list for the size cap (#1489) and called in place, so it runs in cmd_list's scope.
_list_resolve_agents() {
  if [[ -n "$filter" ]]; then
    agents_to_list=("$filter")
  else
    while IFS= read -r agent; do
      [[ -n "$agent" ]] || continue
      agents_to_list+=("$agent")
    done < <(_known_agents)
    if [[ "${#agents_to_list[@]}" -eq 0 ]]; then
      echo "ERROR: no agent roster configured. Set HSTACK_WORKTREE_AGENTS or populate agents in .hstack.yaml." >&2
      { __r__list_resolve_agents=1; return 0; }
    fi
  fi
  return 0
}


# Print one slot's row for cmd_list (free, orphaned, blocked or held) and note an unlocked path needing
# attention
# Split out of cmd_list for the size cap (#1489) and called in place, so it runs in cmd_list's scope (one
# iteration of its loop).
_list_slot_row() {
  local sname
  sname=$(_slot_name "$agent" "$i")
  local ld
  ld=$(_lock_dir "$sname")
  if [[ ! -d "$ld" ]]; then
    # "Free" lock but detect an orphaned worktree on disk at the
    # expected slot path (hstack#185 — slot appeared free while
    # ``git worktree list --porcelain`` showed the path still
    # existed on a non-home branch). The next claim attempt will
    # auto-quarantine or auto-repair, but surface the mismatch
    # here so operators see it without cross-checking git.
    local slot_wt_path="${WORKTREE_ROOT}/${sname}"
    if [[ -f "$slot_wt_path/.git" ]]; then
      printf "%-20s %-10s %-40s %s\n" "$sname" "ORPHAN" "$slot_wt_path" "-"
      orphan_warnings+=("  - $sname: no lock but worktree exists at '$slot_wt_path' — next claim will auto-repair or auto-quarantine (hstack#185)")
    elif [[ -e "$slot_wt_path" ]]; then
      printf "%-20s %-10s %-40s %s\n" "$sname" "BLOCKED" "$slot_wt_path" "-"
      orphan_warnings+=("  - $sname: slot path '$slot_wt_path' exists but is not a linked worktree — next claim will fail until you remove or rename it")
    else
      printf "%-20s %-10s %-40s %s\n" "$sname" "free" "-" "-"
    fi
  else
    _list_held_slot_row
  fi
  return 0
}

# Print the row of a slot whose lock is held: in-use, STALE, QUARANTINE or MINE, with its worktree and
# heartbeat age
# Split out of _list_slot_row for the size cap (#1489) and called in place, so it runs in _list_slot_row's
# scope.
_list_held_slot_row() {
  local status="in-use"
  _is_stale "$sname" && status="STALE"
  # Quarantined slots carry a ``fail_reason`` breadcrumb left
  # by a prior failed claim. Surface that distinctly so the
  # operator does not confuse a quarantined slot with an
  # actively held one (remediation differs).
  if [[ -f "$ld/fail_reason" ]]; then
    status="QUARANTINE"
  fi
  local tok
  tok=$(cat "$ld/token" 2>/dev/null || echo "?")
  if [[ "$status" != "QUARANTINE" && "$tok" == "$(_session_token)" ]]; then
    status="MINE"
  fi
  local hb_age="-"
  if [[ -f "$ld/heartbeat" ]]; then
    hb_age="$(( ($(date +%s) - $(stat -f%m "$ld/heartbeat" 2>/dev/null || stat -c%Y "$ld/heartbeat" 2>/dev/null || echo 0)) / 60 ))m"
  fi
  local wt
  wt=$(cat "$ld/worktree_path" 2>/dev/null || echo "?")
  printf "%-20s %-10s %-40s %s\n" "$sname" "$status" "$wt" "$hb_age"
  return 0
}


cmd_touch_heartbeat() {
  local slot="${1:?usage: touch-heartbeat <slot>}"
  local ld
  ld="$(_lock_dir "$slot")"
  if [[ ! -d "$ld" ]]; then
    echo "ERROR: no lock found for slot '$slot'" >&2
    return 1
  fi

  local tok
  tok="$(cat "$ld/token" 2>/dev/null || echo "")"
  if [[ -z "$tok" ]]; then
    echo "ERROR: lock for slot '$slot' has no token" >&2
    return 1
  fi
  if [[ "$tok" != "$(_session_token)" ]]; then
    echo "ERROR: $(_session_token_mismatch_reason "$slot")" >&2
    return 1
  fi

  _touch_heartbeat "$slot"
  local wt_path
  wt_path="$(cat "$ld/worktree_path" 2>/dev/null || echo "")"
  if [[ -n "$wt_path" && -d "$wt_path" ]]; then
    # ``touch-heartbeat`` is invoked by the long-lived claim holder; keep the
    # GC holder marker aligned with that parent PID instead of the short-lived
    # original claim subprocess. A failed write MUST surface — hiding it would
    # leave the marker on the dead starter PID while the caller believes the
    # claim was refreshed, letting ``hstack worktree gc --commit`` reclaim the
    # live slot as DEAD_CLAIM (hstack#1040).
    _claim_refresh_holder "$wt_path" || return 1
  fi
}

cmd_prune() {
  local filter="${1:-}"
  local pruned=0
  local had_failure=0
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    _maintenance_one_slot prune || break
  done
  echo "Pruned $pruned stale locks."
  if [[ "$had_failure" -ne 0 ]]; then
    return 1
  fi
}

# Prune one lock dir of cmd_prune's slot loop: a stale slot's lock is dropped once its worktree is safe to
# reclaim
# Split out of cmd_prune for the size cap (#1489) and called in place, so it runs in cmd_prune's scope (one
# iteration of its loop).
_prune_one_slot() {
  [[ -d "$slot_dir" ]] || return 0
  local sname
  sname="$(_slot_from_lock_dir "$slot_dir")"
  [[ -n "$filter" && "$sname" != "$filter"* ]] && return 0
  if _is_stale "$sname"; then
    local wt_path
    local prune_wt_read_err=0
    wt_path="$(_read_slot_worktree_path_loud "$slot_dir" "prune slot '$sname'")" || prune_wt_read_err=1
    if [[ "$prune_wt_read_err" -ne 0 ]]; then
      _prune_slot_with_lost_metadata
      return 0
    fi
    ! _prune_keeps_git_locked || return 0
    if ! _worktree_lock_is_safe_to_reclaim "$wt_path"; then
      # Work or a process keeps the slot from a plain release: a stale, dead-owner slot is preserved first
      # (#3341).
      _prune_preserve_release
      return 0
    fi
    if _remove_git_worktree_registration "$wt_path" "prune slot '$sname'" \
       && _drop_slot_lock_loud "$slot_dir" "prune slot '$sname'"; then
      pruned=$((pruned + 1))
      echo "Pruned stale lock: $sname"
    else
      had_failure=1
    fi
  fi
  return 0
}

# Keep, and say why, a stale slot whose worktree git holds locked: git refuses to unregister it, so a prune would
# save its work and fail on every run. A lock state git cannot tell keeps it too, as a failure. Runs in
# _prune_one_slot's scope; a checkout that is gone is not asked about.
_prune_keeps_git_locked() {
  local kept
  [[ -d "$wt_path" ]] || return 1
  kept="$(_slot_git_lock_keep_reason "$wt_path")" || return 1
  echo "Kept stale slot $sname: $kept"
  [[ "$kept" != *git-lock-unreadable ]] || had_failure=1
}

# The degraded prune of a stale slot whose worktree_path metadata is gone: global prune plus lock removal
# Split out of _prune_one_slot for the size cap (#1489) and called in place, so it runs in _prune_one_slot's
# scope.
_prune_slot_with_lost_metadata() {
  # Degraded recovery for a stale lock whose metadata is gone:
  # we cannot identify the exact git worktree registration, but
  # prune is already an operator-explicit cleanup command so
  # best-effort global prune + lock removal is the right recovery
  # action. Without this, a corrupt stale lock wedges the slot
  # indefinitely. Failures MUST surface in the exit status (they
  # leave the slot wedged AND make a follow-up ``prune`` run
  # mandatory) — silently swallowing them would hide the problem
  # from automation.
  if _force_release_slot_with_lost_metadata "$slot_dir" "prune slot '$sname'" --require-safe; then
    pruned=$((pruned + 1))
    echo "Pruned stale lock (degraded: worktree_path metadata was lost): $sname"
  else
    had_failure=1
    echo "ERROR: prune slot '$sname' (degraded recovery) failed; slot remains wedged." >&2
  fi
  return 0
}


cmd_reclaim_unused() {
  local filter="${1:-}"
  local reclaimed=0
  local had_failure=0
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    _maintenance_one_slot reclaim-unused || break
  done
  echo "Reclaimed $reclaimed unused locks."
  if [[ "$had_failure" -ne 0 ]]; then
    return 1
  fi
}

# Reclaim one lock dir of cmd_reclaim_unused's loop: an older-than-30s stale slot whose worktree is safe to
# reclaim
# Split out of cmd_reclaim_unused for the size cap (#1489) and called in place, so it runs in
# cmd_reclaim_unused's scope (one iteration of its loop).
_reclaim_unused_slot() {
  [[ -d "$slot_dir" ]] || return 0
  local sname
  sname="$(_slot_from_lock_dir "$slot_dir")"
  [[ -n "$filter" && "$sname" != "$filter"* ]] && return 0
  local dir_age
  dir_age="$(_lock_dir_age_seconds "$slot_dir")"
  if [[ "$dir_age" -lt 30 ]]; then
    return 0
  fi
  local wt_path
  local reclaim_wt_read_err=0
  wt_path="$(_read_slot_worktree_path_loud "$slot_dir" "reclaim-unused slot '$sname'")" || reclaim_wt_read_err=1
  if [[ "$reclaim_wt_read_err" -ne 0 ]]; then
    _reclaim_slot_with_lost_metadata
    return 0
  fi
  _reclaim_stale_slot
  return 0
}

# Release a stale slot whose worktree is safe to reclaim: unregister the worktree and drop the lock
# Split out of _reclaim_unused_slot for the size cap (#1489) and called in place, so it runs in
# _reclaim_unused_slot's scope.
_reclaim_stale_slot() {
  if ! _is_stale "$sname"; then
    return 0
  fi
  if ! _worktree_lock_is_safe_to_reclaim "$wt_path"; then
    return 0
  fi
  if _remove_git_worktree_registration "$wt_path" "reclaim-unused slot '$sname'"; then
    rm -rf "$slot_dir"
    reclaimed=$((reclaimed + 1))
    echo "Reclaimed unused lock: $sname"
  else
    had_failure=1
  fi
  return 0
}


# The degraded reclaim of a stale slot whose worktree_path metadata is gone
# Split out of _reclaim_unused_slot for the size cap (#1489) and called in place, so it runs in
# _reclaim_unused_slot's scope.
_reclaim_slot_with_lost_metadata() {
  # Same degraded recovery as ``cmd_prune``: reclaim-unused is an
  # operator-explicit cleanup command, so a stale slot with lost
  # metadata should still be recoverable rather than wedging the
  # pool forever. Surface any failure in the exit status — the
  # slot stays wedged otherwise.
  if ! _is_stale "$sname"; then
    return 0
  fi
  if _force_release_slot_with_lost_metadata "$slot_dir" "reclaim-unused slot '$sname'" --require-safe; then
    reclaimed=$((reclaimed + 1))
    echo "Reclaimed unused lock (degraded: worktree_path metadata was lost): $sname"
  else
    had_failure=1
    echo "ERROR: reclaim-unused slot '$sname' (degraded recovery) failed; slot remains wedged." >&2
  fi
  return 0
}


# Name each claim record ``status`` could not read, with the cause: any of them may be the slot of the path $1.
# Returns 1 when there is one, 0 when every record was read.
_status_report_unreadable_slots() {
  local target="$1" unread
  shift
  (($# > 0)) || return 0
  for unread in "$@"; do
    _read_slot_worktree_path_loud "$unread" "status of slot '$(_slot_from_lock_dir "$unread")'" >/dev/null || true
  done
  echo "ERROR: no readable claim record names '$target', and the record(s) above could not be read: one of them may be its slot." >&2
  return 1
}

cmd_status() {
  local target="${1:-$PWD}"
  local -a unreadable=()
  for slot_dir in "${LOCK_PREFIX}"-*.lock; do
    [[ -d "$slot_dir" ]] || continue
    local wt_path=""
    # Quiet here: another slot may still match. A record that is missing belongs to a claim in progress.
    if [[ -e "$slot_dir/worktree_path" ]] && ! _read_lock_field wt_path "$slot_dir/worktree_path" 2>/dev/null; then
      unreadable+=("$slot_dir")
    fi
    if _path_is_in_worktree "$target" "$wt_path"; then
      local sname
      sname="$(_slot_from_lock_dir "$slot_dir")"
      echo "slot: $sname"
      echo "path: $wt_path"
      echo "token: $(cat "$slot_dir/token" 2>/dev/null || echo "?")"
      local hb_age="-"
      if [[ -f "$slot_dir/heartbeat" ]]; then
        hb_age="$(( ($(date +%s) - $(stat -f%m "$slot_dir/heartbeat" 2>/dev/null || stat -c%Y "$slot_dir/heartbeat" 2>/dev/null || echo 0)) / 60 ))m"
      fi
      echo "heartbeat_age: $hb_age"
      _is_stale "$sname" && echo "stale: true" || echo "stale: false"
      return 0
    fi
  done
  _status_report_unreadable_slots "$target" ${unreadable[@]+"${unreadable[@]}"} || return 1
  echo "Not inside a claimed worktree." >&2
  return 1
}
