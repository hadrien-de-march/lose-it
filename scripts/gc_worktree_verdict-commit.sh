# shellcheck shell=bash
# gc_worktree_verdict.sh, part 2 of 2: the PR of a worktree whose branch NAME has none, looked up by its COMMIT.
# Sourced by gc_worktree_verdict.sh in file order (split for the size cap, #1489); not executable on its own.

# Why (hstack#4476): ``gh pr list --head <branch>`` finds a PR only under the branch name it was opened from. A
# worktree that sits on a LOCAL branch (``worktree-home/<slot>``) whose commits were pushed to a PR head branch with
# a DIFFERENT name reads NO_PR, and a SQUASH-merged tip is not an ancestor of the base either, so such a tree was kept
# forever: measured 2026-11-17 on one consumer host, 7.9 GiB in 5 clean worktrees whose PRs were MERGED.
#
# So, ONLY when the branch name has no PR, the PR is looked up by the commit checked out in the worktree. The answer
# goes through the SAME identity rule as a PR found by name ("A BRANCH NAME IS NOT AN IDENTITY", the driver header):
# a removal is authorised only by a MERGED or CLOSED PR whose head IS this commit, after every keep test the driver
# runs. And stricter than by name, because a commit lookup also finds the PR that INTRODUCED a commit already on the
# base: a PR found this way speaks for the worktree only when EVERY closed PR it returns has this commit as its head.
# One that does not (a fresh slot at the base tip, an older commit of a longer PR) makes the answer NO_PR, the keep
# the worktree had before this lookup existed. An OPEN PR anywhere vetoes, as by name.
#
# Unpushed work cannot be reaped through this path: GitHub only knows commits that were pushed, and a PR head equal
# to the checked-out commit means that exact commit is on GitHub. A commit GitHub does not know answers HTTP 422
# "No commit found for SHA", which is read as NO_PR (kept, and not a problem: it is the ordinary state of local work).
# Every other failure is QUERY_FAILED (kept, counted, the sweep incomplete), never NO_PR.

# GitHub's maximum page for this endpoint. A FULL page is an unknown answer, exactly as in ``classify_pr_state``.
GC_COMMIT_PULLS_PER_PAGE=100

# One "<STATE><TAB><head sha><TAB><epoch finished><TAB><number>" row per PR, the shape ``reduce_pr_rows`` reads. The REST state is
# open/closed; a closed PR with merged_at is MERGED. Any other state passes through, so reduce_pr_rows refuses it.
GC_COMMIT_PULLS_JQ='.[] | (if .state == "open" then "OPEN" elif .state == "closed" then (if .merged_at then "MERGED" else "CLOSED" end) else (.state | tostring) end) + "\t" + (.head.sha // "") + "\t" + ((.merged_at // .closed_at // "") | if . == "" then "0" else (fromdateiso8601 | tostring) end) + "\t" + (.number | tostring)'

# The PR verdict for the worktree at $1 on branch $2: by branch name first, by commit only when the name has none.
# Sets PR_STATE, PR_HEAD and PR_FINISHED_AT as ``classify_pr_state`` does; counts each worktree the commit decided.
classify_worktree_pr() {
  local path="$1" branch="$2"
  classify_pr_state "$branch"
  [ "$PR_STATE" = "NO_PR" ] || return 0
  classify_pr_by_commit "$path" "$branch"
  case "$PR_STATE" in
    MERGED|CLOSED|OPEN) decided_by_commit=$((decided_by_commit + 1)) ;;
  esac
  return 0
}

# Writes the rows for commit $1 to file $3 ($2 names the worktree in diagnostics). 0 = rows written, 1 = GitHub does
# not know the commit (never pushed), 2 = the query failed and was WARNED.
_query_commit_pulls() {
  local head="$1" branch="$2" rowsfile="$3" errfile err rc=0
  errfile="$(scratch_file)"
  gh api "repos/$SLUG/commits/$head/pulls?per_page=$GC_COMMIT_PULLS_PER_PAGE" --jq "$GC_COMMIT_PULLS_JQ" \
    >"$rowsfile" 2>"$errfile" || rc=$?
  err="$(tr '\n' ' ' <"$errfile")"
  rm -f "$errfile"
  [ "$rc" -eq 0 ] && return 0
  case "$err" in
    *"No commit found for SHA: $head"*"(HTTP 422)"*) return 1 ;;
  esac
  warn pr-query-failed "$branch" "gh api repos/$SLUG/commits/$head/pulls failed (rc=$rc): $err"
  return 2
}

# The PR verdict for the commit checked out at $1. QUERY_FAILED unless the lookup produced an answer.
classify_pr_by_commit() {
  local path="$1" branch="$2" head rowsfile rc=0
  PR_STATE=QUERY_FAILED
  PR_HEAD=""
  PR_NUMBER=""
  PR_FINISHED_AT=0
  head="$(worktree_head "$path")" || return 0
  rowsfile="$(scratch_file)"
  _query_commit_pulls "$head" "$branch" "$rowsfile" || rc=$?
  case "$rc" in
    0) _reduce_commit_rows "$head" "$branch" "$rowsfile" ;;
    1) PR_STATE=NO_PR ;;
  esac
  rm -f "$rowsfile"
  return 0
}

# Reduces the rows in file $3 for commit $1 through ``reduce_pr_rows``, then refuses a full page and a closed answer
# that is not wholly about this commit (see the header).
_reduce_commit_rows() {
  local head="$1" branch="$2" rowsfile="$3" rows_seen agree=0
  rows_seen="$(awk 'END {print NR}' "$rowsfile")" || rows_seen=""
  case "$rows_seen" in
    ''|*[!0-9]*) rows_seen="$GC_COMMIT_PULLS_PER_PAGE" ;;  # uncountable == cannot rule truncation out
  esac
  reduce_pr_rows "$branch" <"$rowsfile"
  if [ "$PR_STATE" != "OPEN" ] && [ "$rows_seen" -ge "$GC_COMMIT_PULLS_PER_PAGE" ]; then
    warn pr-list-truncated "$branch" \
      "the commit lookup for $head returned $rows_seen row(s), a FULL page, so whether an OPEN pull request exists beyond it cannot be known"
    PR_STATE=QUERY_FAILED
    PR_HEAD="" PR_NUMBER=""
    return 0
  fi
  case "$PR_STATE" in MERGED|CLOSED) ;; *) return 0 ;; esac
  _commit_rows_all_headed_at "$head" "$branch" "$rowsfile" || agree=$?
  [ "$agree" -eq 0 ] && return 0
  PR_STATE=NO_PR
  [ "$agree" -eq 1 ] || PR_STATE=QUERY_FAILED
  PR_HEAD="" PR_NUMBER=""
  PR_FINISHED_AT=0
}

# 0 when every row in file $3 has commit $1 as its PR head, 1 when one does not (logged), 2 = unreadable (WARNED).
_commit_rows_all_headed_at() {
  local head="$1" branch="$2" rowsfile="$3" other rc=0
  other="$(awk -F '\t' -v h="$head" '$1 != "" && $2 != h {print ($2 == "" ? "none" : $2); exit}' "$rowsfile")" \
    || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn pr-query-failed "$branch" "the commit lookup rows for $head could not be read (awk rc=$rc)"
    return 2
  fi
  [ -z "$other" ] && return 0
  log "      commit lookup: a pull request containing $head has head $other, so no PR speaks for this commit ($branch)"
  return 1
}
