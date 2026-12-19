# shellcheck shell=bash
# gc_worktree_verdict.sh, part 1 of 2: the main checkout, the default ref and the PR-state verdicts that authorise a removal.
# Sourced by gc_worktree_verdict.sh in file order (split for the size cap, #1489); not executable on its own.

# Result of the last ``resolve_main_checkout``: the primary checkout path, or
# the literal ``BARE``. Published as a global for the same reason
# ``FIRST_WORKTREE`` is -- a path that ends in a newline cannot survive a
# command substitution.
MAIN_CHECKOUT=""

resolve_main_checkout() {
  local main rc=0
  # NUL-delimited, like every other read of this stream. Line-delimited
  # porcelain plus awk truncated a primary checkout whose path contains a
  # NEWLINE -- ``/tmp/we\nird`` resolved to ``/tmp/we``, which then matched no
  # candidate, so under --reap-merged-commits the PRIMARY checkout itself was
  # reported reclaimable and handed to ``git worktree remove`` (review of
  # hstack#1597). Fixing the candidate parser while leaving this one
  # line-based moved the defect rather than removing it.
  _first_worktree_or_bare || rc=$?
  # Read from the global, NOT a command substitution: see FIRST_WORKTREE.
  main="$FIRST_WORKTREE"
  if [ "$rc" -ne 0 ] || [ -z "$main" ]; then
    warn main-checkout-unresolved "$REPO_ROOT" \
      "git worktree list named no main working tree (rc=$rc), so the primary checkout could not be established and no removal is authorised; the worktree-list capture above says why"
    return 1
  fi
  MAIN_CHECKOUT="$main"
  # An EXPLICIT success return, not a trailing test. With the printf gone this
  # test became the function last statement, so every non-BARE checkout -- the
  # ordinary case -- returned 1 and the caller die-d on a resolution that had
  # in fact succeeded.
  return 0
  # NOT printed. ``$( )`` strips trailing newlines, so the only caller
  # (``PRIMARY="$(resolve_main_checkout)"``) undid the byte-exactness this
  # function had just established -- the same defect one level up (review of
  # hstack#1597). Publishing through MAIN_CHECKOUT removes the class.
}

# Remote default branch, e.g. ``origin/main``. Empty when it cannot be resolved,
# which makes every ancestry question UNDETERMINED rather than guessing a name.
#
# The two ways of failing are NOT the same fact and are reported differently.
# ``symbolic-ref --quiet`` exits 1 for a remote HEAD that is simply ABSENT --
# ordinary in a fresh clone or a mirror -- and 128 for an OPERATIONAL failure
# such as an unreadable ref store, otherwise indistinguishable from the first.
resolve_default_ref() {
  local ref rc=0 errfile
  errfile="$(scratch_file)"
  ref="$(git -C "$REPO_ROOT" symbolic-ref --quiet refs/remotes/origin/HEAD 2>"$errfile")" || rc=$?
  if [ "$rc" -eq 0 ]; then
    rm -f "$errfile"
    printf '%s\n' "${ref#refs/remotes/}"
    return 0
  fi
  if [ "$rc" -eq 1 ]; then
    log "no refs/remotes/origin/HEAD in $REPO_ROOT: the remote default branch is not known locally, so ancestry questions answer UNDETERMINED"
  else
    warn default-ref-unreadable "$REPO_ROOT" \
      "git symbolic-ref refs/remotes/origin/HEAD failed operationally (rc=$rc): $(tr '\n' ' ' <"$errfile")"
  fi
  rm -f "$errfile"
  return 0
}

# 0 = the commit is provably contained in the remote default branch, 1 = provably
# NOT contained, 2 = UNDETERMINED. A missing object, an unresolvable ref or a
# permission error is not "not contained": both keep the worktree, so collapsing
# them would let a sweep that could not decide exit 0.
commit_on_default_state() {
  local commit="$1" subject="$2" rc=0 errfile
  if [ -z "$DEFAULT_REF" ]; then
    warn ancestry-undetermined "$subject" "refs/remotes/origin/HEAD is not known locally, so the base branch cannot be resolved"
    return 2
  fi
  errfile="$(scratch_file)"
  git -C "$REPO_ROOT" merge-base --is-ancestor "$commit" "$DEFAULT_REF" 2>"$errfile" || rc=$?
  if [ "$rc" -gt 1 ]; then
    warn ancestry-undetermined "$subject" "git merge-base --is-ancestor $commit $DEFAULT_REF failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rc=2
  fi
  rm -f "$errfile"
  return "$rc"
}

