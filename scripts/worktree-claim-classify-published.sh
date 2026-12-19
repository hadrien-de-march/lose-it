# shellcheck shell=bash
# shellcheck source=worktree-claim-session.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-session.sh"
# worktree-claim-classify.sh, part 6 of 8: the merged-PR proof and the unpublished-commit probes (bounded remote git).
# Sourced by worktree-claim-classify.sh in file order (split for the size cap, #1489); not executable on its
# own.

# Run "$2..." for at most "$1" seconds; its stdout/stderr pass through.
# Exit 124 on timeout. The probes below run under the host-wide worktree
# mutex, so a hung network call must never be able to hold it. The call runs in
# its own session and its whole process group is killed, on timeout and after
# exit: killing only the direct child left its descendants holding the
# caller's $(...) pipe, so a 1 s bound held release (and the mutex) for the
# descendant's 30 s (main run 46215332360, 29/11).
_worktree_run_bounded() {
  python3 -c '
import os, signal, subprocess, sys
child = subprocess.Popen(sys.argv[2:], start_new_session=True)
def kill_group():
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
try:
    code = child.wait(timeout=float(sys.argv[1]))
except subprocess.TimeoutExpired:
    kill_group()
    child.wait()
    sys.exit(124)
kill_group()
sys.exit(128 - code if code < 0 else code)
' "$@"
}

# Where a PROVEN merged-PR head is remembered. A merge is permanent, so a
# positive answer never goes stale; a negative one is remembered for the
# current run only (_WORKTREE_MERGED_PR_PROOF_REFUTED_HEADS).
_worktree_merged_pr_proof_cache_file() {
  [[ -n "${LOCK_PREFIX:-}" ]] || return 1
  printf '%s\n' "${LOCK_PREFIX}-merged-pr-heads/$1"
}

# Ask the forge which MERGED-into-main PRs have "$2" as their head commit.
# Prints the matching head shas; non-zero when the forge could not answer.
_worktree_query_merged_pr_heads() {
  local slug="$1" head="$2"
  GH_PROMPT_DISABLED=1 _worktree_run_bounded \
    "${HSTACK_WORKTREE_MERGED_PR_PROOF_TIMEOUT_SECONDS:-10}" \
    gh api "repos/${slug}/commits/${head}/pulls" \
    --jq '.[] | select(.merged_at != null and .base.ref == "main") | .head.sha'
}

# Is HEAD EXACTLY the head commit of a pull request the forge reports MERGED
# into main?
#
#   0  PROVEN. Every commit reachable from HEAD and not from main was part of
#      that PR as merged, and the forge keeps it at ``refs/pull/<n>/head``, so
#      nothing here exists only in this worktree.
#   1  NOT proven -- for ANY reason (no ``gh``, offline, timeout, non-GitHub
#      remote, no such PR, PR open, PR merged elsewhere than main, a merged PR
#      whose head is a DIFFERENT commit). ``WORKTREE_MERGED_PR_PROOF_NOTE``
#      says which; the caller keeps its "unpublished" verdict.
#
# Equality is required, not ancestry: a local commit made AFTER the merge is
# not in the PR, and "HEAD descends from the PR head" would wave it through.
# Measured on lose-it 2026-10-06: 44 of the 51 full worktrees
# quarantined in one pool were of this shape -- HEAD equal to the head of a
# squash-merged PR, on a path main had since moved -- and the pool they filled
# took 13 minutes to size.
_worktree_head_is_a_merged_pr_head() {
  local wt_path="$1" head cache_file="" cache_rc=0 cache_err
  WORKTREE_MERGED_PR_PROOF_NOTE="merged-PR proof disabled (HSTACK_WORKTREE_MERGED_PR_PROOF=0)"
  [[ "${HSTACK_WORKTREE_MERGED_PR_PROOF:-1}" != "0" ]] || return 1
  WORKTREE_MERGED_PR_PROOF_NOTE="HEAD does not resolve"
  head="$(git -C "$wt_path" rev-parse --verify 'HEAD^{commit}' 2>/dev/null)" || return 1
  if cache_file="$(_worktree_merged_pr_proof_cache_file "$head")"; then
    cache_err="$(_worktree_merged_pr_proof_cache read "$cache_file" "$head" 2>&1)" || cache_rc=$?
    if [[ "$cache_rc" -eq 0 ]]; then
      WORKTREE_MERGED_PR_PROOF_NOTE="proven earlier (cached)"
      return 0
    elif [[ "$cache_rc" -ne 3 ]]; then
      echo "WARN: worktree-claim: ignoring the merged-PR proof cache for ${head}: $(printf '%s' "$cache_err" | _compact_diag); asking the forge." >&2
    fi
  fi
  _worktree_forge_says_merged_pr_head "$wt_path" "$head" || return 1
  WORKTREE_MERGED_PR_PROOF_NOTE="HEAD ${head} is the head of a PR merged into main"
  if [[ -n "$cache_file" ]] && ! cache_err="$(_worktree_merged_pr_proof_cache write "$cache_file" "$head" 2>&1)"; then
    echo "WARN: worktree-claim: the merged-PR proof for ${head} could not be recorded at '$cache_file' ($(printf '%s' "$cache_err" | _compact_diag)); the forge will be asked again." >&2
  fi
  return 0
}

