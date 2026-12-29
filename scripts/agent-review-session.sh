#!/usr/bin/env bash
# The review job's side of the session reviews (docs/session-review.md).
#
# The review script fetches THIS file from main by commit id and runs it as a child process, one step at a time:
#
#   agent-review-session.sh check  <home>                          before the reuse of an earlier verdict
#   agent-review-session.sh merge  <home> <verdict.json> <name>    after the reviewers, before the later-HIGH rule
#   agent-review-session.sh finish <home> <verdict.json> <name>    just before the verdict comment is rendered
#
# A step answers in files under <home>, never through its exit status alone:
#
#   state.json    what the check found, for the later steps; without it they do nothing
#   accept.json   the session verdict, when it decides
#   no-reuse      present: an earlier verdict on this head must not be posted again
#   originals.json  the findings of the trackers the change repairs, where session_review_originals.py exists
#   earlier.txt   earlier session findings a server reviewer grades
#   merged.json   the verdict of the server reviewer with the session's blocking findings added
#
# No file means "review as today". With the mode off (or no `review.session` on main) a step prints nothing and
# writes nothing. Everything it runs comes from main's commit SESSION_REVIEW_MAIN, never from the checkout.
#
# Environment: SESSION_REVIEW_MAIN, GH_TOKEN, GITHUB_REPOSITORY, PR_NUMBER, REVIEW_SHA; optional
# SESSION_REVIEW_CHECKOUT (default: the current directory), whose git objects are read, never written, and
# SESSION_REVIEW_PYTHON (default: python3), which runs session_review_originals.py.

set -euo pipefail

# Loaded together or not at all: a step never runs with a part of them.
SESSION_REVIEW_MODULES=(
  session_review_git session_review_context session_review_brief session_review_policy session_review_records
  session_review_reach session_review_extract session_review_github session_review_lent session_review_answer
  session_review_check session_review_check_log session_review_check_repo session_review_check_tests
  session_review_draw session_review_merge session_review_unposted session_review_scene session_review_doubt
  session_review_comments session_review_proof session_review_standing fast_platform_rule
)

session_log() { echo "[agent-review] session review: $*"; }

# Git with no configuration but the bare repository's own, and the job token in the environment only: never in an
# argument, never in a file.
session_git() {
  local basic
  basic="$(printf 'x-access-token:%s' "${GH_TOKEN:-}" | base64 | tr -d '\n')"
  GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0 GIT_CONFIG_COUNT=1 \
    GIT_CONFIG_KEY_0="http.https://github.com/.extraheader" GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $basic" \
    git --git-dir="$SESSION_REVIEW_BARE" "$@"
}

