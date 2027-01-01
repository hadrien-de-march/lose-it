# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-preserve.sh, part 2 of 2: the copy itself -- file list, size cap, commits.bundle,
# worktree.tar.gz, tracked.patch, PRESERVED.txt (hstack#3341). Sourced by worktree-claim-preserve.sh (split for
# the size cap, #1489); not executable on its own. The knobs, PRESERVE_* state and the decision to save live in
# the first part.

# Remove a partial or abandoned copy; refuses any path outside the preserved root.
_preserve_discard() {
  case "$1" in
    "${INCIDENTS_WORKTREE_DIR}/preserved/"?*) rm -rf -- "$1" ;;
    *)
      echo "ERROR: worktree-claim preserve: refusing to remove '$1': it is not under ${INCIDENTS_WORKTREE_DIR}/preserved/." >&2
      return 1
      ;;
  esac
}

# Ignored paths are work too when the untracked probe says so: print their files (NUL separated) to stdout.
# $2 is a scratch file inside the copy's directory.
_preserve_ignored_files() {
  local wt_path="$1" entries="$2" entry rc
  git -C "$wt_path" ls-files -z -o -i --exclude-standard --directory > "$entries" || return 1
  while IFS= read -r -d '' entry; do
    rc=0
    _cleanable_path_is_disposable "$wt_path" "$entry" || rc=$?
    if [[ "$rc" -gt 1 ]]; then return 1; fi
    if [[ "$rc" -eq 1 ]] && ! _ignored_path_is_in_python_build_env "$wt_path" "$entry"; then
      git -C "$wt_path" ls-files -z -o -i --exclude-standard -- "$entry" || return 1
    fi
  done < "$entries"
}

# One candidate path of the list: 0 keep, 1 skip (disposable debris, or a deleted file the patch records),
# 2 refuse (a directory cannot be counted as one member).
_preserve_list_entry() {
  local wt_path="$1" rel="$2" rc=0
  _cleanable_path_is_disposable "$wt_path" "$rel" || rc=$?
  case "$rc" in 0) return 1 ;; 1) ;; *) return 2 ;; esac
  if [[ ! -L "$wt_path/$rel" && -d "$wt_path/$rel" ]]; then
    echo "ERROR: worktree-claim preserve: '$wt_path/$rel' is a directory (a nested git repository?), which this copy cannot hold; the slot is KEPT." >&2
    return 2
  fi
  [[ -e "$wt_path/$rel" || -L "$wt_path/$rel" ]] || return 1
  return 0
}

# NUL-separated list of the files to save into LIST; sets PRESERVE_FILE_COUNT. 1 refused (a directory), 2 failed.
# The submodule option is the one _worktree_diff_reports_changes asks with: a configured diff.ignoreSubmodules would
# leave a staged pin out of the copy that the check had counted as work.
_preserve_file_list() {
  local wt_path="$1" list="$2" raw="$2.raw" rel rc
  PRESERVE_FILE_COUNT=0
  : > "$list"
  git -C "$wt_path" ls-files -z -m -o --exclude-standard > "$raw" || return 2
  git -C "$wt_path" diff --cached --name-only -z --diff-filter=d --ignore-submodules=dirty >> "$raw" || return 2
  _preserve_ignored_files "$wt_path" "$list.entries" >> "$raw" || return 2
  sort -zu "$raw" > "$raw.sorted" || return 2
  while IFS= read -r -d '' rel; do
    rc=0
    _preserve_list_entry "$wt_path" "$rel" || rc=$?
    if [[ "$rc" -eq 2 ]]; then return 1; fi
    if [[ "$rc" -eq 0 ]]; then
      printf '%s\0' "$rel" >> "$list"
      PRESERVE_FILE_COUNT=$(( PRESERVE_FILE_COUNT + 1 ))
    fi
  done < "$raw.sorted"
}

# Bytes the listed files hold (stat only, nothing is read); sets PRESERVE_BYTES. 1 when the sizes cannot be read.
_preserve_measure() {
  PRESERVE_BYTES=0
  [[ "$PRESERVE_FILE_COUNT" -gt 0 ]] || return 0
  PRESERVE_BYTES="$( ( cd "$1" && xargs -0 ls -ld -- ) < "$2" | awk '{ total += $5 } END { print total + 0 }')" || return 1
}