# The live half of the proof above: 0 only when the forge answered and names
# "$2" as the head of a PR merged into main. Sets WORKTREE_MERGED_PR_PROOF_NOTE.
_worktree_forge_says_merged_pr_head() {
  local wt_path="$1" head="$2" remote_url slug answer query_rc=0 answer_diag
  WORKTREE_MERGED_PR_PROOF_NOTE="the forge already failed to answer in this run"
  [[ -z "${_WORKTREE_MERGED_PR_PROOF_UNAVAILABLE:-}" ]] || return 1
  # A "no" is remembered for THIS run only (the PR may merge later): one slot
  # is classified several times per run, each time under the host-wide mutex.
  WORKTREE_MERGED_PR_PROOF_NOTE="no PR merged into main has ${head} as its head"
  [[ " ${_WORKTREE_MERGED_PR_PROOF_REFUTED_HEADS:-} " != *" ${head} "* ]] || return 1
  WORKTREE_MERGED_PR_PROOF_NOTE="gh is not installed"
  command -v gh >/dev/null 2>&1 || return 1
  WORKTREE_MERGED_PR_PROOF_NOTE="origin is not a GitHub remote"
  remote_url="$(git -C "$wt_path" config --get remote.origin.url 2>/dev/null)" || return 1
  slug="$(_github_repo_from_remote_url "$remote_url")" || return 1
  _worktree_capture answer answer_diag _worktree_query_merged_pr_heads "$slug" "$head" || query_rc=$?
  if [[ "$query_rc" -eq 124 ]]; then
    _WORKTREE_MERGED_PR_PROOF_UNAVAILABLE=1
    WORKTREE_MERGED_PR_PROOF_NOTE="gh could not answer for ${head}: timed out after ${HSTACK_WORKTREE_MERGED_PR_PROOF_TIMEOUT_SECONDS:-10}s"
    return 1
  elif [[ "$query_rc" -ne 0 ]]; then
    _WORKTREE_MERGED_PR_PROOF_UNAVAILABLE=1
    WORKTREE_MERGED_PR_PROOF_NOTE="gh could not answer for ${head} (exit ${query_rc}): $(printf '%s' "$answer_diag" | _compact_diag)"
    return 1
  fi
  WORKTREE_MERGED_PR_PROOF_NOTE="no PR merged into main has ${head} as its head"
  if printf '%s\n' "$answer" | grep -Fxq -- "$head"; then return 0; fi
  _WORKTREE_MERGED_PR_PROOF_REFUTED_HEADS="${_WORKTREE_MERGED_PR_PROOF_REFUTED_HEADS:-} ${head}"
  return 1
}

# Trusted access to the proof cache: ``read|write <file> <head>``.
#   0 ok; 3 (read) no cache yet; 1 refused, the reason on stderr.
# The cache has a predictable name under a shared temp dir, so a path that
# merely EXISTS proves nothing: the directory must be a real directory of this
# user that group/other cannot write, and the file a regular file of this user
# whose content IS the head sha. Anything else is refused, never trusted.
_worktree_merged_pr_proof_cache() {
  python3 -c '
import os, stat, sys
op, path, head = sys.argv[1:4]
parent, uid = os.path.dirname(path), os.geteuid()
try:
    if op == "write":
        os.makedirs(parent, mode=0o700, exist_ok=True)
    st = os.lstat(parent)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) & 0o022:
        sys.exit(f"{parent} is not a directory of uid {uid} closed to group/other writes")
    if op == "write":
        tmp = f"{path}.{os.getpid()}.tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w") as handle:
            handle.write(head + "\n")
        os.replace(tmp, path)
        sys.exit(0)
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
        sys.exit(f"{path} is not a regular file of uid {uid}")
    with open(path, encoding="utf-8") as handle:
        if handle.read().strip() != head:
            sys.exit(f"{path} does not record {head}")
