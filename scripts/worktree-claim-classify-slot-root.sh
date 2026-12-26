# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-classify.sh, part 1 of 8: where a lock's slot root is: recorded, legacy or registry-derived, and proven to belong to the slot.
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its own.
_worktree_path_matches_expected_root() {
  local wt_path="${1:-}"
  local expected_slot_root="${2:-}"
  local context="${3:-worktree path validation}"
  [[ -n "$wt_path" ]] || {
    echo "ERROR: $context cannot validate an empty worktree path." >&2
    return 1
  }
  if [[ -z "$expected_slot_root" ]]; then
    echo "ERROR: $context refuses to operate on '$wt_path' because the expected slot root is unknown." >&2
    return 1
  fi
  local expected_slot_root_real wt_path_real
  expected_slot_root_real="$(_realpath_even_if_missing "$expected_slot_root")" || {
    echo "ERROR: $context could not resolve expected slot root '$expected_slot_root'." >&2
    return 1
  }
  wt_path_real="$(_realpath_even_if_missing "$wt_path")" || {
    echo "ERROR: $context could not resolve worktree path '$wt_path'." >&2
    return 1
  }
  if [[ "$wt_path_real" != "$expected_slot_root_real" ]]; then
    echo "ERROR: $context refuses to operate on '$wt_path' because it does not match expected slot root '$expected_slot_root'." >&2
    return 1
  fi
  return 0
}
_read_gitdir_pointer_path_loud() {
  local git_file="${1:-}"
  local context="${2:-gitdir read}"
  [[ -n "$git_file" && -f "$git_file" ]] || return 1
  local gitdir_contents cat_err cat_rc gitdir_path
  cat_err="${TMPDIR:-/tmp}/hstack-gitdir-read-$$.err"
  : >"$cat_err"
  if gitdir_contents="$(cat "$git_file" 2>"$cat_err")"; then
    cat_rc=0
  else
    cat_rc=$?
  fi
  if [[ "$cat_rc" -ne 0 ]]; then
    echo "ERROR: $context failed to read gitdir file '$git_file' (exit=$cat_rc): $(printf '%s' "$(cat "$cat_err" 2>/dev/null)" | _compact_diag)." >&2
    rm -f "$cat_err"
    return 2
  fi
  rm -f "$cat_err"
  gitdir_path="$(printf '%s\n' "$gitdir_contents" | sed -n 's/^gitdir: //p' | sed -n '1p')"
  [[ -n "$gitdir_path" ]] || return 1
  printf '%s\n' "$gitdir_path"
}
_worktree_home_branch_lives_under_slot_root() {
  local slot_root="${1:-}" list_output_diag
  local slot_name="${2:-}"
  local context="${3:-slot-root validation}"
  [[ -n "$slot_root" && -n "$slot_name" ]] || return 1

  local branch_ref="refs/heads/worktree-home/${slot_name}"
  local list_output
  _worktree_capture list_output list_output_diag git -C "$REPO" worktree list --porcelain || {
    echo "ERROR: $context could not probe git worktree registry for slot '$slot_name' (git worktree list failed: $(printf '%s' "$list_output_diag" | _compact_diag))." >&2
    return 2
  }

  local branch_path
  branch_path="$(printf '%s\n' "$list_output" | awk -v branch_ref="$branch_ref" '
    /^worktree / { path = substr($0, 10) }
    $0 == "branch " branch_ref {
      if (path != "") {
        print path
        exit
      }
    }
    END { exit 0 }
  ')"
  [[ -n "$branch_path" ]] || return 1

  local slot_root_real branch_path_real
  local __r__resolve_slot_and_branch_paths=''
  _resolve_slot_and_branch_paths
  [[ -z "$__r__resolve_slot_and_branch_paths" ]] || return "$__r__resolve_slot_and_branch_paths"
  [[ "$branch_path_real" == "$slot_root_real" || "$branch_path_real" == "$slot_root_real"/* ]]
}

# Resolve the slot root and the home-branch worktree to physical paths for the comparison
# Split out of _worktree_home_branch_lives_under_slot_root for the size cap (#1489) and called in place, so it
# runs in _worktree_home_branch_lives_under_slot_root's scope.
_resolve_slot_and_branch_paths() {
  slot_root_real="$(_realpath_even_if_missing "$slot_root")" || {
    echo "ERROR: $context could not resolve slot root '$slot_root' while validating slot '$slot_name'." >&2
    { __r__resolve_slot_and_branch_paths=2; return 0; }
  }
  if [[ -e "$branch_path" ]]; then
    branch_path_real="$(cd "$branch_path" && pwd -P)" || {
      echo "ERROR: $context could not resolve home-branch worktree '$branch_path' for slot '$slot_name'." >&2
      { __r__resolve_slot_and_branch_paths=2; return 0; }
    }
  else
    branch_path_real="$branch_path"
  fi
  return 0
}


_slot_root_from_registry_match() {
  local matched_wt_path="${1:-}"
  local slot_name="${2:-}"
  local context="${3:-registry slot-root recovery}"
  [[ -n "$matched_wt_path" && -n "$slot_name" ]] || return 1

  local resolved_path
  if [[ -e "$matched_wt_path" ]]; then
    resolved_path="$(cd "$matched_wt_path" && pwd -P)" || {
      echo "ERROR: $context could not resolve registry-matched worktree '$matched_wt_path' for slot '$slot_name'." >&2
      return 2
    }
  else
    resolved_path="$(_realpath_even_if_missing "$matched_wt_path")" || {
      echo "ERROR: $context could not resolve missing registry-matched worktree '$matched_wt_path' for slot '$slot_name'." >&2
      return 2
    }
  fi

  local resolved_leaf="${resolved_path%/}"
  resolved_leaf="${resolved_leaf##*/}"
  if [[ "$resolved_leaf" != "$slot_name" ]]; then
    echo "ERROR: $context registry-matched worktree '$resolved_path' does not end at slot leaf '$slot_name'; refusing to infer a slot root from a descendant registration." >&2
    return 2
  fi
  printf '%s\n' "$resolved_path"
}

_lock_slot_root_matches_missing_claim_time_worktree() {
  local slot_dir="${1:-}"
  local slot_root="${2:-}"
  local slot_name="${3:-}"
  local context="${4:-claim-time slot-root fallback}"
  [[ -n "$slot_dir" && -n "$slot_root" && -n "$slot_name" ]] || return 1

  local trimmed_slot_root="${slot_root%/}"
  local slot_root_leaf="${trimmed_slot_root##*/}"
  [[ "$slot_root_leaf" == "$slot_name" ]] || return 1

  local slot_root_real
  slot_root_real="$(_realpath_even_if_missing "$slot_root")" || {
    echo "ERROR: $context could not resolve lock slot_root_path '$slot_root'." >&2
    return 2
  }

  local __r__slot_has_no_registry_match=''
  _slot_has_no_registry_match
  [[ -z "$__r__slot_has_no_registry_match" ]] || return "$__r__slot_has_no_registry_match"

  local recorded_wt_path
  if ! recorded_wt_path="$(_read_slot_worktree_path_loud "$slot_dir" "$context lock worktree_path read")"; then
    return 1
  fi

  local recorded_wt_path_real
  recorded_wt_path_real="$(_realpath_even_if_missing "$recorded_wt_path")" || {
    echo "ERROR: $context could not resolve lock worktree_path '$recorded_wt_path'." >&2
    return 2
  }
  [[ "$recorded_wt_path_real" == "$slot_root_real" ]] || return 1

  _recorded_worktree_missing_status
}

# 0 when the recorded claim-time worktree is unambiguously missing, 1 when it exists, 2 when that cannot be
# told
# Split out of _lock_slot_root_matches_missing_claim_time_worktree for the size cap (#1489) and called in
# place, so it runs in _lock_slot_root_matches_missing_claim_time_worktree's scope.
_recorded_worktree_missing_status() {
  local missing_status
  if _path_is_missing_without_ambiguity "$recorded_wt_path" "$context claim-time worktree probe"; then
    return 0
  else
    missing_status=$?
  fi
  if [[ "$missing_status" -eq 1 ]]; then
    return 1
  fi
  return 2
}


# With no recorded worktree_path, the slot matches only when the git worktree registry has no entry for it
# Split out of _lock_slot_root_matches_missing_claim_time_worktree for the size cap (#1489) and called in
# place, so it runs in _lock_slot_root_matches_missing_claim_time_worktree's scope.
_slot_has_no_registry_match() {
  if [[ ! -e "$slot_dir/worktree_path" ]]; then
    local registry_derived_wt_path registry_probe_status
    registry_derived_wt_path="$(_worktree_path_for_slot "$slot_name" "$slot_root")"
    registry_probe_status=$?
    if [[ "$registry_probe_status" -ne 0 ]]; then
      echo "ERROR: $context could not confirm whether slot '$slot_name' still has a registry match while worktree_path metadata is missing." >&2
      { __r__slot_has_no_registry_match=2; return 0; }
    fi
    [[ -z "$registry_derived_wt_path" ]]
    { __r__slot_has_no_registry_match=$?; return 0; }
  fi
  return 0
}


_legacy_worktree_path_can_be_missing_slot_root() {
  local legacy_wt_path="${1:-}"
  local slot_name="${2:-}"
  local context="${3:-legacy slot-root fallback}"
  [[ -n "$legacy_wt_path" && -n "$slot_name" ]] || return 1

  local trimmed_legacy_wt_path="${legacy_wt_path%/}"
  local legacy_wt_leaf="${trimmed_legacy_wt_path##*/}"
  [[ "$legacy_wt_leaf" == "$slot_name" ]] || return 1

  local missing_status
  if _path_is_missing_without_ambiguity "$legacy_wt_path" "$context recorded worktree probe"; then
    return 0
  else
    missing_status=$?
  fi
  if [[ "$missing_status" -eq 1 ]]; then
    return 1
  fi
  return 2
}

_expected_slot_root_for_lock() {
  # Prefer the claim-time slot-root breadcrumb when present so
  # release paths keep working even if the operator changed
  # ``HSTACK_WORKTREE_ROOT`` after the claim was created. Fall back to
  # the legacy ``${WORKTREE_ROOT}/${slot}`` derivation so older locks
  # created before this metadata existed remain releasable.
  local slot_dir="${1:-}"
  local slot_name="${2:-}"
  local context="${3:-slot-root resolution}"
  [[ -n "$slot_name" ]] || {
    echo "ERROR: $context missing slot name." >&2
    return 1
  }
  if [[ -n "$slot_dir" && -e "$slot_dir/slot_root_path" ]]; then
    local __r__slot_root_from_slot_root_path=''
    _slot_root_from_slot_root_path
    [[ -z "$__r__slot_root_from_slot_root_path" ]] || return "$__r__slot_root_from_slot_root_path"
  fi
  # Legacy locks predate ``slot_root_path``. Re-deriving their slot
  # root from the CURRENT ``WORKTREE_ROOT`` strands valid claims after
  # operators move the pool root. Recover from slot-correlated git
  # metadata first: the recorded ``worktree_path`` is safe to trust
  # only when its ``.git`` file points at THIS slot's admin dir under
  # the parent repo's ``.git/worktrees/<slot>`` namespace.
  local legacy_missing_slot_root=""
  if [[ -n "$slot_dir" && -e "$slot_dir/worktree_path" ]]; then
    local __r__slot_root_from_legacy_worktree_path=''
    _slot_root_from_legacy_worktree_path
    [[ -z "$__r__slot_root_from_legacy_worktree_path" ]] || return "$__r__slot_root_from_legacy_worktree_path"
  fi
  local __r__slot_root_from_registry=''
  _slot_root_from_registry
  [[ -z "$__r__slot_root_from_registry" ]] || return "$__r__slot_root_from_registry"
  printf '%s\n' "${WORKTREE_ROOT}/${slot_name}"
}

# hstack#3388: the cwd/open-file probe reads a running chain as idle when its cwd is OUTSIDE the slot but its
# argv names a script inside it or its PYTHONPATH/VIRTUAL_ENV points into it (it re-imports from disk on the
# next step). _has_live_cwd_in_worktree is that probe PLUS this second, independent signal, so every reclaim
# gate (classify, clean --auto-safe, prune, preserve) sees both.
_has_live_cwd_in_worktree() {
  local wt_path="${1:-}" rc=0
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  _has_live_fd_cwd_in_worktree "$wt_path" || rc=$?
  [[ "$rc" -eq 1 ]] || return "$rc"
  _slot_ref_holder_pids "$wt_path" >/dev/null
}

# ERE matching WT_PATH (as given and symlink-resolved) only as a whole path prefix: `loseit-2` never matches
# `loseit-20`. $2 is the text required before the path (argv: a non-path character; env: the variable name).
_slot_ref_regex() {
  local wt_path="$1" lead="$2" real alt="" p esc
  real="$(cd -P "$wt_path" && pwd)" || return 1
  for p in "$wt_path" "$real"; do
    esc="$(printf '%s' "${p%/}" | sed 's#[][\\.*^$+?(){}|]#\\&#g')" || return 1
    alt+="${alt:+|}$esc"
  done
  printf '%s(%s)($|[^A-Za-z0-9_.-])' "$lead" "$alt"
}

# Run ps (bounded by timeout(1) when present); a failure or timeout refuses the reclaim, naming the probe.
_slot_ref_ps() {
  local wt_path="$1" probe="$2" rc=0
  shift 2
  if command -v timeout >/dev/null 2>&1; then timeout 20 ps "$@" || rc=$?; else ps "$@" || rc=$?; fi
  [[ "$rc" -eq 0 ]] && return 0
  echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_ARGV_ENV refusing to auto-reclaim '$wt_path': the $probe probe (ps $*) failed (exit=$rc); a chain that runs from outside the slot but names it cannot be ruled out." >&2
  return 2
}

# Pids (stdout) of same-uid processes whose rows ("pid ppid uid text") on stdin match the ERE $1. This shell's
# ancestors and its descendants (any depth: a row whose parent chain reaches this shell) are skipped, and so is
# a worktree-claim helper (clean-locked-slot, a concurrent release passes the slot as an argument): only when
# the PROGRAM run is a worktree-claim script (argv[0], or the first non-option word after a shell or python),
# never because the name appears elsewhere in the command, e.g. a chain's `--log /tmp/worktree-claim.sh.log`.
_slot_ref_match_rows() {
  local uid
  # Checked: an empty uid would make awk exclude every holder (#3427 review).
  uid="$(id -u)" && [[ -n "$uid" ]] || { echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_ARGV_ENV: \`id -u\` failed, so same-uid holders cannot be told apart." >&2; return 2; }
  # The ERE travels through ENVIRON, never `-v`: `-v` processes backslash escapes and would undo the literal
  # escaping of a slot path such as `/tmp/slot[1]` (#3427 review).
  SLOT_REF_RE="$1" awk -v uid="$uid" -v me="$$" '
    BEGIN { re = ENVIRON["SLOT_REF_RE"] }
    function helper(text,   w, k, i, prog) {
      k = split(text, w, /[ \t]+/); i = (w[1] == "") ? 2 : 1
      prog = w[i]; sub(/.*\//, "", prog)
      if (prog ~ /^((ba|z|da)?sh|python[0-9.]*)$/) { for (i++; i <= k && w[i] ~ /^-/; i++) ; prog = w[i]; sub(/.*\//, "", prog) }
      return prog ~ /^worktree-claim[a-z_.-]*[.](sh|py)$/
    }
    { pp[$1] = $2; u[$1] = $3; t = $0; sub(/^ *[0-9]+ +[0-9]+ +[0-9]+ */, "", t); txt[$1] = t; ord[++n] = $1 }
    END {
      for (p = me; p != "" && p != 0 && !(p in up); p = pp[p]) up[p] = 1
      for (i = 1; i <= n; i++) {
        p = ord[i]; steps = 0
        for (q = pp[p]; q != "" && q != 0 && steps++ <= n; q = pp[q]) { if (q == me) { down[p] = 1; break }; if (q in up) break }
      }
      for (i = 1; i <= n; i++) { p = ord[i]; if (u[p] == uid && !(p in up) && !(p in down) && txt[p] ~ re && !helper(txt[p])) print p }
    }'
}

# "pid ppid uid env..." rows for the processes in ROWS. The source is HSTACK_SLOT_ENV_PROBE, else ``ps-E`` on
# macOS (it shows the environment of same-uid processes) and ``proc`` elsewhere: procps has no -E. ``proc``
# reads HSTACK_PROC_ROOT when it holds this shell's own environ (a test fixture), else the real /proc.
_slot_ref_env_rows() {
  local wt_path="$1" rows="$2" root="${HSTACK_PROC_ROOT:-/proc}" source="${HSTACK_SLOT_ENV_PROBE:-}"
  [[ -n "$source" ]] || { [[ "$OSTYPE" == darwin* ]] && source=ps-E || source=proc; }
  case "$source" in
    ps-E) _slot_ref_ps "$wt_path" environment -axww -E -o pid=,ppid=,uid=,command= ;;
    proc)
      [[ -r "$root/$$/environ" ]] || root=/proc
      if [[ ! -r "$root/$$/environ" ]]; then
        echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_ARGV_ENV refusing to auto-reclaim '$wt_path': $root/$$/environ is unreadable, so a chain's PYTHONPATH/VIRTUAL_ENV cannot be checked." >&2
        return 2
      fi
      _slot_ref_proc_env_rows "$wt_path" "$rows" "$root" ;;
    *) echo "worktree-claim: HSTACK_SLOT_ENV_PROBE must be ps-E or proc, got '$source'" >&2; return 2 ;;
  esac
}

# Whether /proc entry $1 is a zombie or dead process (state Z/X, read after the LAST ")" so a comm cannot fake it).
_slot_ref_proc_exited() { local s s_diag; _worktree_capture s s_diag cat "$1/stat" && s="${s##*\) }" && [[ "$s" == [ZX]* ]]; }

_slot_ref_read_environ() { tr '\0\n' '  ' < "$1/environ"; }

# The environ of every SAME-UID process in ROWS (other uids never match). An unreadable environ of a process
# that still exists refuses, naming the pid, the path and the cause; one that exited since the listing is skipped.
_slot_ref_proc_env_rows() {
  local wt_path="$1" rows="$2" root="$3" me pid ppid uid text text_diag
  me="$(id -u)" || return 2
  while read -r pid ppid uid _; do
    [[ -n "$pid" && "$uid" == "$me" ]] || continue
    # NULs AND newlines become spaces: a newline inside a value would split this process into two rows.
    # A live pid can refuse for an instant while it execs or exits (#3778), so it is read twice before that counts.
    # One with no /proc entry left is over: no wait. ROWS always names three, the ps that made it, its timeout and shell.
    if ! _worktree_capture text text_diag _slot_ref_read_environ "$root/$pid" && { [[ ! -d "$root/$pid" ]] \
      || { sleep 0.5; ! _worktree_capture text text_diag _slot_ref_read_environ "$root/$pid"; }; }; then
      # Gone, exiting (ESRCH while /proc lingers) or an unreaped zombie (environ EACCES); Ubuntu-measured, #3415.
      if [[ ! -d "$root/$pid" || "$text_diag" == *"No such process"* ]] || _slot_ref_proc_exited "$root/$pid"; then continue; fi
      echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_ARGV_ENV refusing to auto-reclaim '$wt_path': cannot read $root/$pid/environ of live same-uid pid $pid: $text_diag" >&2
      return 2
    fi
    printf '%s %s %s %s\n' "$pid" "$ppid" "$uid" "$text"
  done <<< "$rows"
}

# 0 when a same-uid process names WT_PATH in its argv or in PYTHONPATH/VIRTUAL_ENV (pids on stdout), 1 when
# none does, 2 when a probe could not run (reported).
_slot_ref_holder_pids() {
  local wt_path="$1" rows env_rows argv_re env_re pids argv_pids env_pids
  argv_re="$(_slot_ref_regex "$wt_path" '(^|[^A-Za-z0-9_./-])')" || { _slot_ref_refuse "$wt_path" "argv pattern"; return 2; }
  # A CLOSED rule (#3427 review rounds 3-4 found a space, then an `=`, inside an earlier entry): rows are
  # space-joined, so no character class bounds a value. Once PYTHONPATH= or VIRTUAL_ENV= appears, the slot path
  # anywhere after it, at the start of an entry (after `=` or `:`), is a holder. Over-matching only KEEPS a slot.
  env_re="$(_slot_ref_regex "$wt_path" '(^|[[:space:]])(PYTHONPATH|VIRTUAL_ENV)=(.*[:=])?')" \
    || { _slot_ref_refuse "$wt_path" "environment pattern"; return 2; }
  rows="$(_slot_ref_ps "$wt_path" argv -axww -o pid=,ppid=,uid=,command=)" || return 2
  # Every matcher and the normalisation are checked (#3427 review): a failed awk must never read as no holder.
  argv_pids="$(printf '%s\n' "$rows" | _slot_ref_match_rows "$argv_re")" || { _slot_ref_refuse "$wt_path" argv; return 2; }
  env_rows="$(_slot_ref_env_rows "$wt_path" "$rows")" || return 2
  env_pids="$(printf '%s\n' "$env_rows" | _slot_ref_match_rows "$env_re")" || { _slot_ref_refuse "$wt_path" env; return 2; }
  # ONE command after printf, so its status is the pipeline's; sort puts the empty line first, stripped here.
  pids="$(printf '%s\n%s\n' "$argv_pids" "$env_pids" | sort -un)" || { _slot_ref_refuse "$wt_path" merge; return 2; }
  pids="${pids#$'\n'}"
  [[ -n "$pids" ]] || return 1
  printf '%s\n' "$pids"
}

_slot_ref_refuse() { echo "worktree-claim: REFUSAL_REASON=PROBE_FAILURE_ARGV_ENV refusing to auto-reclaim '$1': the $2 matcher failed, so a chain that names the slot cannot be ruled out." >&2; }