# HEAD's commits that are on no remote, as commits.bundle (verified); sets PRESERVE_COMMITS. 1 on failure.
# Decided by REACHABILITY alone, never by PRESERVE_UNPUB (hstack#3428): a squash-merged HEAD counts as
# published (its content is upstream under another commit), yet the commit itself is on no remote, and once
# `git gc` prunes it the restore could not recreate the base the saved patches apply to.
_preserve_bundle() {
  local wt_path="$1" bundle="$2/commits.bundle" out out_diag
  PRESERVE_COMMITS=0
  if ! _worktree_capture out out_diag git -C "$wt_path" rev-list --count HEAD --not --remotes; then
    echo "ERROR: worktree-claim preserve: cannot count the unpublished commits of '$wt_path': $out_diag" >&2
    return 1
  fi
  [[ "$out" =~ ^[0-9]+$ ]] || { echo "ERROR: worktree-claim preserve: cannot count the unpublished commits of '$wt_path': invalid integer count: $out" >&2; return 1; }
  [[ ! "$out" =~ ^0+$ ]] || return 0
  PRESERVE_COMMITS="$out"
  if ! out="$(git -C "$wt_path" bundle create "$bundle" HEAD --not --remotes 2>&1)" \
     || ! out="$(git -C "$wt_path" bundle verify "$bundle" 2>&1)"; then
    echo "ERROR: worktree-claim preserve: cannot create or verify '$bundle' for '$wt_path': $out" >&2
    return 1
  fi
  PRESERVE_BYTES=$(( PRESERVE_BYTES + $(wc -c < "$bundle") ))
}

# A patch `git apply` takes back whatever the repository or user config says (#3348 review): no external diff
# or textconv driver (diff.external, GIT_EXTERNAL_DIFF, a diff= attribute), no colour, standard a/ b/
# prefixes (diff.noprefix, diff.mnemonicPrefix), 3 lines of context (diff.context 0 needs --unidiff-zero),
# no renames, paths from the top, a moved submodule pin included (diff.ignoreSubmodules, submodule.<name>.ignore).
_preserve_git_diff() {
  local wt_path="$1"
  shift
  git -C "$wt_path" -c diff.suppressBlankEmpty=false diff --no-ext-diff --no-textconv --no-color --no-relative \
    --no-renames --binary --unified=3 --src-prefix=a/ --dst-prefix=b/ --ignore-submodules=dirty "$@"
}

# tracked.patch (working tree vs HEAD) and staged.patch (index vs HEAD), written BEFORE the cap check and
# counted in PRESERVE_BYTES. The index is saved on its own: staged content that differs from both HEAD and
# the working tree is in neither tracked.patch nor the tarball, and the release deletes the index (#3348
# review); a deleted tracked file's content lives only in the patches, so they count toward the cap. 1 on
# failure.
_preserve_patches() {
  local wt_path="$1" dir="$2"
  if ! _preserve_git_diff "$wt_path" HEAD > "$dir/tracked.patch" \
     || ! _preserve_git_diff "$wt_path" --cached HEAD > "$dir/staged.patch"; then
    echo "ERROR: worktree-claim preserve: git diff failed in '$wt_path'; nothing was removed." >&2
    return 1
  fi
  PRESERVE_BYTES=$(( PRESERVE_BYTES + $(wc -c < "$dir/tracked.patch") + $(wc -c < "$dir/staged.patch") ))
}

# worktree.tar.gz, verified by member count. 1 on failure.
_preserve_archive() {
  local wt_path="$1" dir="$2" list="$3" members
  [[ "$PRESERVE_FILE_COUNT" -gt 0 ]] || return 0
  # COPYFILE_DISABLE stops macOS tar adding ._ AppleDouble members, which would break the member count.
  if ! COPYFILE_DISABLE=1 tar -czf "$dir/worktree.tar.gz" -C "$wt_path" --null -T "$list" \
     || ! members="$(tar -tzf "$dir/worktree.tar.gz" | wc -l)" || [[ $(( members )) -ne "$PRESERVE_FILE_COUNT" ]]; then
    echo "ERROR: worktree-claim preserve: '$dir/worktree.tar.gz' for '$wt_path' failed or holds ${members:-?} members instead of $PRESERVE_FILE_COUNT; nothing was removed." >&2
    return 1
  fi
}

