#!/usr/bin/env bash
# Heal every open draft PR in the daemon's repo: convert to ready-for-review
# and stamp ``do-not-merge`` so an unintentionally-readied PR cannot silently
# merge. Posts one comment per heal naming the rule.
#
# Called once per poll from BOTH the codex own-pr daemon and the claude
# own-pr daemon — whichever runs in the repo catches the slip within one
# poll cycle. Idempotent: once a draft is healed, the next iteration's
# ``is:draft`` query returns empty for it.
#
# The hook layer (``scripts/claude-block-dangerous.sh``) blocks
# ``gh pr create --draft`` at the CLI boundary, but drafts created via the
# GitHub web UI, the GitHub API, or the GitHub MCP connector bypass that
# hook. The daemon auto-heal layer is the AUTHORITATIVE catch — the hook
# is defense in depth.
#
# Origin: hstack#917 — a draft PR was opened despite #411 forbidding
# drafts in agent instructions, because the rule was doc-only.
#
# ``pr_policy.draft_hold`` (hstack#4328), read from the BASE ``.hstack.yaml``:
#   forbidden  (default) heal every draft, as above.
#   result_pr  heal NOTHING: a research result PR whose readings are still
#              landing stays a draft. A draft whose last commit AND last update
#              are older than 24 h is FLAGGED on stderr (exit 8), not converted.
#
# Usage:
#   bash scripts/heal-open-drafts.sh [--repo OWNER/NAME] [--label LABEL]
# Defaults: --repo from the current git remote, --label do-not-merge.
#
# Exit: 0 on success (including zero drafts found, or partial heal where
# at least one operation succeeded for every found draft). Non-zero only
# when the daemon should abort the poll (e.g. ``gh`` missing; 7 the
# draft_hold knob unreadable, nothing touched; 8 idle result-PR drafts flagged).

set -euo pipefail

repo=""
label="do-not-merge"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo)
      [ "$#" -ge 2 ] || { echo "heal-open-drafts: --repo requires a value" >&2; exit 2; }
      repo="$2"
      shift 2
      ;;
    --label)
      [ "$#" -ge 2 ] || { echo "heal-open-drafts: --label requires a value" >&2; exit 2; }
      label="$2"
      shift 2
      ;;
    --help|-h)
      sed -n '2,33p' "$0"
      exit 0
      ;;
    *)
      echo "heal-open-drafts: unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if ! command -v gh >/dev/null 2>&1; then
  echo "heal-open-drafts: 'gh' CLI not found on PATH" >&2
  exit 3
fi

repo_args=()
if [ -n "$repo" ]; then
  repo_args=(--repo "$repo")
fi

# pr_policy.draft_hold from the BASE .hstack.yaml of the repository whose drafts are listed (hstack#4328): a PR
# cannot relax its own gate, and a script run from another checkout never applies that checkout's policy (the helper
# reads the checkout when its origin is the target, the target's default branch through gh api when it is not).
# An unreadable or malformed knob touches no draft and says why, rather than guessing a mode.
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
policy_repo="$repo"
if [ -z "$policy_repo" ] && ! policy_repo="$(gh repo view --json nameWithOwner --jq .nameWithOwner 2>&1)"; then
  echo "heal-open-drafts: cannot name the target repository for pr_policy.draft_hold ('gh repo view' failed: $policy_repo); no draft was touched" >&2
  exit 7
fi
if ! draft_hold="$(python3 "$here/pr_policy_base.py" get draft_hold --repo-root "$here/.." --repo "$policy_repo" 2>&1)"; then
  echo "heal-open-drafts: cannot read pr_policy.draft_hold from the base .hstack.yaml; no draft was touched. cause: $draft_hold" >&2
  exit 7
fi

# result_pr: leave every draft alone and flag the ones idle for a day instead of converting them.
flag_idle_result_drafts() {
  local list_json idle
  if ! list_json="$(gh pr list "${repo_args[@]}" --state open --search "is:draft" --json number,title,url,updatedAt,commits --limit 1000 2>&1)"; then
    echo "heal-open-drafts: 'gh pr list' failed: $list_json" >&2
    exit 4
  fi
  if ! idle="$(printf '%s' "$list_json" | python3 "$here/pr_policy_base.py" idle-drafts 2>&1)"; then
    echo "heal-open-drafts: idle-draft check failed: $idle" >&2
    exit 5
  fi
  [ -n "$idle" ] || exit 0
  echo "heal-open-drafts: pr_policy.draft_hold=result_pr; these drafts are idle for over 24 h (no commit, no update): finalize or close them. Not converted:" >&2
  printf '%s\n' "$idle" >&2
  exit 8
}
case "$draft_hold" in
  forbidden) ;;
  result_pr) flag_idle_result_drafts ;;
  *) echo "heal-open-drafts: unknown pr_policy.draft_hold '$draft_hold' from pr_policy_base.py; no draft was touched" >&2; exit 7 ;;
esac

# Enumerate open drafts. Fail-loud on subprocess error so the caller knows
# the poll cycle observed something it can't reason about. JSON parse uses
# python3 (always available on the runners; also a dep of the daemons).
if ! drafts_json="$(gh pr list "${repo_args[@]}" --state open --search "is:draft" --json number,headRefName,url --limit 1000 2>&1)"; then
  echo "heal-open-drafts: 'gh pr list' failed: $drafts_json" >&2
  exit 4
fi

if [ -z "$drafts_json" ] || [ "$drafts_json" = "[]" ]; then
  exit 0
fi

if ! drafts="$(printf '%s' "$drafts_json" | python3 -c '
from __future__ import annotations
import json, sys
data = json.load(sys.stdin)
for entry in data:
    number = entry.get("number")
    if isinstance(number, int):
        print(number)
' 2>&1)"; then
  echo "heal-open-drafts: failed to parse gh JSON: $drafts" >&2
  echo "heal-open-drafts: raw=$drafts_json" >&2
  exit 5
fi

if [ -z "$drafts" ]; then
  exit 0
fi

comment_body="Auto-healed from draft per the hstack no-drafts rule. Held with the \`${label}\` label; remove the label when this PR is genuinely ready to merge. Origin: hstack#917 (doc-only rule was bypassed)."

rc=0
while IFS= read -r pr; do
  [ -n "$pr" ] || continue
  # Apply the do-not-merge hold BEFORE converting out of draft. If the
  # label step fails (label missing, permission, transient API error),
  # the PR stays in draft so the next poll retries from a safe state.
  # The previous order (ready → label) could leave a ready-for-review
  # PR without the hold when labelling failed silently (hstack#919 HIGH).
  if ! _label_err="$(gh pr edit "${repo_args[@]}" "$pr" --add-label "$label" 2>&1 >/dev/null)"; then
    echo "heal-open-drafts: 'gh pr edit $pr --add-label $label' failed; leaving PR as draft (next poll will retry). cause: $_label_err" >&2
    rc=6
    continue
  fi
  if ! _ready_err="$(gh pr ready "${repo_args[@]}" "$pr" 2>&1 >/dev/null)"; then
    echo "heal-open-drafts: 'gh pr ready $pr' failed; label is applied, PR remains draft. cause: $_ready_err" >&2
    rc=6
    continue
  fi
  gh pr comment "${repo_args[@]}" "$pr" --body "$comment_body" >/dev/null 2>&1 \
    || echo "heal-open-drafts: 'gh pr comment $pr' failed; ready+label still applied" >&2
done <<<"$drafts"

exit "$rc"
