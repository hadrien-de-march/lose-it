# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# shellcheck source=worktree-claim-ownership.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-ownership.sh"
# shellcheck source=worktree-claim-merged.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-merged.sh"
# shellcheck source=worktree-claim-clean-locked.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-clean-locked.sh"
# shellcheck source=worktree-claim-clean-cursor.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-clean-cursor.sh"
# worktree-claim helpers: the ``clean`` subcommand and its parts. Sourced by
# worktree-claim.sh (split out of worktree-claim-status.sh for the size cap, #1489).

# Where the host-wide worktree mutation mutex is held (hstack#2970).
#
# A top-level ``clean`` holds NO mutex while it surveys: the per-slot probes (``lsof +D``, ``git status
# --ignored``, the recency ``find``s) are slow on a loaded host, and holding the mutex across all of them
# starved every ``claim`` for 56 minutes on 2026-10-13. The survey is therefore only a FILTER. A slot it reads
# as safe-free is handed to ``clean-locked-slot``, a re-execution of this script under the mutex for that one
# slot, which re-reads EVERY safety fact there and removes the slot only if all of them still hold and the lock
# fingerprint (token, paths, heartbeat mtime) is the one the survey saw. The mutex is released when that step
# exits, so claims interleave between slots.
#
# ``CLEAN_PER_SLOT_MUTEX`` is set to 1 by the entry point for that top-level case only, which the cleanup of a claim
# is too (_claim_clean_within_limit). It stays 0 for a ``clean`` inside a caller's transaction and inside
# ``clean-locked-slot`` itself: both decide and remove in-process, under the mutex they already hold.
CLEAN_PER_SLOT_MUTEX=0
# The longest ONE slot's locked step may hold the mutex before it is stopped and the sweep fails, naming the
# slot. UNVALIDATED: 300s -- about four times the 67s per slot measured at load 220 on 2026-10-13.
CLEAN_HOLD_BOUND_SECONDS="${HSTACK_WORKTREE_CLEAN_HOLD_BOUND_SECONDS:-300}"
# Exit status of ``clean --auto-safe`` (and of its locked step) when a stale slot's work could not be preserved
# (a failed copy, or invalid HSTACK_WORKTREE_PRESERVE_* knobs): the slot is kept and the failure reported, after
# the sweep finishes (#3341). A ``claim`` cleaning an exhausted pool
# still retries when that sweep released another slot.
CLEAN_PRESERVE_FAILED_RC=5
# Exit status of a sweep that finished but could not size a slot it released or would release (reported per slot and
# in the `clean freed:` line): the sweep's result is incomplete, and automation must be able to tell (hstack#4316).
CLEAN_SIZE_UNMEASURED_RC=7
# ``clean --low-priority``: the unlocked survey's live-process probes run at this ``nice`` (hstack#3947).
CLEAN_SURVEY_NICE=19

# True for a top-level ``clean``: no mutex context inherited from a caller's transaction.
_clean_surveys_unlocked() {
  [[ "${1:-}" == "clean" ]] || return 1
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]]
}

cmd_clean() {
  local filter="" auto_safe=0 dry_run=0 expected_fingerprint="" survey_nice=""
  local __r__clean_parse_args='' __r__clean_abort=''
  _clean_parse_args "$@"
  [[ -z "$__r__clean_parse_args" ]] || return "$__r__clean_parse_args"
  _clean_check_knobs || return 1

  local inspected=0 released=0 refused=0 preserve_failed=0 freed_kib=0 would_free_kib=0 size_unmeasured=0 size_method=""
  local not_surveyed=0
  _clean_order_slots
  for slot_dir in "${CLEAN_SLOT_DIRS[@]}"; do
    # The cap (--max-seconds) is read only here, between slots: a slot already started is finished.
    _clean_cap_skips_slot && continue
    _clean_point_cursor
    _clean_one_slot
    _clean_note_progress
    # A locked step that broke its bound, was cancelled or crashed ends the sweep: later slots are not touched.
    [[ -z "$__r__clean_abort" ]] || break
  done

  echo "clean summary: inspected=$inspected released=$released refused=$refused auto_safe=$auto_safe dry_run=$dry_run"
  _clean_report_freed
  _clean_report_cap
  # An aborted sweep (a locked step that broke its bound, was cancelled or crashed) does nothing further: no merged-PR
  # removal may follow an indeterminate one.
  [[ -z "$__r__clean_abort" ]] || return "$__r__clean_abort"
  local merged_rc=0
  _clean_free_after_merge || merged_rc=$?
  # A slot whose copy failed (reported, kept) fails the command once the sweep is done (#3348 review).
  [[ "$preserve_failed" -eq 0 ]] || return "$CLEAN_PRESERVE_FAILED_RC"
  [[ "$merged_rc" -eq 0 ]] || return "$merged_rc"
  [[ "$size_unmeasured" -eq 0 ]] || return "$CLEAN_SIZE_UNMEASURED_RC"
  return 0
}