# Git state no copy here can carry, refused before anything is saved (#3348 review): an unresolved index
# (diff --cached writes "Unmerged path" markers, not its stages) or an operation in progress (merge, cherry-pick,
# revert, rebase, sequencer, bisect), whose state lives in the worktree git dir the release deletes.
# 0 none; 1 the slot is KEPT (reported, naming the state); 2 the state cannot be read (reported).
_preserve_refuse_unsaveable_state() {
  local wt_path="$1" sname="$2" unmerged markers marker
  if ! unmerged="$(git -C "$wt_path" ls-files --unmerged)" \
     || ! markers="$(git -C "$wt_path" rev-parse --path-format=absolute --git-path MERGE_HEAD \
          --git-path CHERRY_PICK_HEAD --git-path REVERT_HEAD --git-path rebase-merge --git-path rebase-apply \
          --git-path sequencer --git-path BISECT_LOG)"; then
    echo "ERROR: worktree-claim preserve: cannot read the index or git-dir state of '$wt_path'; slot '$sname' is KEPT." >&2
    return 2
  fi
  if [[ -n "$unmerged" ]]; then
    echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: '$wt_path' has an unresolved index (conflicted: $(printf '%s\n' "$unmerged" | cut -f2 | sort -u | tr '\n' ' ')), whose stages no patch can carry. Resolve or abort it; the next prune or clean --auto-safe then preserves the slot." >&2
    return 1
  fi
  while IFS= read -r marker; do
    if [[ -e "$marker" ]]; then
      echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: '$wt_path' has an operation in progress ($marker), whose state the copy cannot carry. Finish or abort it; the next prune or clean --auto-safe then preserves the slot." >&2
      return 1
    fi
  done <<< "$markers"
  _preserve_refuse_hidden_entries "$wt_path" "$sname" || return $?
  # Asked here again, for a slot that an edit of its own sends to the copy: tests/test_worktree_claim_preserve_repositories.py,
  # test_an_edited_slot_with_a_repository_in_its_build_environment_is_not_copied (an edited README.md beside .venv/src/package).
  _preserve_refuse_nested_repository "$wt_path" "$sname"
}

# A git repository inside the slot, also one in an ignored build environment that the file list leaves out: its
# commits and edits are in no copy made here. 0 none; 1 the slot is KEPT, naming it; 2 the tree cannot be searched.
_preserve_refuse_nested_repository() {
  local wt_path="$1" sname="$2" rc=0
  _probe_nested_git_entry "$wt_path" || rc=$?
  [[ "$rc" -ne 1 ]] || return 0
  if [[ "$rc" -eq 0 ]]; then
    printf '%s %s\n' "WARNING: worktree-claim preserve: slot '$sname' KEPT: '$wt_path' holds a nested git repository" \
      "($WORKTREE_NESTED_GIT_HIT), which no copy here can carry. Save its work and remove it." >&2
    return 1
  fi
  printf '%s %s\n' "ERROR: worktree-claim preserve: slot '$sname' KEPT: cannot search '$wt_path' for nested git" \
    "repositories: ${WORKTREE_NESTED_GIT_ERROR:-unknown probe error}." >&2
  return 2
}

