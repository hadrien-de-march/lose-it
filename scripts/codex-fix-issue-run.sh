# shellcheck shell=bash
# Part of codex-fix-issue.sh, which sources it at this point (split for the size cap, #1489). It runs in
# codex-fix-issue.sh's shell: same variables, options and traps. Not executable on its own.

if python3 - "$fix_worktree_path" <<'PY'
import os
import sys

path = os.path.realpath(sys.argv[1])
dropbox_roots = [
    os.path.realpath(os.path.expanduser("~/Dropbox")),
    os.path.realpath(os.path.expanduser("~/Library/CloudStorage/Dropbox")),
]
for root in dropbox_roots:
    try:
        if os.path.commonpath([path, root]) == root:
            sys.exit(0)
    except ValueError:
        pass
sys.exit(1)
PY
then
  echo "Claimed codex:fix worktree is under a Dropbox-managed path: $fix_worktree_path" >&2
  echo "Set the repo-scoped WORKTREE_ROOT or HSTACK_WORKTREE_ROOT to a non-Dropbox path before retrying." >&2
  exit 2
fi
claimed_worktree=1
local_branch="codex-fix-local/issue-${issue_number}-$$-$(date +%s)"
# One reading of the base: given its name, git reads the ref twice, and a fetch in between starts the branch on the newer
# commit with the older files staged, so the first commit would undo the merged work.
base_commit="$(git -C "$fix_worktree_path" rev-parse --verify "origin/${base_branch}^{commit}")"
git -C "$fix_worktree_path" checkout -B "$local_branch" "$base_commit"
started_at="$(git -C "$fix_worktree_path" rev-parse HEAD)"
not_clean="$(git -C "$fix_worktree_path" status --porcelain --untracked-files=all)"
if [[ "$started_at" != "$base_commit" || -n "$not_clean" ]]; then
  echo "ERROR: codex-fix-issue: $local_branch in $fix_worktree_path did not start as a clean checkout of $base_commit (origin/$base_branch): HEAD is $started_at, git status says: ${not_clean:-clean}. Nothing was written; run it again." >&2
  exit 2
fi
cd "$fix_worktree_path"

prompt_file="$(mktemp "${TMPDIR:-/tmp}/codex-fix-issue-${issue_number}.XXXXXX.md")"

{
  printf 'You are Codex working in repository %s.\n\n' "$repo_full_name"
  printf 'GitHub issue #%s: %s\n' "$issue_number" "$issue_title"
  printf '%s\n\n' "$issue_url"
  printf 'Issue body:\n'
  printf '%s\n\n' "$issue_body"
  printf 'Task:\n'
  printf -- '- Fix the issue in this checkout.\n'
  printf -- '- Keep the change scoped to the issue.\n'
  printf -- '- Add or update focused tests when the behavior is testable.\n'
  printf -- '- Run the relevant local verification before you finish.\n'
  printf -- '- Do not create a PR yourself; the wrapper script will commit, push, and open the PR after you finish.\n'
  printf -- '- If the issue is impossible or unsafe to fix, leave a clear note in the terminal output and make no unrelated edits.\n\n'
  printf 'Additional instructions:\n'
  printf '%s\n' "${extra_instructions:-None.}"
} >"$prompt_file"

if codex exec \
  --dangerously-bypass-approvals-and-sandbox \
  -C "$fix_worktree_path" \
  -m "${HSTACK_CODEX_FIX_MODEL:-gpt-5.5}" \
  "$(cat "$prompt_file")"; then
  codex_status=0
else
  codex_status=$?
  gh issue comment "$issue_number" --body "codex:fix attempted to work on this issue but Codex exited with status ${codex_status}. No PR was opened by the intake script."
  exit "$codex_status"
fi

if [[ -x scripts/run-local-quality-gate.sh ]]; then
  bash scripts/run-local-quality-gate.sh
elif [[ -f pyproject.toml ]]; then
  python3 -m pytest
else
  echo "No scripts/run-local-quality-gate.sh or pyproject.toml found; refusing to open an unverified PR." >&2
  exit 2