# A claim's budget sweep only (CLEAN_PROGRESS_FILE is set, worktree-claim-budget.sh): record how far the sweep is, for
# the claims that wait on it. Replaced whole, so a reader never sees half a line. Runs in cmd_clean's scope.
_clean_note_progress() {
  [[ -n "${CLEAN_PROGRESS_FILE:-}" ]] || return 0
  printf '%s %s %s %s\n' "$inspected" "${CLEAN_SLOTS_TOTAL:-0}" "$released" "$freed_kib" > "${CLEAN_PROGRESS_FILE}.new" \
    && mv -f -- "${CLEAN_PROGRESS_FILE}.new" "$CLEAN_PROGRESS_FILE" && return 0
  echo "WARNING: clean: cannot write the sweep's progress to '$CLEAN_PROGRESS_FILE'; the sweep goes on." >&2
}

# ``clean-locked-slot <slot> <survey-fingerprint>``: internal to ``clean --auto-safe``, always run under the
# mutex (the entry point takes it for every subcommand but a top-level ``clean``). Re-classifies ONE slot from
# scratch and removes it only if it is still safe-free AND its lock fingerprint is the one the unlocked survey
# read. Prints the slot's report line. Exit 0 released; 3 refused; 4 kept without a refusal (the slot is active
# again, or gone); CLEAN_PRESERVE_FAILED_RC kept because its work could not be preserved (reported).
# It takes exactly those two arguments: publication evidence is never an argument (hstack#5517), because a caller
# of this directly dispatched command is not the survey. See worktree-claim-clean-locked.sh, rule 2.
cmd_clean_locked_slot() {
  if [[ $# -ne 2 || -z "$1" || -z "$2" ]]; then
    echo "ERROR: clean-locked-slot is internal to clean --auto-safe: expected <slot> <survey-fingerprint> and nothing else (publication evidence is never an argument), got $# argument(s); nothing was removed." >&2
    return 1
  fi
  _clean_locked_step_begin
  local filter="" auto_safe=1 dry_run=0 inspected=0 released=0 refused=0 preserve_failed=0
  local freed_kib=0 would_free_kib=0 size_unmeasured=0 size_method=""
  # Never lowered: this step holds the mutex (see _survey_probe).
  local expected_fingerprint="$2" __r__clean_abort='' slot_dir survey_nice=""
  slot_dir="$(_lock_dir "$1")"
  if [[ ! -d "$slot_dir" ]]; then
    echo "slot=$1 class=gone action=keep-lock-gone"
    return 4
  fi
  _clean_one_slot
  [[ "$released" -eq 0 ]] || return 0
  [[ "$preserve_failed" -eq 0 ]] || return "$CLEAN_PRESERVE_FAILED_RC"
  [[ "$refused" -eq 0 ]] || return 3
  return 4
}

# Classify one lock dir for cmd_clean, release it under --auto-safe when it is safe and unchanged, and print
# its report line
# Split out of cmd_clean for the size cap (#1489) and called in place, so it runs in cmd_clean's scope (one
# iteration of its loop).
_clean_one_slot() {
  [[ -d "$slot_dir" ]] || return 0
  local sname
  sname="$(_slot_from_lock_dir "$slot_dir")"
  [[ -n "$filter" && "$sname" != "$filter"* ]] && return 0
  inspected=$((inspected + 1))

  local wt_path classification action wt_path_state initial_fingerprint fingerprint_state
  _clean_read_slot_state
  # A claim's budget reap (worktree-claim-budget.sh) sweeps only its own pool root: never another actor's slot.
  [[ -z "${CLEAN_OWN_ROOT:-}" || "$wt_path" == "${CLEAN_OWN_ROOT%/}/"* ]] || { inspected=$((inspected - 1)); return 0; }
  # Capture the diagnostic BEFORE the action runs — actions may
  # remove the worktree from disk (hstack#196), and a post-action
  # ``_worktree_diagnostic_summary`` would then report ``dirty=?``
  # / ``untracked=?`` instead of the slot's pre-action state.
  local diag_summary
  diag_summary="$(_worktree_diagnostic_summary "$wt_path")"
  action="keep"
  local keep_reason="" locked_line=""
  _clean_mark_changed_since_survey || _clean_classify_slot

  # The locked step's line is the authoritative one: it was decided under the mutex.
  if [[ -n "$locked_line" ]]; then
    printf '%s\n' "$locked_line"
    return 0
  fi
  echo "slot=$sname class=$classification action=$action${keep_reason:+ $keep_reason} stale=$(_is_stale "$sname" && echo true || echo false) fingerprint=$fingerprint_state worktree_path_lookup=$wt_path_state $diag_summary"
  return 0
}

# Locked step only (``expected_fingerprint`` set): the lock is not the one the unlocked survey read -- claimed,
# released and re-claimed, or its heartbeat refreshed since. Nothing the survey concluded speaks for this lock,
# so the slot is kept without classifying it. Returns 1, changing nothing, when the lock is the surveyed one
# (or unreadable, which _clean_classify_slot refuses). Runs in _clean_one_slot's scope.
_clean_mark_changed_since_survey() {
  [[ "$fingerprint_state" == "ok" && -n "$expected_fingerprint" ]] || return 1
  [[ "$initial_fingerprint" != "$expected_fingerprint" ]] || return 1
  classification="changed-since-survey"
  action="keep-lock-changed"
  refused=$((refused + 1))
  return 0
}

# Classify the slot (needs-human-review, populating, active, active-unheartbeated or safe-free) and apply the auto-safe
# release
# Split out of _clean_one_slot for the size cap (#1489) and called in place, so it runs in _clean_one_slot's
# scope.
_clean_classify_slot() {
  if [[ "$fingerprint_state" != "ok" || "$wt_path_state" != "ok" ]]; then
    _clean_needs_review
  elif _slot_populating "$slot_dir"; then
    classification="populating"  # a claim filling the slot outside the mutex (hstack#5683): busy, kept
  elif ! _is_stale "$sname"; then
    _clean_release_if_owner_ended || classification="active"
  elif keep_reason="$(_worktree_slot_activity_keep_reason "$slot_dir" "$wt_path")" \
       && ! _clean_stale_followers_exempt; then
    # A stale heartbeat is not proof of idleness (2026-10-07: a session's
    # clean, detached deploy slot was released mid-day). Any sign of life,
    # or any probe that cannot answer, keeps the slot. The one exemption is a
    # stale read-only follower (tail -f, less, more): see worktree-claim-preserve.sh.
    # A PROVEN-dead owner over a clean, pushed tree is the other exemption (hstack#4316).
    _clean_release_if_owner_ended || classification="active-unheartbeated"
  elif _worktree_lock_is_safe_to_reclaim "$wt_path"; then
    classification="safe-free"
    _clean_release_if_auto_safe
  elif _clean_preserve_then_release; then
    # Idle, but carrying work: saved locally, then released (#3341).
    classification="stale-preserved"
  else
    _clean_needs_review
  fi
  return 0
}

_clean_needs_review() {
  classification="needs-human-review"
  refused=$((refused + 1))
}

# Read the slot's lock fingerprint and recorded worktree path, keeping each read's failure as its state
# Split out of _clean_one_slot for the size cap (#1489) and called in place, so it runs in _clean_one_slot's
# scope.
_clean_read_slot_state() {
  local wt_path_diag
  if initial_fingerprint="$(_lock_fingerprint "$slot_dir")"; then
    fingerprint_state="ok"
  else
    fingerprint_state="error:$initial_fingerprint"
  fi
  if _worktree_capture wt_path wt_path_diag cat "$slot_dir/worktree_path"; then
    wt_path_state="ok"
  else
    wt_path_state="error:$(printf '%s' "$wt_path_diag" | _compact_diag)"
    wt_path=""
  fi
  return 0
}

# Under --auto-safe, release a safe-free slot unless its lock changed or it became active meanwhile (--dry-run
# only reports)
# Split out of _clean_one_slot for the size cap (#1489) and called in place, so it runs in _clean_one_slot's
# scope.
_clean_release_if_auto_safe() {
  local pending_kib=""
  if [[ "$auto_safe" -eq 1 ]]; then
    _clean_measure_before_release
    if [[ "$dry_run" -eq 1 ]]; then
      action="would-release"
    elif [[ "$CLEAN_PER_SLOT_MUTEX" -eq 1 ]]; then
      _clean_release_under_slot_mutex
    else
      _clean_release_in_transaction
    fi
  fi
  _clean_account_freed
  return 0
}

# The release of a slot inside a mutex transaction the caller already holds: re-read the lock and the slot's
# activity, then unregister it. An ``owner-ended`` slot is exempt from the staleness and activity re-reads: its
# own proof (_slot_owner_ended_reap) just ran in this same transaction. Runs in _clean_release_if_auto_safe's scope.
_clean_release_in_transaction() {
  local current_fingerprint
  if ! current_fingerprint="$(_lock_fingerprint "$slot_dir")"; then
    action="keep-lock-fingerprint-error"
    refused=$((refused + 1))
  elif [[ "$initial_fingerprint" != "$current_fingerprint" ]] \
       || { [[ "$classification" != "owner-ended" ]] && ! _is_stale "$sname"; }; then
    action="keep-lock-changed"
    refused=$((refused + 1))
  elif [[ "$classification" != "owner-ended" ]] \
       && keep_reason="$(_worktree_slot_activity_keep_reason "$slot_dir" "$wt_path")"; then
    action="keep-became-active"
    refused=$((refused + 1))
  else
    _clean_release_slot
  fi
}

# A slot a heartbeat or the 24 h activity window still calls active is released anyway when its owner is PROVEN
# dead and its tree is clean and pushed (``_slot_owner_ended_reap``): nothing is lost and the branch stays on the
# remote (hstack#4316). Returns 0 having classified it ``owner-ended`` (and released it under --auto-safe). When
# the owner ended but the tree is kept, the reason ends the slot's keep_reason so the report line says why.
# Runs in _clean_one_slot's scope.
_clean_release_if_owner_ended() {
  if ! _slot_owner_ended_reap "$slot_dir" "$wt_path"; then
    [[ -z "$ENDED_KEEP_REASON" ]] || keep_reason="${keep_reason:+$keep_reason }$ENDED_KEEP_REASON"
    return 1
  fi
  classification="owner-ended"
  _clean_release_if_auto_safe
}

# Size the slot BEFORE it goes, in the unlocked survey only (a walk under the mutex would hold every claim): the
# bytes it OWNS, so an APFS clone is not counted twice (worktree_private_size.py). An unmeasured slot is
# counted and named, never read as 0. Sets pending_kib in _clean_release_if_auto_safe's scope.
_clean_measure_before_release() {
  local out reader_rc=0
  [[ "$CLEAN_PER_SLOT_MUTEX" -eq 1 ]] || return 0
  out="$(python3 "$_wc_dir/worktree_private_size.py" "$wt_path")" || reader_rc=$?
  if [[ "$reader_rc" -ne 0 || ! "$out" =~ ^([0-9]+)\ ([a-z-]+)\  ]]; then
    size_unmeasured=$((size_unmeasured + 1))
    echo "WARNING: worktree-claim clean: the size of the slot at $wt_path could not be measured (reader rc=$reader_rc); it is left out of the freed total." >&2
    return 0
  fi
  pending_kib="${BASH_REMATCH[1]}"
  size_method="${BASH_REMATCH[2]}"
}

# Add the slot size to the freed total once it is released (or to the would-free total on --dry-run).
_clean_account_freed() {
  [[ -n "$pending_kib" ]] || return 0
  case "$action" in
    release) freed_kib=$((freed_kib + pending_kib)) ;;
    would-release) would_free_kib=$((would_free_kib + pending_kib)) ;;
  esac
}