# The commit checked out in a worktree, or 1 having WARNED.
worktree_head() {
  local path="$1" head rc=0 errfile
  errfile="$(scratch_file)"
  head="$(git -C "$path" rev-parse --verify HEAD 2>"$errfile")" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn head-unreadable "$path" "git rev-parse --verify HEAD failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rm -f "$errfile"
    return 1
  fi
  rm -f "$errfile"
  printf '%s' "$head"
}

# 0 = provably on base, 1 = provably not, 2 = UNDETERMINED.
worktree_on_base_state() {
  local path="$1" head
  head="$(worktree_head "$path")" || return 2
  AUTHORIZED_HEAD="$head"
  commit_on_default_state "$head" "$path"
}

# Reduces the FULL PR list for one branch to a single verdict, one
# "<state><TAB><head>" row per PR on stdin. Sets PR_STATE and PR_HEAD.
#
# EVERY row is read, not just the first. A branch can carry more than one pull
# request -- an OPEN one against a release base and an older CLOSED one against
# the default base is an ordinary shape -- and ``gh`` orders by creation, not by
# relevance, so taking row 0 let a CLOSED PR whose head matches the checkout
# authorise a removal while an OPEN PR sat behind it. An OPEN PR anywhere is a
# VETO: a later row cannot withdraw it. An unrecognised state leaves PR_STATE at
# QUERY_FAILED, keeping the worktree and marking the sweep incomplete.
# PR_STATE/PR_HEAD/PR_FINISHED_AT when no row was OPEN: NO_PR for zero rows ($1),
# else the NEWEST-finished row's state $2, head $3, finish time $4 (hstack#4360) and PR number $5 (hstack#6247).
_set_closed_pr_result() {
  if [ "$1" -eq 0 ]; then
    PR_STATE=NO_PR
    PR_HEAD=""
    PR_FINISHED_AT=0
    PR_NUMBER=""
    return 0
  fi
  PR_STATE="$2"
  PR_HEAD="$3"
  PR_FINISHED_AT="$4"
  PR_NUMBER="$5"
}

# The after-merge grace is judged from the NEWEST finish time (merged or closed)
# among the branch's closed PRs, never from the first row: ``gh`` orders by
# CREATION, so an older PR finished minutes ago listed behind a newer-created PR
# finished weeks ago let the weeks-old time free a tree the 1 h grace still
# protected. A row whose time cannot be read makes the whole answer 0
# (unreadable), which the caller keeps.
# Folds one closed row ($1 state, $2 head, $3 finish time, $4 PR number) into the newest-so-far
# kept in _BEST_*; a time that is not a positive integer marks the set unreadable.
_keep_newest_closed() {
  local finished="$3"
  case "$finished" in ''|*[!0-9]*|0) _CLOSED_UNREADABLE=1; finished=0 ;; esac
  if [ "$_CLOSED_ROWS" -eq 0 ] || [ "$finished" -gt "$_BEST_FINISHED" ]; then
    _BEST_STATE="$1"
    _BEST_HEAD="$2"
    _BEST_FINISHED="$finished"
    _BEST_NUMBER="$4"
  fi
  _CLOSED_ROWS=$((_CLOSED_ROWS + 1))
}