except FileNotFoundError:
    sys.exit(3 if op == "read" else "the cache path vanished while it was written")
except OSError as exc:
    sys.exit(str(exc))
' "$@"
}

# 0 (and the diagnostic set) in clean's locked step: a missing proof is no proof, so the caller answers unprovable (2).
_worktree_locked_step_without_ref_proof() {
  [[ "${CLEAN_LOCKED_STEP:-0}" -eq 1 ]] || return 1
  _set_unpublished_probe_error "${WORKTREE_UNPUBLISHED_COMMITS_ERROR:+$WORKTREE_UNPUBLISHED_COMMITS_ERROR; }no remote-tracking ref holds HEAD for $1 under the claim mutex; repeat the unlocked survey"
}

_worktree_has_unpublished_commits() {
  local wt_path="${1:-}" unpublished_count_diag
  WORKTREE_UNPUBLISHED_COMMITS_ERROR=""
  [[ -n "$wt_path" && -d "$wt_path" ]] || return 1
  [[ -d "$wt_path/.git" || -f "$wt_path/.git" ]] || return 1

  if ! git -C "$wt_path" rev-parse --verify HEAD >/dev/null 2>&1; then
    return 1
  fi
  # Fail closed: if origin/main can't be resolved (fresh worktree, pruned
  # ref, transient fetch gap, non-main default branch), we don't KNOW
  # whether the worktree has unpublished commits -- we just couldn't check.
  # Returning 0 (the previous behaviour) made callers treat the worktree
  # as "safe to clean" and could delete a worktree that still held local
  # work. Surface the gap loudly via WORKTREE_UNPUBLISHED_COMMITS_ERROR
  # and return 2 so the reclaim/release path quarantines instead of
  # cleaning. (hstack#283 -- canonical bug surfaced by QTP #1646 review.)
  if ! git -C "$wt_path" rev-parse --verify origin/main >/dev/null 2>&1; then
    WORKTREE_UNPUBLISHED_COMMITS_ERROR="missing published baseline origin/main; cannot probe for unpublished commits -- refusing to assume the worktree is clean"
    return 2
  fi

  local unpublished_count
  if ! _worktree_capture unpublished_count unpublished_count_diag git -C "$wt_path" rev-list --count origin/main..HEAD; then
    WORKTREE_UNPUBLISHED_COMMITS_ERROR="$(
      printf '%s\n' "$unpublished_count_diag" | tr '\n' ';' | sed -E 's/[[:space:]]+/ /g; s/;[[:space:]]*$//'
    )"
    return 2
  fi
  [[ "$unpublished_count" =~ ^[0-9]+$ ]] || { WORKTREE_UNPUBLISHED_COMMITS_ERROR="invalid integer count from git rev-list: $unpublished_count"; return 2; }
  [[ ! "$unpublished_count" =~ ^0+$ ]] || return 1

  # ANCESTRY IS NOT THE QUESTION: a squash merge rewrites the work into a NEW commit, so the branch tip is never
  # an ancestor of main and ``rev-list --count origin/main..HEAD`` stays >= 1 for the whole life of the worktree; a
  # flag-less ``release`` would then refuse FOREVER and drain the pool (lose-it 2026-09-10). A non-zero
  # count is only a REASON TO LOOK; the verdict is whether the work is IN main, decided by CONTENT below.
  local content_status=0
  _worktree_own_paths_still_differ "$wt_path" || content_status=$?
  # In main by content, or (clean's locked step) a remote-tracking ref holds HEAD.
  [[ "$content_status" -ne 1 ]] && ! _clean_head_in_remote_tracking "$wt_path" || return 1
  # Locked step, no ref proved HEAD: no forge or remote probe under the claim mutex.
  _worktree_locked_step_without_ref_proof "$wt_path" && return 2
  # CONTENT says "still differs" for a squash-merged branch as soon as main
  # moves on ONE path the branch touched -- the normal case in a busy repo --
  # so the forge is asked before the work is called unpublished. Only a
  # PROVEN merge changes the verdict; every other answer keeps it.
  [[ "$content_status" -eq 0 ]] && _worktree_head_is_a_merged_pr_head "$wt_path" && return 1

  # NOT IN MAIN IS NOT "UNPUBLISHED" EITHER -- an OPEN PR's branch is pushed.
  #
  # The content check answers "has this work LANDED", which is the wrong
  # question for a slot whose branch is a still-open PR: its commits are not in
  # main yet, but every one of them is on the remote, so removing the worktree
  # loses nothing. Measured on lose-it 2026-10-04: three slots
  # (claude-2, claude-fu-12597, claude-12625) holding pushed open-PR branches,
  # HEAD == origin/<branch>, each refused release with "unpublished commits";
  # agents fell back to ``--quarantine-on-refusal``, which filed incidents for
  # work that was already safe AND kept the worktree on disk -- on a host that
  # hit ENOSPC that day. Ask the second question: is HEAD published to its OWN
  # remote branch, read LIVE (see ``_worktree_head_published_to_remote``).
  _worktree_unpublished_unless_pushed "$wt_path" "$content_status"
}

