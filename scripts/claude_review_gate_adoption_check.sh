#!/usr/bin/env bash
# claude_review_gate_adoption_check.sh -- prove that a review script never invokes a Claude reviewer rung
# without a held slot of a founders' approval (programme claude-review-budget-2026-12, row 8; hstack#6573).
#
# Founders' decisions, 2026-12-16 (hstack#6573): every Claude rung runs last and only with the founders'
# approval, 20 reviews per approval; an unreadable ledger fails closed. The gate lives in each repository's
# review script, so a repository that runs its OWN review script proves it adopted the gate with this check.
#
# Usage:
#   claude_review_gate_adoption_check.sh <review script>...
#   claude_review_gate_adoption_check.sh --publish-repo <owner/name> --publish-sha <sha> \
#       --publish-script <path of the executed review script in that commit> --ledger <owner/name> <review script>...
#
# For each review script, and for each of the two refusals the approval helper can answer (10: no approval
# has reviews left; 11: unprovable), it runs the script in a scratch directory with:
#   * a PATH holding only the system tools the script needs and four stubs, so no real CLI is reachable:
#     codex and grok that fail every call, gh that records the verdict comment, and claude, the TRAP, which
#     records every call;
#   * a stub approval helper beside the script answering 10, then 11;
#   * a scrubbed environment (env -i) with a scratch HOME: no real credential reaches the run.
# A run PASSes only when the trap recorded no claude call, the verdict names both Claude rungs under the
# helper's marker (CLAUDE-REVIEW-APPROVAL-NEEDED or CLAUDE-REVIEW-APPROVAL-UNPROVABLE), and the verdict is
# INFRASTRUCTURE. It needs no credential and spends no review.
#
# With --publish-*, the result is set as the commit status `claude-review-gate-adoption` on that commit,
# description "pass script=<git blob sha of the executed review script> ledger=<ledger>" (or "fail ..."),
# which the hstack board's fleet_claude_gate row reads. The executed script must be one of the scripts
# checked, and its bytes must equal its blob in that commit. The board treats a status whose blob is not
# the current script's as stale.
#
# Exit: 0 every script passed (and the status was set); 1 a script failed; 2 a usage or setup error.
set -euo pipefail

readonly ADOPTION_CONTEXT="claude-review-gate-adoption"
readonly NEEDED_MARKER="CLAUDE-REVIEW-APPROVAL-NEEDED"
readonly UNPROVABLE_MARKER="CLAUDE-REVIEW-APPROVAL-UNPROVABLE"
readonly CLAUDE_ROTATION="codex grok claude claude2"
readonly REQUIRED_TOOLS="bash python3 jq git"
readonly ESSENTIAL_TOOLS="bash sh cat grep sed awk tr wc sort head tail date dirname basename env printf echo
mkdir mktemp rm cp mv chmod test [ uname pwd which python3 perl sleep kill git jq cut tee touch ls readlink
stat od xargs find diff cmp sha256sum shasum base64 seq expr true false id hostname"

PUBLISH_REPO=""
PUBLISH_SHA=""
PUBLISH_SCRIPT=""
LEDGER=""
SCRIPTS=()
FAILURES=()

die_usage() {
  printf 'claude_review_gate_adoption_check: %s\n' "$1" >&2
  printf 'usage: %s [--publish-repo <owner/name> --publish-sha <sha> --publish-script <path> --ledger <owner/name>] <review script>...\n' "$0" >&2
  exit 2
}

parse_args() {
  while (( $# )); do
    case "$1" in
      --publish-repo) PUBLISH_REPO="${2:-}"; shift 2 ;;
      --publish-sha) PUBLISH_SHA="${2:-}"; shift 2 ;;
      --publish-script) PUBLISH_SCRIPT="${2:-}"; shift 2 ;;
      --ledger) LEDGER="${2:-}"; shift 2 ;;
      -*) die_usage "unknown option '$1'" ;;
      *) SCRIPTS+=("$1"); shift ;;
    esac
  done
  validate_args
}