reduce_pr_rows() {
  local branch="$1" state head finished number
  _CLOSED_ROWS=0 _CLOSED_UNREADABLE=0 _BEST_STATE="" _BEST_HEAD="" _BEST_FINISHED=0 _BEST_NUMBER=""
  PR_STATE=QUERY_FAILED
  PR_HEAD=""
  PR_NUMBER=""
  PR_FINISHED_AT=0
  while IFS=$'\t' read -r state head finished number; do
    [ -n "$state" ] || continue
    case "$state" in
      MERGED|CLOSED|OPEN) ;;
      *)
        warn pr-state-unexpected "$branch" \
          "gh pr list returned an unexpected state (observed: $state; expected MERGED, CLOSED or OPEN)"
        return 0
        ;;
    esac
    if [ "$state" = "OPEN" ]; then
      PR_STATE=OPEN
      PR_HEAD="$head"
      PR_NUMBER="$number"
      return 0
    fi
    _keep_newest_closed "$state" "$head" "$finished" "$number"
  done
  [ "$_CLOSED_UNREADABLE" -eq 0 ] || _BEST_FINISHED=0
  _set_closed_pr_result "$_CLOSED_ROWS" "$_BEST_STATE" "$_BEST_HEAD" "$_BEST_FINISHED" "$_BEST_NUMBER"
  return 0
}

# How many PRs are asked for in one page. ``gh pr list`` defaults to THIRTY and
# says nothing when it truncates, so the default turned "no OPEN PR in the first
# 30 rows" into "no OPEN PR" -- the same deletion the row-0 bug caused, reached
# by truncation instead of by indexing. The limit is paired with the detection
# below rather than trusted to be big enough.
GC_PR_LIST_LIMIT=200

# Sets PR_STATE to MERGED, CLOSED, OPEN, NO_PR or QUERY_FAILED, and PR_HEAD to
# the commit that PR was about (empty when unknown). An auth, network, permission
# or API failure is QUERY_FAILED -- never NO_PR, which the caller would read as a
# genuine "this branch has no pull request".
#
# The ``--jq`` filter emits one row per PR and the VERDICT is computed here
# rather than in the filter: choosing between the rows is the decision that
# authorises a deletion, so it belongs in code that is read and tested as such.
#
# A FULL page is an unknown answer, not an empty one: whether more rows exist is
# exactly what this run cannot see, and an OPEN PR outside the page would read as
# its absence. The verdict becomes QUERY_FAILED -- worktree kept, sweep
# INCOMPLETE -- the same fail-closed answer an unrecognised state gets. An OPEN
# row already found is NOT overridden: rows beyond a veto cannot withdraw it.
classify_pr_state() {
  local branch="$1" rowsfile rc=0 errfile rows_seen
  PR_STATE=QUERY_FAILED
  PR_HEAD=""
  PR_NUMBER=""
  errfile="$(scratch_file)"
  rowsfile="$(scratch_file)"
  gh pr list --repo "$SLUG" --head "$branch" --state all \
    --limit "$GC_PR_LIST_LIMIT" \
    --json state,headRefOid,mergedAt,closedAt,number \
    --jq '.[] | .state + "\t" + (.headRefOid // "") + "\t" + ((.mergedAt // .closedAt // "") | if . == "" then "0" else (fromdateiso8601 | tostring) end) + "\t" + (.number | tostring)' \
    >"$rowsfile" 2>"$errfile" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn pr-query-failed "$branch" "gh pr list failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rm -f "$errfile" "$rowsfile"
    return 0
  fi
  rm -f "$errfile"
  # ``awk`` rather than ``wc -l``: a final row with no trailing newline would be
  # undercounted, and undercounting is what hides a truncated page.
  rows_seen="$(awk 'END {print NR}' "$rowsfile")" || rows_seen=""
  case "$rows_seen" in
    ''|*[!0-9]*) rows_seen="$GC_PR_LIST_LIMIT" ;;  # uncountable == cannot rule truncation out
  esac
  reduce_pr_rows "$branch" <"$rowsfile"
  rm -f "$rowsfile"
  if [ "$PR_STATE" != "OPEN" ] && [ "$rows_seen" -ge "$GC_PR_LIST_LIMIT" ]; then
    warn pr-list-truncated "$branch" \
      "gh pr list returned $rows_seen row(s) for a limit of $GC_PR_LIST_LIMIT, so the page is FULL and whether an OPEN pull request exists beyond it cannot be known; refusing to read a truncated list as an absence of open PRs"
    PR_STATE=QUERY_FAILED
    PR_HEAD=""
    PR_NUMBER=""
  fi
}

