#!/usr/bin/env bash
# worktree-claim helpers: incident sidecar (quarantine + migration + UX).
#
# Sourced by ``worktree-claim.sh``; not intended for standalone execution.
# Functions here move wedged slots into the persistent incident namespace
# (``$INCIDENTS_TMP_DIR`` + ``$INCIDENTS_WORKTREE_DIR``) so the slot is
# freed for the next claim while forensic state is preserved. Globals read:
#   REPO, LOCK_PREFIX, WORKTREE_ROOT, INCIDENTS_TMP_DIR,
#   INCIDENTS_WORKTREE_DIR, INCIDENT_METADATA_DIR_NAME, plus
#   _slot_from_lock_dir + _compact_diag from worktree-claim-locks.sh,
#   _worktree_is_inactive from worktree-claim-classify.sh.

_incident_timestamp() {
  date -u +"%Y%m%dT%H%M%SZ"
}

_next_incident_id() {
  local sname="${1:-unknown}"
  local ts="${2:-}"
  local base="${sname:-unknown}-${ts}-$$"
  local attempt=0
  local seq candidate
  while (( attempt < 100 )); do
    _HSTACK_INCIDENT_SEQUENCE=$(( ${_HSTACK_INCIDENT_SEQUENCE:-0} + 1 ))
    seq="${_HSTACK_INCIDENT_SEQUENCE}"
    candidate="${base}-${seq}"
    if [[ ! -e "${INCIDENTS_TMP_DIR}/${candidate}" && ! -e "${INCIDENTS_WORKTREE_DIR}/${candidate}" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
    attempt=$((attempt + 1))
  done
  echo "ERROR: _next_incident_id: could not allocate unique incident id for slot '${sname:-unknown}' after $attempt attempts." >&2
  return 1
}

_path_mtime_epoch() {
  local path="${1:-}"
  [[ -n "$path" ]] || { echo "ERROR: _path_mtime_epoch: path is required." >&2; return 1; }
  stat -f%m "$path" 2>/dev/null || stat -c%Y "$path" 2>/dev/null
}

_require_safe_incident_id() {
  local incident_id="${1:-}"
  if [[ -z "$incident_id" ]]; then
    echo "ERROR: incident id is required." >&2
    return 1
  fi
  # Incident ids become path components under the sidecar namespace.
  # Reject traversal or multi-segment inputs so ``show`` / ``purge``
  # cannot escape ``$INCIDENTS_TMP_DIR`` or ``$INCIDENTS_WORKTREE_DIR``.
  if [[ "$incident_id" != "$(basename -- "$incident_id")" || "$incident_id" == "." || "$incident_id" == ".." ]]; then
    echo "ERROR: invalid incident id '$incident_id' (must be a single path component)." >&2
    return 1
  fi
}

_write_incident_metadata_dir() {
  local target_dir="${1:-}"
  local failed_at="${2:-}"
  local reason="${3:-unknown}"
  local blocked="${4:-}"
  local sname="${5:-}"
  local wt_path="${6:-}"
  [[ -n "$target_dir" ]] || { echo "ERROR: _write_incident_metadata_dir: missing target dir." >&2; return 1; }
  if ! mkdir -p "$target_dir"; then
    echo "ERROR: _write_incident_metadata_dir: could not mkdir '$target_dir'." >&2
    return 1
  fi
  local __r__write_failure_fields=''
  _write_failure_fields
  [[ -z "$__r__write_failure_fields" ]] || return "$__r__write_failure_fields"
  local __r__write_blocked_and_slot_fields=''
  _write_blocked_and_slot_fields
  [[ -z "$__r__write_blocked_and_slot_fields" ]] || return "$__r__write_blocked_and_slot_fields"
  if [[ -n "$wt_path" ]]; then
    if ! printf '%s\n' "$wt_path" >"${target_dir}/original_worktree_path"; then
      echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/original_worktree_path'." >&2
      return 1
    fi
  else
    rm -f "${target_dir}/original_worktree_path"
  fi
}

# Write failed_at and fail_reason
# Split out of _write_incident_metadata_dir for the size cap (#1489) and called in place, so it runs in
# _write_incident_metadata_dir's scope.
_write_failure_fields() {
  if ! printf '%s\n' "$failed_at" >"${target_dir}/failed_at"; then
    echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/failed_at'." >&2
    { __r__write_failure_fields=1; return 0; }
  fi
  if ! printf '%s\n' "$reason" >"${target_dir}/fail_reason"; then
    echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/fail_reason'." >&2
    { __r__write_failure_fields=1; return 0; }
  fi
  return 0
}


# Write blocked_by_path and slot_name when given, else drop a stale copy of each
# Split out of _write_incident_metadata_dir for the size cap (#1489) and called in place, so it runs in
# _write_incident_metadata_dir's scope.
_write_blocked_and_slot_fields() {
  if [[ -n "$blocked" ]]; then
    if ! printf '%s\n' "$blocked" >"${target_dir}/blocked_by_path"; then
      echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/blocked_by_path'." >&2
      { __r__write_blocked_and_slot_fields=1; return 0; }
    fi
  else
    rm -f "${target_dir}/blocked_by_path"
  fi
  if [[ -n "$sname" ]]; then
    if ! printf '%s\n' "$sname" >"${target_dir}/slot_name"; then
      echo "ERROR: _write_incident_metadata_dir: could not write '${target_dir}/slot_name'." >&2
      { __r__write_blocked_and_slot_fields=1; return 0; }
    fi
  else
    rm -f "${target_dir}/slot_name"
  fi
  # blocker_reason (hstack#3323) lives in worktree-claim-sidecar-incidents.sh for the file size cap.
  _write_blocker_reason_field || { __r__write_blocked_and_slot_fields=1; return 0; }
  return 0
}


_read_incident_field() {
  # Helper for ``incidents list``. Reads a single breadcrumb file
  # and distinguishes three cases so the CLI cannot silently hide
  # corruption behind a ``?`` placeholder:
  #   - file missing: print ``-`` and return 0 (legitimate gap).
  #   - file readable: print stripped contents, return 0.
  #   - file present but unreadable: surface the failing path via
  #     stderr and return 1 so the caller aborts the list.
  local field_path="${1:-}"
  if [[ -z "$field_path" ]]; then
    echo "ERROR: _read_incident_field: missing path argument." >&2
    return 1
  fi
  if [[ ! -e "$field_path" ]]; then
    printf -- '-'
    return 0
  fi
  local content err_file rc=0
  err_file="${TMPDIR:-/tmp}/hstack-incident-field-$$.err"
  : >"$err_file"
  content="$(cat "$field_path" 2>"$err_file")" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "ERROR: _read_incident_field: could not read '$field_path' (exit=$rc: $(cat "$err_file" 2>/dev/null | _compact_diag))." >&2
    rm -f "$err_file"
    return 1
  fi
  rm -f "$err_file"
  # Strip trailing newlines so column widths line up in ``incidents list``.
  printf '%s' "$(printf '%s' "$content" | tr -d '\n')"
  return 0
}

_incident_metadata_dir_for_id() {
  # Prefer the dir that carries the most complete metadata. The
  # durable worktree-side mirror under
  # ``$WORKTREE_ROOT/.incidents/<id>/.hstack-incident`` is the
  # source of truth (stamped at migration time, never touched by
  # /tmp cleanup). The /tmp copy is a working duplicate; if a
  # partial cleanup left it with only ``fail_reason`` present, the
  # CLI would render ``-`` for every other field even though the
  # full metadata is still on disk in the worktree-side mirror.
  #
  # Strategy: pick the candidate that has the most expected
  # breadcrumb files. Ties go to the worktree-side mirror as the
  # durable source.
  local incident_id="${1:-}"
  [[ -n "$incident_id" ]] || return 1
  local tmp_dir="${INCIDENTS_TMP_DIR}/${incident_id}"
  local worktree_meta_dir="${INCIDENTS_WORKTREE_DIR}/${incident_id}/${INCIDENT_METADATA_DIR_NAME}"
  local tmp_score wt_score
  tmp_score="$(_incident_breadcrumb_score "$tmp_dir")"
  wt_score="$(_incident_breadcrumb_score "$worktree_meta_dir")"
  if [[ "$wt_score" -ge "$tmp_score" && "$wt_score" -gt 0 ]]; then
    printf '%s\n' "$worktree_meta_dir"
    return 0
  fi
  if [[ "$tmp_score" -gt 0 ]]; then
    printf '%s\n' "$tmp_dir"
    return 0
  fi
  # Neither dir has any breadcrumbs. Fall back to whichever exists
  # so the caller can at least surface the id; downstream readers
  # will see missing-file ``-`` placeholders.
  if [[ -d "$worktree_meta_dir" ]]; then
    printf '%s\n' "$worktree_meta_dir"
    return 0
  fi
  if [[ -d "$tmp_dir" ]]; then
    printf '%s\n' "$tmp_dir"
    return 0
  fi
  return 1
}

# How many of the expected breadcrumb files DIR holds (0 when DIR is not a directory). Scores both candidate
# dirs of _incident_metadata_dir_for_id with one rule (#1489).
_incident_breadcrumb_score() {
  local dir="$1" score=0 f
  if [[ -d "$dir" ]]; then
    for f in fail_reason failed_at slot_name original_worktree_path blocked_by_path; do
      [[ -f "$dir/$f" ]] && score=$((score + 1))
    done
  fi
  printf '%s\n' "$score"
}

_list_incident_ids() {
  local ids_file
  ids_file="$(mktemp)" || { echo "ERROR: could not allocate temp file for incidents list." >&2; return 1; }
  if [[ -d "$INCIDENTS_TMP_DIR" ]]; then
    local inc
    for inc in "$INCIDENTS_TMP_DIR"/*; do
      [[ -d "$inc" ]] || continue
      basename "$inc" >>"$ids_file"
    done
  fi
  if [[ -d "$INCIDENTS_WORKTREE_DIR" ]]; then
    local wt_inc
    for wt_inc in "$INCIDENTS_WORKTREE_DIR"/*; do
      [[ -d "$wt_inc/${INCIDENT_METADATA_DIR_NAME}" ]] || continue
      basename "$wt_inc" >>"$ids_file"
    done
  fi
  # Capture ``sort``'s exit code BEFORE the cleanup ``rm -f`` so a
  # real sort/I-O failure is not masked by the rm's (usually-0)
  # return. Print stdout first, then preserve the exit code for the
  # caller.
  local sort_rc=0
  sort -u "$ids_file" || sort_rc=$?
  rm -f "$ids_file"
  return "$sort_rc"
}

_preserve_incident_worktree_git_metadata() {
  # Snapshot enough git state to investigate the incident, then
  # SEVER the incident's ``.git`` pointer from the live repository.
  # A prior version copied the admin dir and rewrote ``commondir``
  # to ``${REPO}/.git``, leaving the incident sharing refs with the
  # live repo — the next claim's ``git checkout -f -B
  # worktree-home/<slot> origin/main`` would force-move the same
  # branch the incident's HEAD pointed at, so the "preserved"
  # forensic snapshot silently drifted with each slot reuse.
  #
  # New contract: the incident keeps the FILE tree as-frozen plus a
  # plain-text ``.git.incident-snapshot`` with the original branch
  # name, HEAD sha, and pointers to where the admin dir + commondir
  # lived at migration time. The ``.git`` file is removed, so git
  # commands inside the incident fail cleanly instead of returning
  # silently-drifting output. Forensic restore is explicit:
  # ``git clone $REPO /tmp/restore && rsync -a $INCIDENT/ /tmp/restore/
  #   && git -C /tmp/restore checkout <sha from snapshot>``.
  local incident_wt_dir="${1:-}"
  [[ -n "$incident_wt_dir" ]] || {
    echo "ERROR: _preserve_incident_worktree_git_metadata: missing incident worktree dir." >&2
    return 1
  }
  [[ -d "$incident_wt_dir" ]] || {
    echo "ERROR: _preserve_incident_worktree_git_metadata: '$incident_wt_dir' is not a directory." >&2
    return 1
  }

  local incident_git_path="${incident_wt_dir}/.git"
  [[ -e "$incident_git_path" ]] || return 0
  [[ -f "$incident_git_path" ]] || return 0

  local gitdir_line admin_dir
  local __r__read_incident_gitdir_pointer=''
  _read_incident_gitdir_pointer
  [[ -z "$__r__read_incident_gitdir_pointer" ]] || return "$__r__read_incident_gitdir_pointer"

  local head_sha="" head_branch=""
  _incident_head_of_admin_dir

  local __r__write_incident_git_snapshot=''
  _write_incident_git_snapshot
  [[ -z "$__r__write_incident_git_snapshot" ]] || return "$__r__write_incident_git_snapshot"

  local __r__detach_incident_git_pointer=''
  _detach_incident_git_pointer
  [[ -z "$__r__detach_incident_git_pointer" ]] || return "$__r__detach_incident_git_pointer"
  return 0
}

# Read the incident's .git file and the admin dir it points at (empty when it is not a gitdir pointer)
# Split out of _preserve_incident_worktree_git_metadata for the size cap (#1489) and called in place, so it
# runs in _preserve_incident_worktree_git_metadata's scope.
_read_incident_gitdir_pointer() {
  if ! gitdir_line="$(cat "$incident_git_path" 2>/dev/null)"; then
    echo "ERROR: _preserve_incident_worktree_git_metadata: could not read '$incident_git_path'." >&2
    { __r__read_incident_gitdir_pointer=1; return 0; }
  fi
  case "$gitdir_line" in
    "gitdir: "*) admin_dir="${gitdir_line#gitdir: }" ;;
    *) admin_dir="" ;;
  esac
  return 0
}


# Remove the incident's live .git pointer so it can never drift with the repo, and prove it is gone
# Split out of _preserve_incident_worktree_git_metadata for the size cap (#1489) and called in place, so it
# runs in _preserve_incident_worktree_git_metadata's scope.
_detach_incident_git_pointer() {
  # Remove the live ``.git`` pointer so the incident cannot silently
  # share refs with the repo going forward. An ``rm -f`` failure
  # means the incident is still attached to the repo and would
  # drift on next slot reuse — treat as fatal so the caller can
  # refuse to drop the lock and surface the permission issue.
  local rm_err
  rm_err="$(rm -f "$incident_git_path" 2>&1)" || {
    echo "ERROR: _preserve_incident_worktree_git_metadata: could not remove live .git pointer at '$incident_git_path' ($(printf '%s' "$rm_err" | _compact_diag)). Incident would still share refs with the live repo — refusing to finalize." >&2
    { __r__detach_incident_git_pointer=1; return 0; }
  }
  if [[ -e "$incident_git_path" ]]; then
    echo "ERROR: _preserve_incident_worktree_git_metadata: '$incident_git_path' survived rm -f; incident is still attached to the live repo." >&2
    { __r__detach_incident_git_pointer=1; return 0; }
  fi
  return 0
}


# Write the plain-text .git.incident-snapshot (original gitdir, commondir, branch, sha, restore recipe)
# Split out of _preserve_incident_worktree_git_metadata for the size cap (#1489) and called in place, so it
# runs in _preserve_incident_worktree_git_metadata's scope.
_write_incident_git_snapshot() {
  local snapshot_path="${incident_wt_dir}/.git.incident-snapshot"
  {
    printf 'original_gitdir: %s\n' "${admin_dir:-?}"
    printf 'original_commondir: %s/.git\n' "${REPO}"
    printf 'original_branch: %s\n' "${head_branch:-?}"
    printf 'original_head_sha: %s\n' "${head_sha:-?}"
    printf 'snapshot_note: file tree frozen; git metadata detached to prevent drift against live repo\n'
    printf 'restore: git clone "%s" /tmp/incident-restore && rsync -a "%s"/ /tmp/incident-restore/ && git -C /tmp/incident-restore checkout %s\n' \
      "$REPO" "$incident_wt_dir" "${head_sha:-<see original_head_sha>}"
  } >"$snapshot_path" 2>/dev/null || {
    echo "ERROR: _preserve_incident_worktree_git_metadata: could not write '$snapshot_path'." >&2
    { __r__write_incident_git_snapshot=1; return 0; }
  }
  return 0
}


# Read the incident's HEAD from its admin dir: the branch it pointed at and that branch's sha, or a detached
# sha
# Split out of _preserve_incident_worktree_git_metadata for the size cap (#1489) and called in place, so it
# runs in _preserve_incident_worktree_git_metadata's scope.
_incident_head_of_admin_dir() {
  if [[ -n "$admin_dir" && -f "$admin_dir/HEAD" ]]; then
    local head_line
    head_line="$(cat "$admin_dir/HEAD" 2>/dev/null || echo "")"
    case "$head_line" in
      "ref: "*)
        head_branch="${head_line#ref: }"
        # Resolve the ref to a sha via the live repo (the admin
        # dir's refs may only contain HEAD and be otherwise empty).
        head_sha="$(git -C "$REPO" rev-parse --verify "$head_branch" 2>/dev/null || echo "")"
        ;;
      *) head_sha="$head_line" ;;
    esac
  fi
  return 0
}

# The rest of this library lives in sibling parts (size cap, #1489), sourced here in their original order
# so every assignment and definition happens exactly as before. Every part is checked before any loads: a
# missing one stops the caller instead of leaving it half-defined. The directory is found without dirname
# (test harnesses source this file under a PATH holding only the tools they stub) and made absolute.
WORKTREE_SIDECAR_DIR="${BASH_SOURCE[0]%/*}"
[[ "$WORKTREE_SIDECAR_DIR" != "${BASH_SOURCE[0]}" ]] || WORKTREE_SIDECAR_DIR=.
[[ "$WORKTREE_SIDECAR_DIR" == /* ]] || WORKTREE_SIDECAR_DIR="$PWD/$WORKTREE_SIDECAR_DIR"
for _worktree_claim_sidecar_part in migrate rollback incidents; do
  if [[ ! -f "$WORKTREE_SIDECAR_DIR/worktree-claim-sidecar-$_worktree_claim_sidecar_part.sh" ]]; then
    printf 'worktree-claim-sidecar: required part %s is missing; refusing to load partially\n' \
      "$WORKTREE_SIDECAR_DIR/worktree-claim-sidecar-$_worktree_claim_sidecar_part.sh" >&2
    exit 1
  fi
done
# shellcheck source=worktree-claim-sidecar-migrate.sh
source "$WORKTREE_SIDECAR_DIR/worktree-claim-sidecar-migrate.sh"
# shellcheck source=worktree-claim-sidecar-rollback.sh
source "$WORKTREE_SIDECAR_DIR/worktree-claim-sidecar-rollback.sh"
# shellcheck source=worktree-claim-sidecar-incidents.sh
source "$WORKTREE_SIDECAR_DIR/worktree-claim-sidecar-incidents.sh"
unset _worktree_claim_sidecar_part
