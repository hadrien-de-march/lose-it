# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# shellcheck source=worktree-claim-classify-probe.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-classify-probe.sh"
# worktree-claim-classify.sh, part 5 of 8: git status for cleanable paths, the tree snapshots that prove own paths are
# published, and the shared open-file snapshot an unlocked survey reads (hstack#5680, at the end).
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

# Git status with ignored and untracked files; any failure, timeout or warning fails closed
# Split out of _worktree_cleanable_paths for the size cap (#1489) and called in place, so it runs in
# _worktree_cleanable_paths's scope. The release holds the GLOBAL mutation lock here, so the git run is bounded
# and its stderr is only ever excerpted (hstack#6780, worktree-claim-classify-probe.sh).
_cleanable_git_status() {
  local probe_secs status_out=''
  status_err=''
  probe_secs="$(_cleanable_probe_timeout)" \
    || { _cleanable_probe_refuse PROBE_FAILURE_GIT_STATUS "the probe's time bound is unreadable (above)"; return 0; }
  _cleanable_probe_tempfiles || return 0
  status_rc=0
  _bounded_probe_exec "$probe_secs" "$status_out" "$status_err" \
    git -C "$wt_path" status --porcelain --ignored --untracked-files=all || status_rc=$?
  status_output="$(cat "$status_out")" || { [[ "$status_rc" != 0 ]] || status_rc="cat-failed"; }
  rm -f "$status_out"
  if [[ "$status_rc" == "$CLEANABLE_PROBE_TIMEOUT_RC" ]]; then
    _cleanable_probe_refuse PROBE_TIMEOUT_GIT_STATUS "git status --porcelain --ignored --untracked-files=all ran past its ${probe_secs}s bound (worktrees.cleanable_probe_timeout_seconds) and was killed; the slot is kept."
  elif [[ "$status_rc" != 0 ]]; then
    _cleanable_probe_refuse PROBE_FAILURE_GIT_STATUS "git status --porcelain --ignored --untracked-files=all failed (exit=$status_rc)."
  elif [[ -s "$status_err" ]]; then
    # ANY git-status warning means the enumeration may be incomplete and the subsequent ``git clean -fdx``
    # could destroy real content the scan missed (hstack#335; the hstack#323 "benign unless unreadable
    # directories" relaxation was reviewed-out on QTP #1693: lock contention, vanished-mid-scan files and
    # locale notices on partial enumeration can ALSO hide content). Pay the false-refusal cost in slot
    # leakage rather than risk destroying user work.
    _cleanable_probe_refuse PROBE_FAILURE_GIT_STATUS_WARNING "git status emitted warnings (enumeration may be incomplete — failing closed per the safety contract):"
  else
    rm -f "$status_err"
  fi
  return 0
}

# Create the probe's stdout and stderr files into the caller's ``status_out`` and ``status_err``; on a mktemp
# failure remove whichever was made, refuse the reclaim and return 1.
_cleanable_probe_tempfiles() {
  if status_err="$(mktemp "${TMPDIR:-/tmp}/hstack-wt-cleanable.XXXXXX")" \
      && status_out="$(mktemp "${TMPDIR:-/tmp}/hstack-wt-cleanable-out.XXXXXX")"; then
    return 0
  fi
  [[ -z "$status_err" ]] || rm -f "$status_err"
  status_err=''
  _cleanable_probe_refuse PROBE_FAILURE_GIT_STATUS "mktemp failed in ${TMPDIR:-/tmp} (above)"
  return 1
}

# Refuse the reclaim with a structured ``REFUSAL_REASON=<reason>`` line, then the bounded excerpt of git's
# stderr log, which is kept for triage (hstack#6780).
_cleanable_probe_refuse() {
  echo "worktree-claim: REFUSAL_REASON=$1 refusing to auto-reclaim '$wt_path': $2" >&2
  [[ -z "${status_err:-}" || ! -e "$status_err" ]] || _cleanable_probe_stderr_excerpt "$status_err"
  __r__cleanable_git_status=2
}


