#!/usr/bin/env bash
set -euo pipefail
# This script's own directory, resolved before any cd: its sibling parts live there (#1489 size cap).
_CFI_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() {
  cat <<'EOF'
Usage: bash scripts/codex-fix-issue.sh <issue-number-or-url> [extra instructions]

Turns a GitHub issue labeled codex:fix into an initial Codex-authored PR,
then hands that PR to own-pr follow-up for CI/review ownership. In
GitHub Actions the follow-up runs in the foreground because runner
cleanup kills background daemons at job end.
EOF
}

require_command() {
  local cmd="$1"
  command -v "$cmd" >/dev/null 2>&1 || {
    echo "Missing required command: $cmd" >&2
    exit 2
  }
}

normalize_issue_ref() {
  local token="$1"
  if [[ "$token" =~ ^#?[0-9]+$ ]]; then
    printf '%s\n' "${token#\#}"
    return 0
  fi
  if [[ "$token" =~ ^https://github\.com/[^/]+/[^/]+/issues/([0-9]+)/?$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
    return 0
  fi
  return 1
}

normalize_pr_ref() {
  local token="$1"
  if [[ "$token" =~ ^#?[0-9]+$ ]]; then
    printf '%s\n' "${token#\#}"
    return 0
  fi
  if [[ "$token" =~ ^https://github\.com/[^/]+/[^/]+/pull/([0-9]+)/?$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
    return 0
  fi
  return 1
}

json_get() {
  local expr="$1"
  python3 -c "import json, sys; data=json.load(sys.stdin); ${expr}"
}

repo_slug() {
  local repo_root="$1"
  python3 - "$repo_root" <<'PY'
import re
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
raw = repo_root.name
config = repo_root / ".hstack.yaml"
if config.is_file():
    in_repo = False
    for line in config.read_text(encoding="utf-8").splitlines():
        if not in_repo:
            if line.strip() == "repo:":
                in_repo = True
            continue
        if line and not line.startswith((" ", "\t")):
            break
        match = re.match(r"^\s+slug:\s*(.+?)\s*$", line)
        if match:
            raw = match.group(1).strip().strip("'\"")
            break
slug = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("-")
print(slug or repo_root.name)
PY
}

followup_agent_slug() {
  local repo_root="$1"
  python3 - "$repo_root" <<'PY'
import sys
from pathlib import Path

repo_root = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(repo_root / "scripts"))

from codex_own_pr.state import resolve_daemon_agent

# Pass default="" so the implicit ``codex`` last-resort fallback in
# ``resolve_daemon_agent`` returns empty instead. The own-pr daemon's
# cross-agent boundary treats the same implicit fallback as
# unresolved-foreign, so opening a branch with that prefix would
# guarantee the daemon refuses to own the resulting PR (#422 review
# MEDIUM). The caller in ``codex-fix-issue.sh`` treats empty as
# "no daemon-ownable identity is configured" and fails loud rather
# than creating an orphan branch.
print(resolve_daemon_agent(str(repo_root), default=""))
PY
}

issue_owner_slug() {
  local repo_root="$1"
  local daemon_agent="$2"
  # The resolver lives beside this script (size cap, #1489); a missing copy fails loud.
  local resolver
  resolver="$_CFI_SCRIPT_DIR/codex_fix_issue_owner.py"
  if [[ ! -f "$resolver" ]]; then
    printf 'codex-fix-issue: owner resolver %s is missing (incomplete sync of the scripts group)\n' "$resolver" >&2
    return 1
  fi
  python3 "$resolver" "$repo_root" "$daemon_agent"
}

slugify() {
  python3 -c 'import re, sys
raw = " ".join(sys.argv[1:]).strip().lower()
slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")
print((slug or "issue")[:48].strip("-") or "issue")
' "$@"
}

has_codex_fix_label() {
  python3 -c 'import json, sys
data = json.load(sys.stdin)
labels = {str(item.get("name", "")) for item in data.get("labels") or []}
sys.exit(0 if "codex:fix" in labels else 1)
'
}

case "${1:-}" in
  -h|--help)
    usage
    exit 0
    ;;
esac

if [[ $# -lt 1 ]]; then
  usage >&2
  exit 2
fi

require_command codex
require_command gh
require_command git
require_command python3

issue_ref="$1"
shift || true
extra_instructions="${*:-}"

if ! issue_number="$(normalize_issue_ref "$issue_ref")"; then
  echo "Unsupported issue reference: $issue_ref" >&2
  exit 2
fi

repo_root="$(git rev-parse --show-toplevel)"
cd "$repo_root"
fix_worktree_path=""
local_branch=""
claim_script=""
claimed_worktree=0
prompt_file=""

cleanup() {
  local rc=$?
  if [[ -n "${prompt_file:-}" ]]; then
    rm -f "$prompt_file"
  fi
  if [[ "${claimed_worktree:-0}" == "1" && -n "${fix_worktree_path:-}" && -n "${claim_script:-}" ]]; then
    local release_log="${TMPDIR:-/tmp}/codex-fix-worktree-release-$$.log"
    if ! bash "$claim_script" release "$fix_worktree_path" >"$release_log" 2>&1; then
      echo "ERROR: failed to release codex:fix worktree claim $fix_worktree_path" >&2
      cat "$release_log" >&2
      rc=1
    fi
    rm -f "$release_log"
  fi
  exit "$rc"
}
trap cleanup EXIT INT TERM

repo_full_name="$(gh repo view --json nameWithOwner --jq .nameWithOwner)"
repo_owner="${repo_full_name%%/*}"
issue_json="$(gh issue view "$issue_number" --json number,title,body,state,url,labels,author)"
issue_state="$(printf '%s' "$issue_json" | json_get 'print(data.get("state", ""))')"
issue_title="$(printf '%s' "$issue_json" | json_get 'print(data.get("title", ""))')"
issue_body="$(printf '%s' "$issue_json" | json_get 'print(data.get("body") or "")')"
issue_url="$(printf '%s' "$issue_json" | json_get 'print(data.get("url", ""))')"

if [[ "$issue_state" != "OPEN" ]]; then
  echo "Issue #$issue_number is not open (state=$issue_state)." >&2
  exit 2
fi

if ! printf '%s' "$issue_json" | has_codex_fix_label; then
  echo "Issue #$issue_number does not have the codex:fix label; refusing autonomous work." >&2
  exit 2
fi

dirty_output="$(git status --porcelain)"
if [[ -n "$dirty_output" ]]; then
  echo "Refusing to start codex:fix with a dirty worktree." >&2
  printf '%s\n' "$dirty_output" >&2
  exit 2
fi

base_branch="${HSTACK_CODEX_FIX_BASE_BRANCH:-main}"
branch_slug="$(slugify "$issue_title")"
daemon_agent="$(followup_agent_slug "$repo_root")"
if [[ -z "$daemon_agent" ]]; then
  echo "No daemon-ownable agent identity is configured for $repo_root." >&2
  echo "Refusing codex:fix intake: ${OWN_PR_DAEMON_AGENT+OWN_PR_DAEMON_AGENT='${OWN_PR_DAEMON_AGENT}' but it doesn't resolve to a documented agent}${OWN_PR_DAEMON_AGENT-OWN_PR_DAEMON_AGENT is unset and .hstack.yaml does not declare a 'daemon' or 'cto' agent}." >&2
  echo "Set OWN_PR_DAEMON_AGENT to a slug that appears in .hstack.yaml or AGENTS.md, or add 'agents: { daemon: <slug> }' to .hstack.yaml. Without an explicit identity the cross-agent boundary would treat this branch as foreign and refuse to own the PR (#422 review MEDIUM)." >&2
  exit 2
fi
issue_owner_agent="$(printf '%s' "$issue_json" | issue_owner_slug "$repo_root" "$daemon_agent")"
if [[ -z "$issue_owner_agent" ]]; then
  echo "Issue #$issue_number does not declare a daemon-ownable owner agent." >&2
  echo "Refusing autonomous codex:fix intake because the issue lacks an owner label/body field that resolves to a configured agent prefix (for example 'owner: morpheus' or label 'owner:morpheus')." >&2
  exit 2
fi
if [[ "$issue_owner_agent" != "$daemon_agent" ]]; then
  echo "Issue #$issue_number resolves to owner agent '$issue_owner_agent', but this checkout's own-pr daemon identity is '$daemon_agent'." >&2
  echo "Refusing to open a PR that would be handed to the wrong daemon owner. Re-run from the matching agent worktree or set HSTACK_CODEX_FIX_OWNER_AGENT only when the matching daemon identity is active." >&2
  exit 2
fi
branch_name="${issue_owner_agent}/fix-issue-${issue_number}-${branch_slug}"
if [[ "${#branch_name}" -gt 120 ]]; then
  branch_name="${issue_owner_agent}/fix-issue-${issue_number}-$(printf '%s' "$branch_slug" | cut -c1-80)"
fi
if git ls-remote --exit-code --heads origin "$branch_name" >/dev/null 2>&1; then
  existing_prs_json="$(gh api --method GET "repos/${repo_full_name}/pulls" -f state=open -f head="${repo_owner}:${branch_name}")"
  existing_pr_number="$(BASE_BRANCH="$base_branch" BRANCH_NAME="$branch_name" REPO_FULL_NAME="$repo_full_name" REPO_OWNER="$repo_owner" python3 -c 'import json, os, sys
base_branch = os.environ["BASE_BRANCH"]
branch = os.environ["BRANCH_NAME"]
owner = os.environ["REPO_OWNER"]
repo_full = os.environ["REPO_FULL_NAME"]
for item in json.load(sys.stdin):
    if not isinstance(item, dict):
        continue
    base = item.get("base") or {}
    head = item.get("head") or {}
    head_repo = head.get("repo") or {} if isinstance(head, dict) else {}
    head_owner = head_repo.get("owner") or {} if isinstance(head_repo, dict) else {}
    if isinstance(head_owner, dict):
        head_owner_login = str(head_owner.get("login") or "")
    else:
        head_owner_login = str(head_owner or "")
    base_ref = str(base.get("ref") or "") if isinstance(base, dict) else ""
    head_repo_full = str(head_repo.get("full_name") or "") if isinstance(head_repo, dict) else ""
    head_ref = str(head.get("ref") or "") if isinstance(head, dict) else ""
    if (
        head_ref == branch
        and head_owner_login == owner
        and head_repo_full == repo_full
        and base_ref == base_branch
        and not bool(item.get("draft"))
    ):
        print(item.get("number") or "")
        break
' <<<"$existing_prs_json")"
  if [[ -z "$existing_pr_number" ]]; then
    echo "Remote branch '$branch_name' already exists, but no OPEN PR targets '$base_branch' with it in ready-for-review form." >&2
    echo "Refusing to treat issue #$issue_number as scheduled; inspect or delete the stale branch, retarget the owning PR to '$base_branch', or mark the owning PR ready for review, before retrying this issue intake." >&2
    exit 2
  fi
  existing_pr_url="$(gh pr view "$existing_pr_number" --json url --jq .url)"
  existing_instructions="This PR already exists for codex:fix issue #${issue_number}. The tracking issue was refreshed and re-triggered, so continue from the CURRENT issue body and carry this existing PR through CI, Agent Review, and merge.

Issue: ${issue_url}

CRITICAL: this is a codex:fix real-fix PR. If Agent Review reports HIGH=0 with MEDIUM>=1 or LOW>=1, recursive deferral is FORBIDDEN. Fix those findings in this PR or escalate with 'USER DECISION REQUIRED:'. Do NOT open a legacy follow-up PR and do NOT file another codex:fix issue."
  gh issue comment "$issue_number" --body "codex:fix found existing real-fix PR ${existing_pr_url} for branch \`${branch_name}\`; re-handing that PR to own-pr for the refreshed issue body."
  if [[ "${HSTACK_CODEX_FIX_OWN_PR:-1}" == "1" ]]; then
    own_pr_mode="${HSTACK_CODEX_FIX_OWN_PR_MODE:-daemon}"
    if [[ "$own_pr_mode" == "foreground" ]]; then
      if [[ -x scripts/codex-own-pr.sh ]]; then
        bash scripts/codex-own-pr.sh "$existing_pr_number" "$existing_instructions"
      else
        echo "scripts/codex-own-pr.sh is missing or not executable; existing PR was found but not foreground-owned." >&2
        gh pr comment "$existing_pr_number" --body "codex:fix found this existing PR for refreshed issue #${issue_number}, but scripts/codex-own-pr.sh is unavailable in this checkout, so automatic foreground PR ownership did not start."
        exit 2
      fi
    elif [[ "$own_pr_mode" == "daemon" ]]; then
      if [[ -x scripts/codex-own-pr-daemon.sh ]]; then
        if daemon_output="$(bash scripts/codex-own-pr-daemon.sh watch add "$existing_pr_number" 2>&1)"; then
          if [[ -n "$daemon_output" ]]; then
            printf '%s\n' "$daemon_output"
          fi
        else
          daemon_rc=$?
          echo "codex-own-pr-daemon watch add failed (exit=$daemon_rc); starting daemon directly." >&2
          printf '%s\n' "$daemon_output" >&2
          bash scripts/codex-own-pr-daemon.sh start "$existing_pr_number" -- "$existing_instructions"
        fi
      else
        echo "scripts/codex-own-pr-daemon.sh is missing or not executable; existing PR was found but not daemon-owned." >&2
        gh pr comment "$existing_pr_number" --body "codex:fix found this existing PR for refreshed issue #${issue_number}, but scripts/codex-own-pr-daemon.sh is unavailable in this checkout, so automatic PR ownership did not start."
        exit 2
      fi
    else
      echo "Unsupported HSTACK_CODEX_FIX_OWN_PR_MODE=${own_pr_mode}; expected 'foreground' or 'daemon'." >&2
      gh pr comment "$existing_pr_number" --body "codex:fix found this existing PR for refreshed issue #${issue_number}, but unsupported own-PR mode \`${own_pr_mode}\` prevented automatic follow-up."
      exit 2
    fi
  fi
  echo "Reused existing codex:fix PR ${existing_pr_url} for issue #${issue_number}."
  exit 0
fi

# Under the clone's host fetch lock, retrying only a lost ref-lock race (hstack#5742).
bash "$_CFI_SCRIPT_DIR/git-fetch-locked.sh" fetch --no-tags origin "refs/heads/${base_branch}:refs/remotes/origin/${base_branch}"
if [[ -z "${HSTACK_WORKTREE_ROOT:-}" ]]; then
  export HSTACK_WORKTREE_ROOT="${HOME}/CodexWorktrees/$(repo_slug "$repo_root")"
fi
claim_script="${repo_root}/scripts/worktree-claim.sh"
if [[ ! -x "$claim_script" && ! -f "$claim_script" ]]; then
  echo "Missing required claim script: $claim_script" >&2
  exit 2
fi
claim_agent="$(slugify "codex fix issue ${issue_number}")"
if ! claim_env_raw="$(bash "$claim_script" claim "$claim_agent")"; then
  echo "Failed to claim codex:fix worktree for issue #${issue_number}." >&2
  exit 75
fi
claim_env="$(printf '%s\n' "$claim_env_raw" | grep '^export ' || true)"
if [[ -z "$claim_env" ]]; then
  echo "ERROR: worktree-claim.sh claim ${claim_agent} emitted no export lines on stdout." >&2
  echo "Raw claim stdout follows:" >&2
  printf '%s\n' "$claim_env_raw" >&2
  exit 1
fi
eval "$claim_env"
fix_worktree_path="${WORKTREE_PATH:-}"
if [[ -z "$fix_worktree_path" || ! -d "$fix_worktree_path" ]]; then
  echo "Claim did not yield a valid WORKTREE_PATH for codex:fix issue #${issue_number}" >&2
  exit 1
fi
# codex-fix-issue-run.sh holds this part of the script (size cap, #1489); sourced, so it runs in this shell.
_cfi_part="$_CFI_SCRIPT_DIR/codex-fix-issue-run.sh"
if [[ ! -f "$_cfi_part" ]]; then
  printf 'codex-fix-issue: required part %s is missing; refusing to run partially\n' "$_cfi_part" >&2
  exit 1
fi
# shellcheck source=SCRIPTDIR/codex-fix-issue-run.sh
source "$_cfi_part"