# Combine the content verdict (0 differs / 2 unprovable) with the remote
# publication verdict into ``_worktree_has_unpublished_commits``'s answer.
_worktree_unpublished_unless_pushed() {
  local wt_path="$1" content_status="$2"
  local content_error="$WORKTREE_UNPUBLISHED_COMMITS_ERROR" remote_status=0
  _worktree_head_published_to_remote "$wt_path" || remote_status=$?
  case "$remote_status" in
    0)
      # Published to the remote: safe regardless of the content verdict.
      WORKTREE_UNPUBLISHED_COMMITS_ERROR=""
      return 1
      ;;
    1)
      if [[ "$content_status" -eq 0 ]]; then
        return 0
      fi
      # The content probe could not answer and the remote does not hold HEAD:
      # keep the content probe's UNPROVABLE verdict and its diagnostic.
      WORKTREE_UNPUBLISHED_COMMITS_ERROR="$content_error"
      return 2
      ;;
    *)
      local remote_error="$WORKTREE_UNPUBLISHED_COMMITS_ERROR"
      if [[ -n "$content_error" ]]; then
        _set_unpublished_probe_error "$content_error; $remote_error"
      fi
      return 2
      ;;
  esac
}

# The remote-probe wall-clock bound, validated BEFORE any probe runs so that a
# bad setting is reported as itself and can never be read as a git exit code
# (``ls-remote --exit-code`` uses 2 for "no such ref").
_worktree_remote_probe_timeout() {
  local secs="${HSTACK_WORKTREE_REMOTE_PROBE_TIMEOUT_SECONDS:-30}"
  if ! [[ "$secs" =~ ^[1-9][0-9]*$ ]]; then
    printf "HSTACK_WORKTREE_REMOTE_PROBE_TIMEOUT_SECONDS='%s' is not a positive integer" "$secs"
    return 1
  fi
  printf '%s' "$secs"
}

# Run git under a wall-clock bound so a hung network probe (dead remote,
# stalled ssh, credential prompt) cannot wedge release/claim forever.
#
# A bare ``alarm`` + ``exec`` signals only git: an ssh (or GIT_SSH_COMMAND)
# child survives it and keeps the command-substitution pipe open, so the caller
# still blocks until that child exits. So git runs in its OWN process group,
# and at the deadline the WHOLE group is sent TERM then KILL and git is reaped
# before this returns 124 with a diagnostic naming the bound. The group is also
# killed after a normal exit so no stray descendant outlives the probe.
# Credential prompts are disabled: a prompt nobody answers is a hang.
#
#   <git's exit>  git finished;  124  timed out;  125  could not run git
_worktree_git_bounded() {
  local secs="$1"
  shift
  _worktree_run_bounded "$secs" git "$@"
}

# The same bound around a fetch that writes a shared remote-tracking ref: it runs through
# git-fetch-locked.sh (the clone's host fetch lock, a retry of a lost ref-lock race only, hstack#5742).
_worktree_fetch_bounded() {
  local secs="$1"
  shift
  _worktree_run_bounded "$secs" bash "$_wc_dir/git-fetch-locked.sh" "$@"
}

# _worktree_run_bounded <secs> <program> <args...>: the bounded runner behind both.
_worktree_run_bounded() {
  local secs="$1"
  shift
  GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/bin/echo SSH_ASKPASS=/bin/echo \
    perl -e '
      use POSIX ();
      my $secs = shift @ARGV;
      my $pid = fork();
      if (!defined $pid) { print STDERR "remote probe: fork failed: $!\n"; exit 125; }
      if ($pid == 0) {
        setpgrp(0, 0);
        exec { $ARGV[0] } @ARGV;
        print STDERR "remote probe: exec $ARGV[0] failed: $!\n";
        POSIX::_exit(125);
      }
      setpgrp($pid, $pid);
      $SIG{ALRM} = sub {
        kill "TERM", -$pid; select(undef, undef, undef, 0.5);
        kill "KILL", -$pid; waitpid($pid, 0);
        print STDERR "remote probe timed out after ${secs}s (HSTACK_WORKTREE_REMOTE_PROBE_TIMEOUT_SECONDS): @ARGV; its process group was killed\n";
        exit 124;
      };
      alarm $secs;
      waitpid($pid, 0);
      my $status = $?; alarm 0; kill "KILL", -$pid;
      exit(($status & 127) ? 128 + ($status & 127) : $status >> 8);
    ' "$secs" "$@"
}