# Index entries whose working-tree content git does not report, so neither the file list nor the patches carry
# it (#3348 review): assume-unchanged (a lowercase `ls-files -v` tag), skip-worktree (S), and a populated
# submodule (its checkout is a repository of its own). 0 none; 1 the slot is KEPT, naming them; 2 unreadable.
_preserve_refuse_hidden_entries() {
  local wt_path="$1" sname="$2" flagged gitlinks path hidden=()
  if ! flagged="$(git -C "$wt_path" -c core.quotePath=false ls-files -v | awk '/^([a-z]|S) / { print substr($0, 3) }')" \
     || ! gitlinks="$(git -C "$wt_path" -c core.quotePath=false ls-files -s | awk -F '\t' '$1 ~ /^160000 / { print $2 }')"; then
    echo "ERROR: worktree-claim preserve: cannot list the index entries of '$wt_path'; slot '$sname' is KEPT." >&2
    return 2
  fi
  while IFS= read -r path; do
    [[ -z "$path" ]] || hidden+=("$path (assume-unchanged or skip-worktree)")
  done <<< "$flagged"
  while IFS= read -r path; do
    [[ -z "$path" || ! -e "$wt_path/$path/.git" ]] || hidden+=("$path (a populated submodule)")
  done <<< "$gitlinks"
  [[ "${#hidden[@]}" -gt 0 ]] || return 0
  echo "WARNING: worktree-claim preserve: slot '$sname' KEPT: '$wt_path' holds index entries whose working-tree content git does not report, so no copy here can carry it: ${hidden[*]}. Clear the flag (git update-index --no-assume-unchanged / --no-skip-worktree) or save the submodule's work; the next prune or clean --auto-safe then preserves the slot." >&2
  return 1
}

# One field of the lock, or a marker when it was never recorded.
_preserve_lock_field() {
  if [[ -r "$1/$2" ]]; then tr -d '[:space:]' < "$1/$2"; else printf '(not recorded)'; fi
}

# The branch and upstream PRESERVED.txt records, as PRESERVE_BRANCH and PRESERVE_UPSTREAM. A detached HEAD
# and a branch with no upstream are data; a git that cannot answer fails the copy, so the slot is KEPT,
# naming the cause (#3348 review: an unreadable upstream was recorded as "(none)" and the slot released).
_preserve_note_refs() {
  local wt_path="$1" sname="$2" rc=0
  PRESERVE_UPSTREAM="(none)"
  PRESERVE_BRANCH="$(git -C "$wt_path" symbolic-ref --quiet --short HEAD)" || rc=$?
  if [[ "$rc" -eq 1 ]]; then
    PRESERVE_BRANCH="(detached HEAD)"
    return 0
  elif [[ "$rc" -ne 0 ]]; then
    echo "ERROR: worktree-claim preserve: slot '$sname' KEPT: cannot read the branch of '$wt_path' (git symbolic-ref exit $rc)." >&2
    return 2
  fi
  _worktree_probe_current_upstream "$wt_path" "$PRESERVE_BRANCH" || rc=$?
  case "$rc" in
    0) PRESERVE_UPSTREAM="$WORKTREE_CURRENT_UPSTREAM" ;;
    1) ;;
    *)
      echo "ERROR: worktree-claim preserve: slot '$sname' KEPT: cannot read the upstream of '$wt_path' (branch $PRESERVE_BRANCH): ${WORKTREE_CURRENT_UPSTREAM_ERROR:-the probe recorded no cause}." >&2
      return 2
      ;;
  esac
}