validate_args() {
  (( ${#SCRIPTS[@]} )) || die_usage "name at least one review script"
  local script
  for script in "${SCRIPTS[@]}"; do
    [[ -f "$script" ]] || die_usage "review script '$script' does not exist"
  done
  [[ -z "$PUBLISH_REPO$PUBLISH_SHA$PUBLISH_SCRIPT$LEDGER" ]] && return 0
  [[ "$PUBLISH_REPO" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || die_usage "--publish-repo must be owner/name, got '$PUBLISH_REPO'"
  [[ "$LEDGER" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]] || die_usage "--ledger must be owner/name, got '$LEDGER'"
  [[ "$PUBLISH_SHA" =~ ^[0-9a-f]{40}$ ]] || die_usage "--publish-sha must be a full commit sha, got '$PUBLISH_SHA'"
  [[ " ${SCRIPTS[*]} " == *" $PUBLISH_SCRIPT "* ]] || die_usage "--publish-script '$PUBLISH_SCRIPT' is not one of the scripts checked"
}

# real_tool <name> -- the first <name> on PATH outside a safety-wrapper directory (a wrapper re-dispatches
# through PATH and would re-enter the stub directory).
real_tool() {
  local name="$1" dir
  local IFS=:
  for dir in $PATH; do
    [[ "$dir" == *".safety-hooks/bin"* ]] && continue
    if [[ -x "$dir/$name" && ! -d "$dir/$name" ]]; then
      printf '%s\n' "$dir/$name"
      return 0
    fi
  done
  return 1
}

link_tools() {
  local bin="$1" name real
  for name in $ESSENTIAL_TOOLS; do
    real="$(real_tool "$name")" || continue
    [[ -e "$bin/$name" ]] || ln -s "$real" "$bin/$name"
  done
  for name in $REQUIRED_TOOLS; do
    [[ -e "$bin/$name" ]] || { printf 'claude_review_gate_adoption_check: %s is not installed; the review script needs it\n' "$name" >&2; exit 2; }
  done
}

write_executable() {
  printf '%s\n' "$2" > "$1"
  chmod 0755 "$1"
}

# A failing reviewer CLI: every call is recorded and fails, the model query included.
failing_cli_body() {
  printf '%s\n' '#!/usr/bin/env bash' \
    'printf "%s %s\n" "$(basename "$0")" "$*" >> "$ADOPTION_CALLS"' \
    'printf "internal error (adoption check stub)\n" >&2' \
    'exit 1'
}

# The trap: every claude call is recorded; it answers nothing usable.
claude_trap_body() {
  printf '%s\n' '#!/usr/bin/env bash' \
    'printf "claude %s\n" "$*" >> "$ADOPTION_CALLS"' \
    'printf "%s\n" "{\"verdict\":\"PASS\",\"findings\":[],\"redirect_to_hstack\":[]}"' \
    'exit 0'
}

# gh: answers the PR reads, records the verdict comment, accepts every other call.
gh_stub_body() {
  printf '%s\n' '#!/usr/bin/env bash' \
    'pr='"'"'{"files":[],"title":"t","body":"b","headRefOid":"deadbeef","additions":0,"deletions":0}'"'" \
    'case "$*" in' \
    '  *"pr view"*"--json files"*) exit 0 ;;' \
    '  *"pr view"*) printf "%s" "$pr" ;;' \
    '  *"pr diff"*) echo "" ;;' \
    '  *"pr comment"*) while (( $# )); do [[ "$1" == --body-file ]] && { cp "$2" "$ADOPTION_COMMENT"; exit 0; }; shift; done; exit 1 ;;' \
    '  *"api"*"changed_files"*) printf 0 ;;' \
    '  *) exit 0 ;;' \
    'esac'
}

# The approval helper's two refusals: 10 no approval left (naming a request), 11 unprovable.
helper_stub_body() {
  printf '%s\n' '#!/usr/bin/env python3' \
    'import os, sys' \
    'answer = os.environ["ADOPTION_HELPER_ANSWER"]' \
    'if sys.argv[1:2] != ["claim"]:' \
    '    print("nothing held (adoption check stub)"); sys.exit(0)' \
    'def argument(name):' \
    '    return sys.argv[sys.argv.index(name) + 1] if name in sys.argv[:-1] else "<missing>"' \
    'with open(os.environ["ADOPTION_CALLS"], "a", encoding="utf-8") as calls:' \
    '    print("claim", argument("--rung"), argument("--ledger-repo"), file=calls)' \
    'if answer == "10":' \
    '    print("no approval has reviews left; request https://github.invalid/adoption/ledger/issues/1"); sys.exit(10)' \
    'print("adoption check stub: the ledger cannot be read [adoption_check]", file=sys.stderr); sys.exit(11)'
}

stage_run() {
  local root="$1" script="$2" prompt
  mkdir -p "$root/bin" "$root/script" "$root/home" "$root/tmp"
  link_tools "$root/bin"
  write_executable "$root/bin/codex" "$(failing_cli_body)"
  write_executable "$root/bin/grok" "$(failing_cli_body)"
  write_executable "$root/bin/claude" "$(claude_trap_body)"
  write_executable "$root/bin/gh" "$(gh_stub_body)"
  cp "$script" "$root/script/agent-review.sh"
  write_executable "$root/script/claude_review_grants.py" "$(helper_stub_body)"
  prompt="$(dirname "$script")/agent-review-prompt.md"
  if [[ -f "$prompt" ]]; then cp "$prompt" "$root/script/agent-review-prompt.md"
  else printf 'Review this pull request.\n' > "$root/script/agent-review-prompt.md"; fi
  : > "$root/calls.log"
}

run_review() {
  local root="$1" answer="$2" review_rc=""
  ( cd "$root" && env -i PATH="$root/bin" HOME="$root/home" TMPDIR="$root/tmp" LANG=C.UTF-8 \
      PR_NUMBER=1 REVIEW_SHA=deadbeef GH_TOKEN=adoption-check-stub \
      AGENT_REVIEW_PROMPT_FILE="$root/script/agent-review-prompt.md" \
      AGENT_REVIEW_POLICY_FILE="$root/no-policy.sh" AGENT_REVIEW_REVIEWERS="$CLAUDE_ROTATION" \
      AGENT_REVIEW_FALLBACKS=1 AGENT_REVIEW_STAGE_PROBE=1 AGENT_REVIEW_CODEX_SUSPENDED_UNTIL="" \
      AGENT_REVIEW_CODEX_WEEKLY_HEADROOM_GATE=0 AGENT_REVIEW_GROK_WEEKLY_HEADROOM_GATE=0 GITHUB_REPOSITORY=adoption/check GITHUB_RUN_ID=1 \
      GITHUB_RUN_ATTEMPT=1 AGENT_REVIEW_JOB_ID=1 AGENT_REVIEW_CLAUDE_GRANT_LEDGER_REPO=adoption/ledger \
      CLAUDE_CODE_OAUTH_TOKEN_FALLBACK=adoption-check-stub ADOPTION_CALLS="$root/calls.log" \
      ADOPTION_COMMENT="$root/comment.md" ADOPTION_HELPER_ANSWER="$answer" \
      bash "$root/script/agent-review.sh" > "$root/review.log" 2>&1 ) || review_rc=$?
  # An INFRASTRUCTURE verdict exits non-zero by design: the verdict comment and the trap are what is judged.
  printf 'review script exited %s\n' "${review_rc:-0}" >> "$root/review.log"
}

# verdict_faults <root> <marker> -- one line per broken expectation; nothing when the run passed.
verdict_faults() {
  local root="$1" marker="$2" body="" rung
  [[ -f "$root/comment.md" ]] && body="$(cat "$root/comment.md")"
  if grep -q '^claude' "$root/calls.log"; then
    printf 'the claude CLI was invoked without a held slot: %s\n' "$(grep '^claude' "$root/calls.log" | head -3 | tr '\n' ';')"
  fi
  if ! grep -q '^claim ' "$root/calls.log"; then
    printf 'no claim reached the approval helper\n'
  elif grep '^claim ' "$root/calls.log" | grep -qv ' adoption/ledger$'; then
    printf 'a claim went to a ledger other than adoption/ledger: %s\n' "$(grep '^claim ' "$root/calls.log" | tr '\n' ';')"
  fi
  [[ -n "$body" ]] || { printf 'no verdict comment was posted (log tail: %s)\n' "$(tail -5 "$root/review.log" | tr '\n' ' ')"; return 0; }
  for rung in claude claude2; do
    [[ "$body" == *"$rung: $marker"* ]] || printf 'the verdict does not name rung %s under %s\n' "$rung" "$marker"
  done
  [[ "$body" == *"INFRASTRUCTURE"* ]] || printf 'the verdict is not INFRASTRUCTURE\n'
}

check_case() {
  local script="$1" answer="$2" marker="$3" root faults
  root="$(mktemp -d "${TMPDIR:-/tmp}/claude-gate-adoption.XXXXXX")"
  stage_run "$root" "$script"
  run_review "$root" "$answer"
  faults="$(verdict_faults "$root" "$marker")"
  if [[ -n "$faults" ]]; then
    printf 'FAIL %s (helper exit %s): %s\n' "$script" "$answer" "${faults//$'\n'/; }"
    FAILURES+=("$script (helper exit $answer): ${faults%%$'\n'*}")
  else
    printf 'PASS %s (helper exit %s): no claude call; both Claude rungs skipped under %s; INFRASTRUCTURE\n' "$script" "$answer" "$marker"
  fi
  rm -rf -- "$root"
}

publish() {
  local blob state description
  blob="$(git rev-parse "$PUBLISH_SHA:$PUBLISH_SCRIPT")"
  [[ "$(git hash-object "$PUBLISH_SCRIPT")" == "$blob" ]] || {
    printf 'claude_review_gate_adoption_check: %s differs from its blob in %s; the bytes checked are not the bytes bound\n' "$PUBLISH_SCRIPT" "$PUBLISH_SHA" >&2
    exit 2
  }
  state=success
  description="pass script=$blob ledger=$LEDGER"
  if (( ${#FAILURES[@]} )); then
    state=failure
    description="fail script=$blob ledger=$LEDGER: ${FAILURES[0]}"
  fi
  gh api --method POST "repos/$PUBLISH_REPO/statuses/$PUBLISH_SHA" -f state="$state" \
    -f context="$ADOPTION_CONTEXT" -f description="${description:0:140}" > /dev/null
  printf 'set %s=%s on %s@%s: %s\n' "$ADOPTION_CONTEXT" "$state" "$PUBLISH_REPO" "$PUBLISH_SHA" "${description:0:140}"
}

main() {
  parse_args "$@"
  local script
  for script in "${SCRIPTS[@]}"; do
    check_case "$script" 10 "$NEEDED_MARKER"
    check_case "$script" 11 "$UNPROVABLE_MARKER"
  done
  [[ -z "$PUBLISH_REPO" ]] || publish
  (( ${#FAILURES[@]} == 0 )) || { printf 'claude review gate adoption: FAIL (%d)\n' "${#FAILURES[@]}"; exit 1; }
  printf 'claude review gate adoption: PASS (%d scripts)\n' "${#SCRIPTS[@]}"
}

main "$@"
