#!/usr/bin/env bash
# The one list of files Agent Review runs from, and the copy of them that a review job judges a pull request with.
#
#   stage-reviewer.sh <trusted checkout> <folder> [<reviewer folder> <scripts folder>]
#
# Copies every file below from the trusted checkout, which is main, into a new <folder>. The last two arguments say
# where the files are in that checkout; hstack's own job gives them. Without them: `.github`, or `scripts` where main
# still has the reviewer there, and `scripts`.
#
# A pull request never supplies the code that judges it: run this file from the trusted checkout, not from the pull
# request's. A missing file stops the job and is named: a review without it would lose a reviewer or a check.
# A new file that agent-review.sh loads is one more line here.
set -euo pipefail

# In the reviewer's folder.
REVIEWER_FILES=(
  agent-review.sh agent-review-prompt.md agent-review-policy.sh agent-review-claude-api.sh
  codex_weekly_headroom.py codex_token_refresh.py grok_weekly_headroom.py
  claude_review_grants.py claude_review_grants_flows.py claude_review_grants_ledger.py claude_review_grants_ops.py
  claude_review_grants_rules.py
)
# In the scripts folder: the readers of the lists of postponed findings, and the wait for GitHub's call limit.
REVIEWER_MODULES=(
  _deferral_theme_sections.py _own_pr_review_state_manifest.py _own_pr_review_state_citations.py
  _own_pr_review_state_parse.py _own_pr_review_state_records.py _deferral_tracker_grammar.py
  _deferral_theme_fold_lines.py _deferral_theme_close.py _theme_inventory_scope.py _theme_void_bodies.py
  _deferral_original_dismissal.py _deferral_ledger_lines.py _deferral_original_main_fix.py
  _own_pr_review_state_followup.py _deferral_theme_tick_bound.py _deferral_pr_diff.py gh_backoff.py
  agent-review-call-limit.sh agent-review-call-limit.py agent_review_call_limit_rules.py
)
# In the scripts folder, each a whole folder: the check of a ledger pull request's Auto-close lines.
REVIEWER_PACKAGES=(
  issue_flow
)
# For the other steps of a consumer's review job: the loader of a Mac's logins, and the shell functions that find a
# trusted hstack source. hstack's own job has neither step.
CONSUMER_FILES=(
  scripts/load-runner-tokens.sh shell/hstack.zsh
)

refuse() {
  echo "::error title=The reviewer cannot be staged::stage-reviewer.sh: $*" >&2
  exit 1
}

# Where main has the reviewer: `.github`, or `scripts` in a repository that has not moved it yet. A main with neither
# reads `.github`, so that stage() names what is missing there together with every other missing file.
reviewer_folder() {
  local trusted="$1" folder
  for folder in .github scripts; do
    if [[ -f "$trusted/$folder/agent-review.sh" && -f "$trusted/$folder/agent-review-prompt.md" ]]; then
      printf '%s\n' "$folder"
      return 0
    fi
  done
  printf '.github\n'
}

# Every path that is not there, so one run names them all.
missing_of() {
  local trusted="$1" kind="$2" path
  shift 2
  for path in "$@"; do
    test "$kind" "$trusted/$path" || printf ' %s' "$path"
  done
}

stage() {
  local trusted="$1" target="$2" reviewer="$3" scripts="$4" missing
  shift 4
  local files=("${REVIEWER_FILES[@]/#/$reviewer/}" "${REVIEWER_MODULES[@]/#/$scripts/}" "$@")
  local packages=("${REVIEWER_PACKAGES[@]/#/$scripts/}")
  missing="$(missing_of "$trusted" -f "${files[@]}")$(missing_of "$trusted" -d "${packages[@]}")"
  [[ -z "$missing" ]] || refuse "$trusted lacks:$missing. Bring them to main with hstack sync. On the pull request" \
    "that first brings the reviewer to a repository, review by hand."
  # The target sits in the pull request's checkout: start from nothing, so no file of that name survives.
  rm -rf "$target"
  mkdir -p "$target"
  cp "${files[@]/#/$trusted/}" "$target/"
  cp -RL "${packages[@]/#/$trusted/}" "$target/"
  chmod +x "$target/agent-review.sh"
  # The step that loads the logins skips a loader that may not be started.
  [[ ! -f "$target/load-runner-tokens.sh" ]] || chmod +x "$target/load-runner-tokens.sh"
  echo "Staged $((${#files[@]} + ${#packages[@]})) reviewer files and folders of main in $target, from $reviewer and $scripts."
}

case "$#" in
  2) found="$(reviewer_folder "$1")"; stage "$1" "$2" "$found" scripts "${CONSUMER_FILES[@]}" ;;
  4) stage "$1" "$2" "$3" "$4" ;;
  *) refuse "usage: stage-reviewer.sh <trusted checkout> <folder> [<reviewer folder> <scripts folder>]" ;;
esac