# The bytes the sweep freed, after its summary line. Printed by the unlocked top-level clean only.
_clean_report_freed() {
  [[ "$CLEAN_PER_SLOT_MUTEX" -eq 1 ]] || return 0
  [[ "$released" -gt 0 || "$would_free_kib" -gt 0 || "$size_unmeasured" -gt 0 ]] || return 0
  echo "clean freed: private_mib=$((freed_kib / 1024)) would_free_mib=$((would_free_kib / 1024)) unmeasured=$size_unmeasured reader=${size_method:-none}"
}

# Unregister the worktree and drop the lock of a slot cmd_clean releases, counting a failure as refused
# Split out of _clean_release_if_auto_safe for the size cap (#1489) and called in place, so it runs in
# _clean_release_if_auto_safe's scope.
_clean_release_slot() {
  if _remove_git_worktree_registration "$wt_path" "clean --auto-safe slot '$sname'"; then
    _remove_lock_dir_nonrecursive "$slot_dir"
    released=$((released + 1))
    action="release"
  else
    refused=$((refused + 1))
  fi
  return 0
}

# Parse the clean flags (--auto-safe, --dry-run, --low-priority, --max-seconds=N, --cursor=FILE) and the optional
# agent/slot filter into cmd_clean's variables. Split out of cmd_clean for the size cap (#1489) and called in place, so it runs in cmd_clean's
# scope. A refused argument prints its error and sets __r__clean_parse_args=1, which cmd_clean returns.
_clean_parse_args() {
  while (($# > 0)); do
    case "$1" in
      --auto-safe | --dry-run | --low-priority) _clean_take_flag "$1" ;;
      --max-seconds=* | --cursor=*) _clean_take_limit "$1" ;;
      --)
        shift
        _clean_filter_after_dashdash "$@"
        shift $#
        break
        ;;
      -*)
        echo "ERROR: unknown flag to clean: $1" >&2
        __r__clean_parse_args=1
        return 0
        ;;
      *) _clean_take_filter "$1" ;;
    esac
    [[ -z "$__r__clean_parse_args" ]] || return 0
    shift
  done
  return 0
}

# One known clean flag into cmd_clean's variables (split out of _clean_parse_args for the size cap); called in
# place, so it runs in cmd_clean's scope.
_clean_take_flag() {
  case "$1" in
    --auto-safe) auto_safe=1 ;;
    --dry-run) dry_run=1 ;;
    --low-priority) survey_nice="$CLEAN_SURVEY_NICE" ;;
  esac
  return 0
}

# ``clean -- [filter]``: at most one filter may follow ``--``; more sets __r__clean_parse_args=1.
_clean_filter_after_dashdash() {
  if [[ $# -gt 1 ]]; then
    echo "ERROR: clean takes at most one agent/slot filter after --; got extra: $2" >&2
    __r__clean_parse_args=1
    return 0
  fi
  [[ $# -eq 1 ]] && filter="$(normalize_agent_slug "$1")"
  return 0
}

# A positional filter: the first is normalized into ``filter``; a second sets __r__clean_parse_args=1.
_clean_take_filter() {
  if [[ -z "$filter" ]]; then
    filter="$(normalize_agent_slug "$1")"
  else
    echo "ERROR: clean takes at most one agent/slot filter; got extra: $1" >&2
    __r__clean_parse_args=1
  fi
  return 0
}