# PRESERVED.txt: what was saved, where it came from and the exact commands that restore it.
_preserve_write_note() {
  local wt_path="$1" sname="$2" slot_dir="$3" dir="$PRESERVE_DIR" head
  _preserve_note_refs "$wt_path" "$sname" || return 2
  head="$(git -C "$wt_path" rev-parse HEAD)" || return 1
  {
    printf 'slot: %s\nworktree_path: %s\nbranch: %s\nhead: %s\nupstream: %s\n' \
      "$sname" "$wt_path" "$PRESERVE_BRANCH" "$head" "$PRESERVE_UPSTREAM"
    printf 'owner_session_id: %s\nowner_session_pid: %s\nheartbeat_age_hours: %s\n' \
      "$(_preserve_lock_field "$slot_dir" session_id)" "$(_preserve_lock_field "$slot_dir" session_pid)" \
      "$(( PRESERVE_HEARTBEAT_AGE_SECONDS / 3600 ))"
    printf 'files: %s\nbytes: %s\nunpublished_commits: %s\nsaved_at_utc: %s\nrepo: %s\n' \
      "$PRESERVE_FILE_COUNT" "$PRESERVE_BYTES" "$PRESERVE_COMMITS" "$(_incident_timestamp)" "$REPO"
    # One ordered procedure (#3348 review): the patch first carries tracked edits AND deletions, which a tarball
    # cannot; the tarball then adds untracked and ignored files over it; the index comes back on its own.
    printf '\nRestore, every step in this order (this copy was NEVER pushed anywhere):\n'
    printf '  git -C %q fetch %q HEAD:refs/heads/preserved/%s   # 1. unpublished commits (when commits.bundle exists)\n' \
      "$REPO" "$dir/commits.bundle" "${dir##*/}"
    printf '  git -C %q worktree add --detach <new-path> %s   # 2. a worktree at the saved HEAD\n' "$REPO" "$head"
    printf '  git -C <new-path> apply --allow-empty --whitespace=nowarn %q   # 3. tracked edits and deletions\n' \
      "$dir/tracked.patch"
    printf '  tar -xzf %q -C <new-path>   # 4. untracked and ignored files, over step 3 (when worktree.tar.gz exists)\n' \
      "$dir/worktree.tar.gz"
    printf '  git -C <new-path> apply --cached --allow-empty --whitespace=nowarn %q   # 5. the staged index, which may differ from the files\n' \
      "$dir/staged.patch"
  } > "$dir/PRESERVED.txt"
}

# Save the slot's work into a new directory under the sidecar and verify it. 0 saved (PRESERVE_DIR set);
# 1 refused and nothing kept (reported); 2 failed and nothing kept (reported). A partial copy is always removed.
_preserve_save_work() {
  local wt_path="$1" sname="$2" slot_dir="$3" parent="${INCIDENTS_WORKTREE_DIR}/preserved" rc=0 list
  PRESERVE_DIR="${parent}/${sname}-$(_incident_timestamp)"
  if ! mkdir -p -- "$parent" || ! mkdir -m 700 -- "$PRESERVE_DIR"; then
    echo "ERROR: worktree-claim preserve: cannot create '$PRESERVE_DIR' for slot '$sname'; the slot is KEPT." >&2
    PRESERVE_DIR=""
    return 2
  fi
  list="$PRESERVE_DIR/.files.nul"
  _preserve_save_steps "$wt_path" "$sname" "$slot_dir" "$list" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    _preserve_discard "$PRESERVE_DIR" || rc=2
    PRESERVE_DIR=""
  fi
  return "$rc"
}

# Is the copy within HSTACK_WORKTREE_PRESERVE_MAX_MIB? 1 (loud, naming the size and the knob) when not.
_preserve_within_cap() {
  [[ "$PRESERVE_BYTES" -le $(( 10#$PRESERVE_MAX_MIB * 1048576 )) ]] && return 0
  echo "ERROR: worktree-claim preserve: slot '$1' KEPT: preserving it needs $PRESERVE_BYTES bytes ($(( PRESERVE_BYTES / 1048576 )) MiB) but HSTACK_WORKTREE_PRESERVE_MAX_MIB allows ${PRESERVE_MAX_MIB} MiB. Nothing was preserved or removed; raise the knob, or save what you need and run 'release $1 --force'." >&2
  return 1
}

# The steps of _preserve_save_work in order; 1 refused, 2 failed.
_preserve_save_steps() {
  local wt_path="$1" sname="$2" slot_dir="$3" list="$4"
  _preserve_file_list "$wt_path" "$list" || return $?
  _preserve_measure "$wt_path" "$list" || return 2
  _preserve_patches "$wt_path" "$PRESERVE_DIR" || return 2
  _preserve_within_cap "$sname" || return 1
  _preserve_bundle "$wt_path" "$PRESERVE_DIR" || return 2
  _preserve_within_cap "$sname" || return 1
  _preserve_archive "$wt_path" "$PRESERVE_DIR" "$list" || return 2
  _preserve_write_note "$wt_path" "$sname" "$slot_dir" || return 2
  rm -f "$list" "$list.raw" "$list.raw.sorted" "$list.entries"
}