fi

if [[ -z "$(git status --porcelain)" ]]; then
  gh issue comment "$issue_number" --body "codex:fix ran for this issue but produced no repository changes, so no PR was opened."
  exit 0
fi

git add -A
git commit -m "Fix issue #${issue_number}: ${issue_title}"
git push origin "HEAD:refs/heads/${branch_name}"

pr_body="$(cat <<EOF
Fixes #${issue_number}

Opened automatically from a GitHub issue labeled \`codex:fix\`.

Issue: ${issue_url}
EOF
)"

pr_url="$(gh pr create \
  --base "$base_branch" \
  --head "$branch_name" \
  --title "Fix #${issue_number}: ${issue_title}" \
  --body "$pr_body")"
if pr_number="$(normalize_pr_ref "$pr_url")"; then
  :
else
  normalize_rc=$?
  echo "normalize_pr_ref could not parse gh pr create output (exit=$normalize_rc): $pr_url" >&2
  pr_number="$(gh pr view "$pr_url" --json number --jq .number)"
fi

# Agent PR Review only runs on non-draft PRs. Draft PRs are forbidden for
# codex:fix: open ready-for-review, or close/no-open if the work should not
# proceed. `gh pr create` normally opens ready-for-review unless `--draft` is
# passed; enforce the postcondition so the review gate is never bypassed.
pr_is_draft="$(gh pr view "$pr_number" --json isDraft --jq .isDraft)"
if [[ "$pr_is_draft" == "true" ]]; then
  gh pr ready "$pr_number"
fi

own_pr_mode="${HSTACK_CODEX_FIX_OWN_PR_MODE:-daemon}"
own_pr_instructions="This PR was opened from codex:fix issue #${issue_number}. Own it through CI, review feedback, merge, release follow-up, and propagation blockers where applicable.

PR state contract: open or close, but never leave the PR as draft. If any tool marks this PR draft, immediately run \`gh pr ready ${pr_number}\` and wait for a fresh CI run so Agent PR Review fires.

STEP 0 (DO THIS FIRST — before reading review comments, planning fixes, or anything else): Run \`gh pr view ${pr_number} --json mergeable,mergeStateStatus --jq '\"mergeable=\\(.mergeable) state=\\(.mergeStateStatus)\"'\`. If mergeable=CONFLICTING or state is DIRTY/BEHIND, STOP everything else and run the Conflict & Stale-Base Discipline workflow below. Do NOT push fixes onto a stale base. Do NOT trigger on BLOCKED (missing approvals / pending protected checks, not staleness).

CRITICAL — Conflict & Stale-Base Discipline (Step 0 detail; run BEFORE every push, and after every wake-up that re-enters the loop):
1. Resolve the PR's actual base branch before fetching anything: \`pr_base=\"\$(gh pr view ${pr_number} --json baseRefName --jq .baseRefName)\"\`. Do NOT assume the base is main — downstream PRs may be stacked on a feature branch, and follow-up PRs may still point at a non-main base if the repo hasn't adopted the latest MEDIUM-deferral rule yet.
2. \`git fetch origin \"\$pr_base\"\` — never trust the local ref in a Dropbox-synced or long-lived checkout (hstack#283 — refactor of the previous always-main behaviour after QTP #1646 review HIGH).
3. \`gh pr view ${pr_number} --json mergeable,mergeStateStatus --jq '\"mergeable=\\(.mergeable) state=\\(.mergeStateStatus)\"'\` — if mergeable=CONFLICTING or mergeStateStatus is DIRTY/BEHIND, the branch is stale against its base (\$pr_base, NOT necessarily main). Do NOT trigger on BLOCKED (missing approvals / pending protected checks, not staleness).
4. Resolve in the PR worktree BEFORE pushing the fix. Re-query the live PR base IMMEDIATELY before the merge — caching the step-1 \`\$pr_base\` value is unsafe because the PR can be retargeted between step 1 and this merge step (e.g. follow-up-PR auto-retarget when its parent merges); merging against the stale cached base would publish commits against the wrong branch on the successful-push path (the salvage sidecar only catches the trap-exit salvage path, NOT normal pushes): \`pr_base=\"\$(gh pr view ${pr_number} --json baseRefName --jq .baseRefName)\" && git fetch origin \"\$pr_base\" && git merge \"origin/\$pr_base\" --no-edit\`. Then resolve conflicts preserving BOTH sides per CLAUDE.md PR Iteration Discipline. CHANGELOG.md conflicts should be rare now that hstack uses changelog.d/ per-PR fragments; if one DOES occur on a transitional / mixed-mode PR, keep every Unreleased entry from both sides. AFTER a successful stale-base merge, write \`.git/own-pr-merged-base\` (deterministic path: \`\$(git rev-parse --git-dir)/own-pr-merged-base\`) with TWO lines — \`\$pr_base\\n\$(git rev-parse \"origin/\$pr_base\")\\n\` (using the FRESH \$pr_base from this step, not the step-1 cached value). The own-pr daemon's salvage-push trap reads this sidecar to validate that any salvage-published merge was made against the right base AND a non-rewritten history (catches both retarget AND force-push of same base; hstack#297). The file lives inside .git/ so it is invisible to git status and never committed.
5. Re-run the local quality gate AFTER the merge (pytest, ruff, mypy, shellcheck) — merging can introduce new issues
6. Push only after the merge commit AND the gate are both clean
Pushing a fix onto a stale base wastes a full CI+review cycle (~10 min) when the merge has to happen anyway, and risks silent regressions.

MEDIUM/LOW review workflow for codex:fix real-fix PRs (CRITICAL): This PR is the real-fix PR for codex:fix issue #${issue_number}. If Agent Review (or your own pre-push self-review) reports HIGH=0 with MEDIUM>=1 or LOW>=1, Rule 3 recursive deferral is FORBIDDEN on this PR. Fix those findings in this PR and rerun CI/review, or escalate with 'USER DECISION REQUIRED:' if the findings collectively meet the bar for a HIGH or require an operator decision. Do NOT open a legacy 'Follow-up MEDIUMs from #${pr_number}' PR, and do NOT file another codex:fix issue for findings on this real-fix PR.
HIGHs are NEVER deferrable; they must be fixed in this PR before merge.

NO RECURSIVE DEFERRAL (CRITICAL): this PR title starts with 'Fix #${issue_number}:' and its head branch starts with '${issue_owner_agent}/fix-issue-${issue_number}-', so it is itself a codex:fix real-fix PR. Any MEDIUM-only verdict MUST be fixed in-PR or escalated via 'USER DECISION REQUIRED:'. Do NOT open another 'Follow-up MEDIUMs from #' PR and do NOT file another codex:fix issue; that creates the recursive cascade hstack#317→#319 hit on 2026-04-28. Converging at exactly one level (parent → codex:fix issue → real-fix PR) is the contract; nesting deeper is forbidden.

Step-Back Discipline — flip-flop detection (CRITICAL): if 3+ review rounds on this PR keep surfacing HIGH findings on the same file+function+lever, OR a fix reverts a value an earlier commit in this same PR set, OR the reviewer keeps surfacing NEW opposite-direction failure modes after each fix (e.g. a threshold that's 'too strict' one round and 'too loose' the next), STOP. Do NOT push another tweak on the contested lever — the shape of the solution is wrong, not the parameter value. Escalate with a top-level 'USER DECISION REQUIRED:' comment containing a cycle-by-cycle table (commit | reviewer finding | failure mode exposed), the contradiction (cycle N vs cycle N-2), your hypothesis about the underlying ambiguity, and a redesign proposal (typically a second independent signal — different endpoint, different code path, stored prior state — that collapses the ambiguity at the source). Threshold tuning on an ambiguous single signal cannot converge. Never silently merge an oscillation and promise a follow-up. See CLAUDE.md 'Step-Back Discipline — Flip-Flop Detection (CRITICAL)' for the full rule.

CHANGELOG fragments (hstack#238): hstack itself now uses per-PR fragments under changelog.d/<short-slug>.<section>.md (sections: added/changed/fixed/removed/deprecated/security; body is the paste-ready bullet content with leading '- ') instead of direct CHANGELOG.md edits. Only repos that sync BOTH the changelog_d and scripts template groups have the scaffold plus 'scripts/changelog_fragments.py'; only repos that also wire CI to run that script have the same typo-catching enforcement. In those fully-wired repos, follow the same convention and run 'python3 scripts/changelog_fragments.py --check' before pushing. Otherwise, do not assume the fragment workflow is installed yet. See changelog.d/README.md for the full convention.

If this repository is hstack and the PR changes canonical distributed files (templates/, src/hstack/resources/templates/, src/hstack/, scripts/, .github/workflows/, or CHANGELOG.md / changelog.d/), do not stop at merging the fix PR. Complete the release and propagation path as part of the same ownership loop:
- bump the hstack patch version unless the fix already includes the appropriate version bump
- merge the version-bump PR if one is needed
- create and push the matching v<version> tag after the version bump reaches main
- for any consumer repo named in the issue, bump its .hstack.yaml to the new tag, run hstack sync, open/own/merge the consumer sync PR, and verify the reported command or workflow on the consumer main branch
- if a consumer cannot be synced automatically, post a USER DECISION REQUIRED comment naming the exact repo, target version, command attempted, and blocker"

if [[ "${HSTACK_CODEX_FIX_OWN_PR:-1}" == "1" ]]; then
  if [[ "$own_pr_mode" == "foreground" ]]; then
    if [[ -x scripts/codex-own-pr.sh ]]; then
      gh issue comment "$issue_number" --body "codex:fix opened ${pr_url} and is running own-PR follow-up in the foreground so the PR can be carried through merge before this workflow exits."
      set +e
      bash scripts/codex-own-pr.sh "$pr_number" "$own_pr_instructions"
      own_pr_rc=$?
      set -e
      if [[ "$own_pr_rc" -ne 0 ]]; then
        gh pr comment "$pr_number" --body "codex:fix foreground own-PR follow-up exited with status ${own_pr_rc}. The PR may need manual attention."
        exit "$own_pr_rc"
      fi
    else
      echo "scripts/codex-own-pr.sh is missing or not executable; PR was created but not foreground-owned." >&2
      gh pr comment "$pr_number" --body "codex:fix created this PR, but scripts/codex-own-pr.sh is unavailable in this checkout, so automatic foreground PR ownership did not start."
      exit 2
    fi
  elif [[ "$own_pr_mode" == "daemon" ]]; then
    gh issue comment "$issue_number" --body "codex:fix opened ${pr_url} and is handing it to the own-PR daemon."
    if [[ -x scripts/codex-own-pr-daemon.sh ]]; then
      if daemon_output="$(bash scripts/codex-own-pr-daemon.sh watch add "$pr_number" 2>&1)"; then
        if [[ -n "$daemon_output" ]]; then
          printf '%s\n' "$daemon_output"
        fi
      else
        daemon_rc=$?
        echo "codex-own-pr-daemon watch add failed (exit=$daemon_rc); starting daemon directly." >&2
        printf '%s\n' "$daemon_output" >&2
        bash scripts/codex-own-pr-daemon.sh start "$pr_number" -- "$own_pr_instructions"
      fi
    else
      echo "scripts/codex-own-pr-daemon.sh is missing or not executable; PR was created but not daemon-owned." >&2
      gh pr comment "$pr_number" --body "codex:fix created this PR, but scripts/codex-own-pr-daemon.sh is unavailable in this checkout, so automatic PR ownership did not start."
    fi
  else
    echo "Unsupported HSTACK_CODEX_FIX_OWN_PR_MODE=${own_pr_mode}; expected 'foreground' or 'daemon'." >&2
    gh pr comment "$pr_number" --body "codex:fix created this PR, but unsupported own-PR mode \`${own_pr_mode}\` prevented automatic follow-up."
    exit 2
  fi
fi

printf '%s\n' "$pr_url"