# The mode on main, or nothing. Read before anything is fetched, so `off` costs one API answer.
session_mode() {
  gh api -H "Accept: application/vnd.github.raw" \
    "repos/$GITHUB_REPOSITORY/contents/.hstack.yaml?ref=$SESSION_REVIEW_MAIN" | awk '
      /^[^ #]/ { review = ($1 == "review:"); session = 0; next }
      review && /^  [^ #]/ { session = ($1 == "session:"); next }
      session && /^    mode:/ { gsub(/["\047]/, "", $2); mode = $2 }
      END { print mode }'
}

# A scratch bare repository that reads the checkout's objects and fetches what they lack, without file contents.
session_open_bare() {
  local checkout="${SESSION_REVIEW_CHECKOUT:-$PWD}" origin objects
  origin="$(git -C "$checkout" config --get remote.origin.url)"
  case "$origin" in
    "https://github.com/$GITHUB_REPOSITORY" | "https://github.com/$GITHUB_REPOSITORY.git" | /*) ;;
    *) session_log "the checkout's origin '$origin' is not $GITHUB_REPOSITORY"; return 1 ;;
  esac
  [[ -d "$SESSION_REVIEW_BARE" ]] && return 0
  git init -q --bare "$SESSION_REVIEW_BARE"
  objects="$(cd "$checkout" && cd "$(git rev-parse --git-path objects)" && pwd -P)"
  printf '%s\n' "$objects" >"$SESSION_REVIEW_BARE/objects/info/alternates"
  # Without the checkout's list of cut histories, git looks for the parents a shallow checkout never had.
  [[ ! -f "${objects%/objects}/shallow" ]] || cp "${objects%/objects}/shallow" "$SESSION_REVIEW_BARE/shallow"
  session_git remote add origin "$origin"
}

# <git fetch filter option> <commit>...: only what neither the checkout nor an earlier fetch has.
session_fetch() {
  local commit filter="$1"; shift
  for commit in "$@"; do
    [[ "$commit" =~ ^[0-9a-f]{40}$ ]] || { session_log "'$commit' is not a full commit id"; return 1; }
    session_git cat-file -e "$commit^{tree}" 2>/dev/null && continue
    session_git fetch -q --no-tags --depth=1 "$filter" origin "$commit"
  done
}

# Copy main's modules into a fresh folder. In hstack a script is a symlink to its template: the link is followed
# inside the commit, and a link that leaves it, or a missing module, refuses the whole load.
session_load_modules() {
  local name
  rm -rf "$1" && mkdir -p "$1"
  for name in "${SESSION_REVIEW_MODULES[@]}"; do
    session_read_main "scripts/$name.py" >"$1/$name.py" || return 1
  done
}

session_read_main() {
  local path="$1" entry kind hops=0
  while (( hops < 5 )); do
    entry="$(session_git ls-tree "$SESSION_REVIEW_MAIN" -- "$path")"
    kind="${entry%% *}"
    case "$kind" in
      100644 | 100755) session_git cat-file blob "$SESSION_REVIEW_MAIN:$path"; return ;;
      120000) path="$(session_link_target "$path")" || return 1 ;;
      *) session_log "main has no file '$path'" >&2; return 1 ;;
    esac
    hops=$((hops + 1))
  done
  session_log "main's '$1' is a chain of links" >&2
  return 1
}

session_link_target() {
  session_git cat-file blob "$SESSION_REVIEW_MAIN:$1" | python3 -I -c '
import posixpath, sys
target = posixpath.normpath(posixpath.join(posixpath.dirname(sys.argv[1]), sys.stdin.read()))
if target.startswith(("/", "../")):
    sys.exit(f"the link {sys.argv[1]} on main leaves the repository")
print(target)' "$1"
}

# One module as a program, isolated from the working directory and the environment's Python paths.
session_python() {
  local module="$1"; shift
  python3 -I -B -c '
import runpy, sys
sys.path.insert(0, sys.argv[1])
sys.argv = sys.argv[2:]
runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=False)' "$SESSION_REVIEW_HOME/modules" "$module" "$@"
}

# A cancelled job is killed before it removes its folder, some hundred MB each. No review runs three hours.
session_sweep() {
  find "${TMPDIR:-/tmp}" -maxdepth 1 -type d \( -name 'agent-review-session.*' \
    -o -name 'hstack-agent-review-session-review.*' \) -mmin +180 -exec rm -rf {} + \
    || session_log "not every folder an ended review left could be removed"
}

# A repository whose review script grades the findings of the trackers a change repairs has this program beside it.
session_tracker_findings() {
  local originals
  originals="$(dirname "${BASH_SOURCE[0]}")/session_review_originals.py"
  [[ ! -f "$originals" ]] || "${SESSION_REVIEW_PYTHON:-python3}" "$originals" "$SESSION_REVIEW_HOME"
}

# Main's settings, rules and reviewer, for the check.
session_read_rules() {
  mkdir -p "$SESSION_REVIEW_HOME/main"
  session_read_main .hstack.yaml >"$SESSION_REVIEW_HOME/main/hstack.yaml"
  # The files hstack renders into a repository: only a server reviewer decides on them. hstack itself has no such list.
  if [[ -n "$(session_git ls-tree "$SESSION_REVIEW_MAIN" -- .hstack-rendered-hashes.json)" ]]; then
    session_read_main .hstack-rendered-hashes.json >"$SESSION_REVIEW_HOME/main/rendered.json"
  fi
  session_read_main scripts/agent-review-prompt.md >"$SESSION_REVIEW_HOME/main/prompt.md"
  session_read_main .claude/agents/session-reviewer.md >"$SESSION_REVIEW_HOME/main/agent.md"
}

session_check() {
  local mode base_ref base
  mode="$(session_mode)"
  case "$mode" in
    "" | off) return 0 ;;
    shadow | low | on) ;;
    *) session_log "main's review.session.mode is '$mode', none of off, shadow, low, on"; return 1 ;;
  esac
  session_sweep
  session_open_bare
  base_ref="$(gh api "repos/$GITHUB_REPOSITORY/pulls/$PR_NUMBER" --jq .base.ref)"
  base="$(gh api "repos/$GITHUB_REPOSITORY/compare/$base_ref...$REVIEW_SHA?per_page=1" --jq .merge_base_commit.sha)"
  # The brief needs every file of the head and of its base; of main, only the files read below. In this order:
  # a server leaves out the contents it believes an earlier, filtered fetch brought.
  session_fetch --no-filter "$REVIEW_SHA" "$base"
  session_fetch --filter=blob:none "$SESSION_REVIEW_MAIN"
  printf '%s\n' "$base" >"$SESSION_REVIEW_HOME/base"
  session_read_rules
  session_load_modules "$SESSION_REVIEW_HOME/modules"
  session_tracker_findings
  session_python session_review_check "$SESSION_REVIEW_HOME"
}

main() {
  local step="${1:-}"
  SESSION_REVIEW_HOME="${2:?agent-review-session.sh: the working folder is missing}"
  SESSION_REVIEW_BARE="$SESSION_REVIEW_HOME/main.git"
  : "${SESSION_REVIEW_MAIN:?}" "${GITHUB_REPOSITORY:?}" "${PR_NUMBER:?}" "${REVIEW_SHA:?}"
  case "$step" in
    check) session_check ;;
    merge | finish)
      # Only a completed check leaves a state: without it (off, or a failed check) the review is today's.
      [[ -s "$SESSION_REVIEW_HOME/state.json" ]] || return 0
      session_python session_review_merge "$step" "$SESSION_REVIEW_HOME" "${@:3}" ;;
    *) echo "agent-review-session.sh: unknown step '$step' (check, merge or finish)" >&2; return 2 ;;
  esac
}

main "$@"