# How many commits one page of ``pulls/<n>/commits`` carries, and how many pages are read. GitHub lists at most 250
# commits per PR (GC_PR_COMMITS_API_LIMIT), so three pages of 100 cover every list it returns; a third page still FULL,
# or a list AT the cap (a PR of 251 commits returns 100, 100 and 50 rows), cannot be ruled complete (#6253 review).
GC_PR_COMMITS_PER_PAGE=100
GC_PR_COMMITS_MAX_PAGES=3
GC_PR_COMMITS_API_LIMIT=250

# Is commit $2 one of the commits of the MERGED pull request $1 (hstack#6247)? A squash merge never puts the PR's
# commits on the base, so a slot left at an EARLIER commit of its PR (later ones pushed from another checkout) is
# proven pushed only by this list. 0 = it is one of them, 1 = it is not (or $1 names no PR number), 2 = the list could
# not be read in full or reached the cap: UNDETERMINED, never a yes, even with a match on a page read before a failed
# one. $3 names the worktree.
pr_commits_state() {
  local number="$1" head="$2" path="$3" rowsfile rc=0
  case "$number" in ''|*[!0-9]*) return 1 ;; esac
  rowsfile="$(scratch_file)"
  _scan_pr_commit_pages "$number" "$head" "$path" "$rowsfile" || rc=$?
  rm -f "$rowsfile"
  return "$rc"
}

# The page loop of ``pr_commits_state``; $4 is its scratch file. Same answers.
_scan_pr_commit_pages() {
  local number="$1" head="$2" path="$3" rowsfile="$4" page=1 rows="" total=0 found=1 rc
  while [ "$page" -le "$GC_PR_COMMITS_MAX_PAGES" ]; do
    _fetch_pr_commits_page "$number" "$page" "$rowsfile" "$path" || return 2
    rc=0
    grep -Fxq -- "$head" "$rowsfile" || rc=$?
    [ "$rc" -le 1 ] || { warn pr-query-failed "$path" "could not search page $page of the commits of PR #$number for $head (grep rc=$rc)"; return 2; }
    [ "$rc" -eq 1 ] || found=0
    rows="$(awk 'END {print NR}' "$rowsfile")" && [[ "$rows" =~ ^[0123456789]+$ ]] \
      || { warn pr-query-failed "$path" "could not count the rows of page $page of the commits of PR #$number (read '$rows')"; return 2; }
    total=$((total + rows))
    if [ "$rows" -lt "$GC_PR_COMMITS_PER_PAGE" ]; then
      [ "$total" -lt "$GC_PR_COMMITS_API_LIMIT" ] && return "$found"
      warn pr-commits-truncated "$path" "pull request #$number returned $total commits, GitHub's $GC_PR_COMMITS_API_LIMIT-commit endpoint cap, so the list cannot be ruled complete for $head"
      return 2
    fi
    page=$((page + 1))
  done
  warn pr-commits-truncated "$path" "pull request #$number lists more than $((GC_PR_COMMITS_PER_PAGE * GC_PR_COMMITS_MAX_PAGES)) commits, so whether $head is one of them cannot be known"
  return 2
}

# Page $2 of the commit shas of PR $1 into file $3 (worktree $4 in diagnostics). 0 = read, 2 = the call failed (WARNED).
_fetch_pr_commits_page() {
  local number="$1" page="$2" out="$3" path="$4" errfile rc=0
  errfile="$(scratch_file)"
  gh api "repos/$SLUG/pulls/$number/commits?per_page=$GC_PR_COMMITS_PER_PAGE&page=$page" --jq '.[].sha' \
    >"$out" 2>"$errfile" || rc=$?
  if [ "$rc" -ne 0 ]; then
    warn pr-query-failed "$path" "gh api repos/$SLUG/pulls/$number/commits page $page failed (rc=$rc): $(tr '\n' ' ' <"$errfile")"
    rc=2
  fi
  rm -f "$errfile"
  return "$rc"
}