# Is this git-IGNORED path inside a Python virtualenv or setuptools egg-info
# directory? Such content is regenerable from pyproject.toml, never user work
# (hstack#1734: a per-worktree ``.venv`` made every clean slot read as
# "uncommitted changes", teaching operators to ``--force`` past real work).
#
# Ignored is NECESSARY but not SUFFICIENT: the reclaim path runs
# ``git clean -fdx``, which deletes ignored files too, so an ignored ``.env``
# or local data dir is still user data and must keep counting as dirty. The
# directory's own marker file is what makes it sufficient, and it is
# name-independent: PEP 405 writes ``pyvenv.cfg`` at every venv root
# (``.venv``, ``venv``, ``.venv-py312``), setuptools writes ``PKG-INFO`` in
# every ``*.egg-info``. The worktree root itself is never tested, so a stray
# top-level ``pyvenv.cfg`` cannot whitelist the whole tree. An untracked but
# NOT ignored venv never reaches here and stays dirty.
_ignored_path_is_in_python_build_env() {
  local wt_path="${1:-}"
  local dir="${2%/}"
  while [[ -n "$dir" ]]; do
    [[ -f "$wt_path/$dir/pyvenv.cfg" ]] && return 0
    case "${dir##*/}" in
      *.egg-info) [[ -f "$wt_path/$dir/PKG-INFO" ]] && return 0 ;;
    esac
    [[ "$dir" == */* ]] || return 1
    dir="${dir%/*}"
  done
  return 1
}

# Set the unpublished-commit probe's diagnostic, through the shared compactor.
#
# ``_compact_diag`` reads STDIN (``sed`` with no file operand), so passing it an
# ARGUMENT silently discards the message and leaves sed waiting on stdin -- the
# round-2 MEDIUM, which happened at two call sites at once. Every diagnostic in
# this probe goes through here, so there is exactly ONE place that can get the
# calling convention wrong.
_set_unpublished_probe_error() {
  WORKTREE_UNPUBLISHED_COMMITS_ERROR="$(printf '%s' "$1" | _compact_diag)"
}

# Snapshot one revision's COMPLETE tree as ``<mode> <type> <oid>\t<path>`` lines.
#
# 0 on success. On failure sets ``WORKTREE_UNPUBLISHED_COMMITS_ERROR`` and
# returns 1, so the caller keeps its UNPROVABLE verdict.
#
# ``-c core.quotePath=true`` is not cosmetic: it guarantees ONE LINE PER ENTRY.
# A filename containing a literal newline is escaped to ``"weird\nnewline.txt"``
# (measured), so a record can never be split. ``-z`` would be the obvious
# alternative and is NOT usable -- awk cannot split on a NUL record separator
# here (``RS='\0'``, ``BEGIN{RS="\0"}`` and ``RS=''`` all yield ONE record for a
# NUL-delimited file, measured on this runner), and the comparison must stay
# bash-3.2-safe because ``/bin/bash`` is 3.2 and these scripts use no bash-4
# feature today (no ``declare -A``, no ``mapfile``).
#
# The quoted path is never DECODED. It is only ever compared as an opaque key
# across three snapshots produced by this same function, so the escaping is
# identical on every side and equality is exact.
_worktree_snapshot_tree() {
  local wt_path="$1" rev="$2" out_file="$3" err_file="$4"
  if git -C "$wt_path" -c core.quotePath=true ls-tree -r "$rev" \
      >"$out_file" 2>"$err_file"; then
    return 0
  fi
  _set_unpublished_probe_error "worktree '$wt_path': 'git ls-tree -r $rev' failed: $(cat "$err_file")"
  return 1
}

# Print EXACTLY ONE verdict word for three tree snapshots:
# ``published`` | ``unpublished`` | ``unparsable``.
#
# The verdict is carried on STDOUT and awk's exit status means only "did awk
# run". Round 1's defect was conflating those two channels, so they stay
# separate here by construction.
#
# Framing is OUT OF BAND -- awk's own ``FILENAME`` -- never an in-band record.
# Round 2's HIGH 3 was an in-band ``__HSTACK_PATH_SET_SPLIT__`` separator that a
# tracked file could legitimately be NAMED; a filename cannot masquerade as a
# filename-of-a-different-file.
#
# The compared value is the FULL entry tuple ``<mode> <type> <oid>``, not the
# oid alone: a mode-only change (the exec bit) is a real unpublished change and
# carries the SAME oid. A submodule's gitlink entry (``160000 commit <sha>``) IS
# its recorded pin, so a pin update is just another differing entry.
# The verdict program, as DATA: kept out of the function so the function is
# only its plumbing and stays under the 30-line cap (agent-review MEDIUM on
# hstack#1861). The comment inside the function explains the selectors.
_WORKTREE_TREE_VERDICT_AWK='
    BEGIN {
      basef = ENVIRON["HSTACK_TREE_BASE_FILE"]
      headf = ENVIRON["HSTACK_TREE_HEAD_FILE"]
      mainf = ENVIRON["HSTACK_TREE_MAIN_FILE"]
    }
    {
      tab = index($0, "\t")
      if (tab == 0) { if (length($0) > 0) { bad++ } next }
      meta = substr($0, 1, tab - 1)
      path = substr($0, tab + 1)
    }
    FILENAME == basef { base[path] = meta; next }
    FILENAME == headf { head[path] = meta; next }
    FILENAME == mainf { main[path] = meta; next }
    END {
      if (bad > 0) { print "unparsable"; exit }
      # The paths THIS BRANCH changed since the merge base. Guarded with
      # ``in`` before every subscript: a bare ``base[p]`` would CREATE the key
      # as an awk side effect and pollute the second loop.
      for (p in head) {
        if (!(p in base)) { own[p] = 1 }
        else if (base[p] != head[p]) { own[p] = 1 }
      }
      for (p in base) { if (!(p in head)) { own[p] = 1 } }
      verdict = "published"
      for (p in own) {
        hm = ""; mm = ""
        if (p in head) { hm = head[p] }
        if (p in main) { mm = main[p] }
        if (hm != mm) { verdict = "unpublished"; break }
      }
      print verdict
    }
  '

_worktree_tree_verdict() {
  # SELECTORS COME THROUGH ``ENVIRON``, NEVER ``-v``.
  #
  # Round 3's HIGH, and the sixth fail-open in this one function: ``awk -v
  # var=value`` ESCAPE-DECODES its value while ``FILENAME`` keeps the original
  # bytes. Measured on this runner -- a TMPDIR whose name contains the two
  # characters ``\`` and ``t`` arrives in ``basef`` as a TAB:
  #
  #   awk -v f='/tmp/awkesc\ttest/base' 'BEGIN{print f}'  ->  /tmp/awkesc<TAB>test/base
  #   SEL=...       awk 'BEGIN{print ENVIRON["SEL"]}'      ->  /tmp/awkesc\ttest/base
  #   awk 'FNR==1{print FILENAME}' '/tmp/awkesc\ttest/base' -> /tmp/awkesc\ttest/base
  #
  # So NO ``FILENAME ==`` selector matched, all three arrays stayed EMPTY, the
  # ``own`` set was empty, and the loop fell through to its initial
  # ``published`` -- authorizing release to remove a clean worktree holding
  # never-merged work. ``ENVIRON`` and ``ARGV`` both preserve the bytes;
  # ``ENVIRON`` is used because the sibling site below reads STDIN and has no
  # file operands, so this is ONE mechanism for both rather than two.
  #
  # The remaining ``awk -v`` in this file passes a REF NAME, not a path, and
  # ``git check-ref-format 'refs/heads/a\tb'`` REFUSES a backslash (measured),
  # so no ref can carry the escape.
  #
  # NO "unattributable record" GUARD, deliberately. The selectors and the file
  # OPERANDS are now the same three shell expansions, so ``FILENAME`` cannot
  # fail to equal one of them -- the disagreement is not EXPRESSIBLE rather
  # than merely detected. A first cut did add such a catch-all, and it was
  # actively harmful: with it in place the swap-proof of THIS fix PASSED
  # against the unfixed ``-v`` code, because the catch-all caught the decoded
  # selector and printed ``unparsable``. It hid which half was load-bearing,
  # and a guard for a state that cannot occur is untestable by construction.
  # An awk OPERAND that begins `name=` is a variable ASSIGNMENT, not a file:
  # a relative snapshot path such as `snapshots=release/base` (GNU mktemp
  # keeps a TMPDIR prefix of that shape) was never read, all three arrays
  # stayed empty, and the verdict fell through to `published` (agent-review
  # HIGH on hstack#1861). A path that begins `/` or `./` can never be an
  # assignment, so every relative path gets `./`, and the SAME spelling is
  # used for the selectors below and for the operands, so FILENAME still
  # equals its selector.
  local base_file="$1" head_file="$2" main_file="$3"
  case "$base_file" in /*) ;; *) base_file="./$base_file" ;; esac
  case "$head_file" in /*) ;; *) head_file="./$head_file" ;; esac
  case "$main_file" in /*) ;; *) main_file="./$main_file" ;; esac
  HSTACK_TREE_BASE_FILE="$base_file" \
  HSTACK_TREE_HEAD_FILE="$head_file" \
  HSTACK_TREE_MAIN_FILE="$main_file" \
  awk "$_WORKTREE_TREE_VERDICT_AWK" "$base_file" "$head_file" "$main_file"
}

# Snapshot the THREE trees the comparison needs into "$2": the merge base, the
# worktree's HEAD, and ``origin/main``. 0 on success; on failure the diagnostic
# is already set by whichever step failed, so the caller keeps its UNPROVABLE
# verdict.
_worktree_snapshot_compare_trees() {
  local wt_path="$1" tmpdir="$2" err="$3"
  local merge_base
  if ! merge_base="$(git -C "$wt_path" merge-base origin/main HEAD 2>"$err")"; then
    _set_unpublished_probe_error "worktree '$wt_path': 'git merge-base origin/main HEAD' failed (unrelated histories?): $(cat "$err")"
    return 1
  fi
  _worktree_snapshot_tree "$wt_path" "$merge_base" "$tmpdir/base" "$err" \
    && _worktree_snapshot_tree "$wt_path" HEAD "$tmpdir/head" "$err" \
    && _worktree_snapshot_tree "$wt_path" origin/main "$tmpdir/main" "$err"
}

# Does any path THIS BRANCH changed still differ from ``origin/main``?
#
#   0  at least one does -> the work is genuinely UNPUBLISHED
#   1  none do           -> ``origin/main`` already holds this work exactly
#   2  could not be probed; ``WORKTREE_UNPUBLISHED_COMMITS_ERROR`` is set
#
# COMPARE OBJECT IDS, NOT DIFF VERDICTS. Two review rounds produced five
# fail-opens in this one function, and every one was a trust assumption about
# an instrument. Round 1's were about a PIPELINE (an in-band separator, an
# early ``exit`` SIGPIPE-ing the producer, an awk error) all landing on "safe
# to remove". Round 2's were a different shape entirely: ``git diff``'s verdict
# is USER-CONFIGURABLE, so it is not a property of the bytes --
#   * a ``diff=<driver>`` textconv that strips trailing whitespace makes
#     ``diff --quiet`` exit 0 for two blobs with DIFFERENT oids (measured);
#   * ``diff.ignoreSubmodules=all`` empties ``diff --name-only`` for a branch
#     whose only change is a submodule pin (measured).
# Both authorise destroying unmerged work.
#
# Adding ``--no-textconv --ignore-submodules=none`` would close those two
# knobs and leave the SHAPE: ``diff.external``, ``.gitattributes`` drivers,
# clean/smudge filters, ``core.autocrlf``/``text`` eol normalisation,
# ``submodule.<n>.ignore`` and ``core.fileMode`` all remain, and the next round
# picks one. Git's content addressing already answers "are these bytes
# identical" exactly, and NO diff configuration can alter an oid -- so the
# trust question is removed rather than managed.
#
# ``rc`` starts at the UNPROVABLE 2 so every branch below must EARN a cleaner
# verdict; a path that forgets to set it fails CLOSED.
_worktree_own_paths_still_differ() {
  local wt_path="${1:-}" tmpdir_diag
  local tmpdir
  if ! _worktree_capture tmpdir tmpdir_diag mktemp -d; then
    _set_unpublished_probe_error "worktree '$wt_path': cannot create a temp dir for the oid probe: $tmpdir_diag"
    return 2
  fi

  local err="$tmpdir/err"
  local rc=2
  local verdict=""

  _compare_own_paths_with_main

  rm -rf "$tmpdir"
  return "$rc"
}

# Snapshot the trees and ask the comparison helper for a verdict: rc 0 unpublished, 1 published, else 2
# Split out of _worktree_own_paths_still_differ for the size cap (#1489) and called in place, so it runs in
# _worktree_own_paths_still_differ's scope.
_compare_own_paths_with_main() {
  if ! _worktree_snapshot_compare_trees "$wt_path" "$tmpdir" "$err"; then
    : # the snapshot helpers set the diagnostic; rc stays at the UNPROVABLE 2
  elif ! verdict="$(_worktree_tree_verdict \
      "$tmpdir/base" "$tmpdir/head" "$tmpdir/main" 2>"$err")"; then
    _set_unpublished_probe_error "worktree '$wt_path': the tree-comparison helper failed: $(cat "$err")"
  else
    case "$verdict" in
      unpublished) rc=0 ;;
      published) rc=1 ;;
      *)
        _set_unpublished_probe_error "worktree '$wt_path': tree comparison returned the unusable verdict '$verdict'; refusing to guess"
        ;;
    esac
  fi
  return 0
}

# hstack#5680. An UNLOCKED survey -- a top-level ``clean`` (a claim's budget reap and its exhausted-pool or disk
# cleanup included), ``prune`` / ``reclaim-unused`` or ``sweep-orphans`` -- only chooses candidates: every removal
# is a locked step that re-reads the slot from scratch under the mutex. Such a survey reads one shared ``lsof -n -F
# pn`` of every process (worktree_survey_snapshot.py, reused for 120 s by every concurrent claim) instead of one
# recursive ``lsof +D`` per slot (20 of them at once, 1-1.5 min each, at load 233 on a consumer's Mac, 2026-12-02).
# Holding the mutex (the locked step, a caller's transaction) the probe never reads it: it walks that one slot.
_survey_reads_snapshot() {
  [[ -z "${HSTACK_WORKTREE_MUTATION_FD+x}" && -z "${HSTACK_WORKTREE_MUTATION_PID+x}" ]] || return 1
  [[ "${CLEAN_PER_SLOT_MUTEX:-0}" -eq 1 || "${MAINTENANCE_PER_SLOT_MUTEX:-0}" -eq 1 \
     || "${SWEEP_PER_CANDIDATE_MUTEX:-0}" -eq 1 ]]
}

# ``_survey_snapshot_raw <path>``: run the helper's ``holders`` with each stream in a file, so its byte counts are
# read before a command substitution strips trailing newlines (#5800: a lone newline on either stream, exit 1, read
# as "no holder"). Exit 1 with any byte, or exit 0 with any byte on stderr or a stdout that is not exactly pid
# lines, becomes exit 3, named on stderr.
_survey_snapshot_raw() {
  local out err rc=0
  out="$(mktemp "${TMPDIR:-/tmp}/hstack-survey-out.XXXXXX")" || return 125
  if ! err="$(mktemp "${TMPDIR:-/tmp}/hstack-survey-err.XXXXXX")"; then rm -f -- "$out"; return 125; fi
  python3 "$WORKTREE_CLASSIFY_DIR/worktree_survey_snapshot.py" holders ${survey_nice:+--nice "$survey_nice"} \
    -- "$1" >"$out" 2>"$err" || rc=$?
  cat -- "$out"
  cat -- "$err" >&2
  if { [[ "$rc" -eq 1 ]] && [[ -s "$out" || -s "$err" ]]; } \
     || { [[ "$rc" -eq 0 ]] && { [[ -s "$err" ]] || ! _survey_snapshot_pid_file "$out"; }; }; then
    echo "unexpected helper answer (exit $rc): $(wc -c < "$out" | tr -d ' ') byte(s) on stdout," \
      "$(wc -c < "$err" | tr -d ' ') on stderr" >&2
    rc=3
  fi
  rm -f -- "$out" "$err"
  return "$rc"
}

# ``_survey_snapshot_pid_file <file>``: 0 when the raw file is pid lines with at most one final newline (``123\n\n``
# or a NUL is malformed, #5800). ``read -d ''`` returns 1 at EOF with every byte kept, trailing newlines included.
_survey_snapshot_pid_file() {
  local raw="" lines=$'^[0-9]+(\n[0-9]+)*\n?$'
  if IFS= read -r -d '' raw < "$1"; then return 1; fi
  [[ "$raw" =~ $lines ]]
}

# ``_survey_snapshot_pids <var> <path>``: in an unlocked survey, set <var> to the snapshot's holders of <path> as
# ``lsof -F p`` records (``p<pid>`` lines, empty for none) and return 0. Return 1, <var> untouched, when this is not
# such a survey or the snapshot cannot answer (said on stderr): the caller walks the slot itself, as before.
_survey_snapshot_pids() {
  _survey_reads_snapshot || return 1
  local __ssp_out __ssp_diag __ssp_rc=0
  _worktree_capture __ssp_out __ssp_diag _survey_snapshot_raw "$2" || __ssp_rc=$?
  # Only the helper's documented answers count: exit 1 with no byte at all, or exit 0 with pid lines and no byte
  # on stderr (counted raw by _survey_snapshot_raw). Anything else (an interpreter that died with exit 1 and a traceback included) walks the slot.
  local __ssp_pids=$'^[0-9]+(\n[0-9]+)*$'
  if [[ -n "$__ssp_diag" ]] || ! { [[ "$__ssp_rc" -eq 1 && -z "$__ssp_out" ]] \
       || [[ "$__ssp_rc" -eq 0 && "$__ssp_out" =~ $__ssp_pids ]]; }; then
    echo "worktree-claim: the shared survey snapshot did not answer for '$2' (exit $__ssp_rc): ${__ssp_diag:-$__ssp_out}; walking that slot with its own lsof +D instead." >&2
    return 1
  fi
  printf -v "$1" '%s' "$(printf '%s\n' "$__ssp_out" | sed -n 's/^\([0-9][0-9]*\)$/p\1/p')"
}

# Called in place by _live_cwd_lsof_probe (scope: wt_path, __r__live_cwd_lsof_probe). Returns 0 having set the
# probe's answer (0 holder, 1 none) from the snapshot; 1 when the snapshot does not answer.
_survey_snapshot_answers() {
  local holders=""
  _survey_snapshot_pids holders "$wt_path" || return 1
  if [[ -n "$holders" ]]; then __r__live_cwd_lsof_probe=0; else __r__live_cwd_lsof_probe=1; fi
  return 0
}