# Resolve the remote + ref a branch publishes to: the configured upstream
# (``branch.<b>.remote`` + ``branch.<b>.merge``), else ``origin`` +
# ``refs/heads/<b>`` for a branch pushed without ``-u``. Assigns the CALLER's
# ``pub_remote`` / ``pub_ref`` (bash dynamic scope, not a ``$(...)`` subshell,
# so the probe error survives); on failure sets the probe error and returns 2.
_worktree_branch_remote_ref() {
  local wt_path="$1" branch="$2" upstream remote remote_ref upstream_diag
  if ! _worktree_capture upstream upstream_diag git -C "$wt_path" for-each-ref \
      --format='%(upstream:remotename)%09%(upstream:remoteref)' \
      "refs/heads/$branch"; then
    _set_unpublished_probe_error "worktree '$wt_path': cannot read the upstream of branch '$branch': $upstream_diag"
    return 2
  fi
  remote="${upstream%%$'\t'*}"
  remote_ref="${upstream#*$'\t'}"
  if [[ -z "$upstream" || -z "$remote" || -z "$remote_ref" || "$remote" == "." ]]; then
    remote="origin"
    remote_ref="refs/heads/$branch"
  fi
  pub_remote="$remote"
  pub_ref="$remote_ref"
}

# Read the LIVE tip of ``<remote> <remote_ref>`` into the CALLER's ``pub_tip``.
# 0 read, 1 the remote has no such branch, 2 probe failure (error set).
_worktree_remote_tip() {
  local wt_path="$1" remote="$2" remote_ref="$3" secs="$4" ls_out rc=0 ls_out_diag
  _worktree_capture ls_out ls_out_diag _worktree_git_bounded "$secs" -C "$wt_path" ls-remote --exit-code -- "$remote" "$remote_ref" || rc=$?
  if [[ "$rc" -eq 2 ]]; then
    return 1 # the remote has no such branch: nothing of HEAD is published there
  elif [[ "$rc" -ne 0 ]]; then
    # The reason LEADS: _compact_diag elides the middle of a long message, and a
    # deep worktree path elided the reason itself on the CI runner.
    _set_unpublished_probe_error "cannot read remote branch '$remote_ref' on remote '$remote' (git ls-remote exit $rc) for worktree '$wt_path': $ls_out_diag"
    return 2
  fi
  # ``ls-remote`` patterns match on a path-component SUFFIX, so keep only the
  # line naming exactly this ref.
  local remote_tip
  remote_tip="$(printf '%s\n' "$ls_out" | awk -F '\t' -v ref="$remote_ref" '$2 == ref { print $1; exit }')"
  [[ -n "$remote_tip" ]] || return 1
  pub_tip="$remote_tip"
}

# Is ``head_sha`` the remote tip or an ancestor of it? Fetches the tip (into
# no ref) when its object is not local. 0 yes, 1 no, 2 probe failure.
_worktree_head_in_remote_tip() {
  local wt_path="$1" remote="$2" remote_ref="$3" secs="$4" head_sha="$5" remote_tip="$6"
  [[ "$remote_tip" != "$head_sha" ]] || return 0
  local out rc=0
  if ! git -C "$wt_path" cat-file -e "${remote_tip}^{commit}" 2>/dev/null; then
    out="$(_worktree_git_bounded "$secs" -C "$wt_path" fetch --refmap= --no-tags --no-write-fetch-head -- "$remote" "$remote_ref" 2>&1)" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
      _set_unpublished_probe_error "cannot fetch remote branch '$remote_ref' from '$remote' (tip $remote_tip) to decide ancestry (git fetch exit $rc) for worktree '$wt_path': $out"
      return 2
    fi
  fi
  out="$(git -C "$wt_path" merge-base --is-ancestor "$head_sha" "$remote_tip" 2>&1)" || rc=$?
  case "$rc" in
    0 | 1) return "$rc" ;;
    *)
      _set_unpublished_probe_error "worktree '$wt_path': cannot decide whether HEAD $head_sha is an ancestor of remote '$remote' '$remote_ref' tip $remote_tip (git merge-base exit $rc): $out"
      return 2
      ;;
  esac
}