# Does the PR verdict speak for the commit checked out HERE?
#
# ``gh pr list --head <branch>`` keeps answering MERGED for a branch forever, so
# a branch REUSED for new local work still returns its historical merged PR --
# and the new, unpushed commit would be deleted on the authority of a PR that
# never contained it. Only the PR head itself, or (MERGED only) containment in
# the base branch, is evidence that removing this directory destroys nothing.
#
# 0 = authorised, 1 = the verdict does not speak for this commit, 2 =
# UNDETERMINED. Both non-zero answers keep the worktree, but only 2 makes the
# sweep INCOMPLETE, so "verified, and the answer is no" and "the verification
# could not be performed" are kept apart or the collector exits 0 on a question it
# never answered. A PR with no ``headRefOid`` (seen on CLOSED PRs whose branch is
# gone) is the second case. Containment in the base is checked FIRST for MERGED:
# positive proof, and it needs no PR head.
pr_authorizes_removal() {
  local path="$1" head onbase=0
  head="$(worktree_head "$path")" || return 2
  # The commit this verdict is ABOUT; the locked removal re-checks it (gc_worktree_locked.sh).
  AUTHORIZED_HEAD="$head"
  if [ -n "$PR_HEAD" ] && [ "$head" = "$PR_HEAD" ]; then
    return 0
  fi
  if [ "$PR_STATE" = "MERGED" ]; then
    commit_on_default_state "$head" "$path" || onbase=$?
    [ "$onbase" -eq 0 ] && return 0
    [ "$onbase" -eq 2 ] && return 2
    onbase=0
    pr_commits_state "$PR_NUMBER" "$head" "$path" || onbase=$?
    [ "$onbase" -eq 0 ] && return 0
    [ "$onbase" -eq 2 ] && return 2
  fi
  if [ -z "$PR_HEAD" ]; then
    warn pr-head-missing "$path" "the PR list returned no head commit, so the verdict cannot be tied to $head"
    return 2
  fi
  return 1
}

# The three decisions below turn the answers above into a verdict for ONE
# worktree -- the reason this file rather than the driver authorises a removal.
# They run in the driver shell and record their keeps through the driver
# ``note_kept``, which is why a keep can never be lost in a subshell.

# 0 = removal is authorised for this checkout, 1 = a keep was recorded.
authorize_or_keep() {
  local path="$1" branch="$2" auth=0
  pr_authorizes_removal "$path" || auth=$?
  [ "$auth" -eq 0 ] && return 0
  if [ "$auth" -eq 2 ]; then
    note_kept undetermined "$path" "$branch"
  else
    note_kept commit-unverified "$path" "$branch"
  fi
  return 1
}

# A detached HEAD has no branch, so there is no PR to look up. A branch is looked up by name, then by the commit
# checked out at $3 when the name has none (gc_worktree_verdict-commit.sh).
resolve_pr_state() {
  # consider_after_merge already asked GitHub for this branch (gc_worktree_aftermerge.sh).
  if [ "$PR_PRERESOLVED" -eq 1 ] && [ "$1" -eq 0 ]; then
    PR_PRERESOLVED=0
    return 0
  fi
  if [ "$1" -eq 1 ]; then
    PR_STATE="NO_PR"
    PR_HEAD=""
    return 0
  fi
  classify_worktree_pr "$3" "$2"
}

# No PR to read. Sets VERDICT and returns 0 only when ancestry is POSITIVE proof
# the checkout carries nothing unique; otherwise records the keep and returns 1.
no_pr_verdict() {
  local path="$1" branch="$2" detached="$3" onbase=0
  if [ "$REAP_COMMITS" -eq 1 ]; then
    worktree_on_base_state "$path" || onbase=$?
    if [ "$onbase" -eq 0 ]; then
      skipped_merged_commit=$((skipped_merged_commit + 1))
      VERDICT="ON-BASE"
      return 0
    fi
    if [ "$onbase" -eq 2 ]; then
      note_kept undetermined "$path" "$branch"
      return 1
    fi
  fi
  if [ "$detached" -eq 1 ]; then
    note_kept detached "$path" "$branch"
  else
    note_kept no-pr "$path" "$branch"
  fi
  return 1
}
