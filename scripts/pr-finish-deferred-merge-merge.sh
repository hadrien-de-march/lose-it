# shellcheck shell=bash
# pr-finish-deferred-merge.sh, part 2 of 2 (merge). Sourced by pr-finish-deferred-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

if [[ -n "$LEASE_REPO_ROOT" ]]; then
  preflight_args+=("--lease-repo-root" "$LEASE_REPO_ROOT")
fi

# Capture preflight's stdout + stderr so the operator / daemon log sees the
# actual blocking cause (failed check name, stale verdict, active
# lease, held=do-not-merge, etc.) instead of being told "re-run preflight to see why".
# (hstack#760 follow-up MEDIUM.)
preflight_stdout_file="$(mktemp 2>/dev/null || echo "/tmp/preflight_stdout.$$")"
preflight_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/preflight_stderr.$$")"
set +e
bash "$preflight_script" "${preflight_args[@]}" >"$preflight_stdout_file" 2>"$preflight_stderr_file"
preflight_rc=$?
set -e
preflight_stdout="$(cat "$preflight_stdout_file" 2>/dev/null || true)"
preflight_stderr="$(cat "$preflight_stderr_file" 2>/dev/null || true)"
rm -f "$preflight_stdout_file" "$preflight_stderr_file"
if [[ "$preflight_rc" -ne 0 ]]; then
  if [[ "$preflight_rc" -eq 9 ]] || grep -qx 'held=do-not-merge' <<<"$preflight_stdout"$'\n'"$preflight_stderr"; then
    printf '%s\n' 'held=do-not-merge'
    echo "pr-finish-deferred-merge: PR #$PR held by do-not-merge (operator hold); skipping merge, will resume if removed." >&2
    if [[ -n "$preflight_stderr" ]]; then
      echo "  Preflight diagnostic:" >&2
      printf '%s\n' "$preflight_stderr" | sed 's/^/    /' >&2
    fi
    exit 9
  fi
  echo "pr-finish-deferred-merge: preflight refused PR #$PR with rc=$preflight_rc — not merging." >&2
  echo "  Preflight diagnostic:" >&2
  printf '%s\n%s\n' "$preflight_stdout" "$preflight_stderr" | sed '/^$/d; s/^/    /' >&2
  exit 2
fi

# Step 4: complete the merge.
echo "pr-finish-deferred-merge: PR #$PR has a current-SHA deferral to ${defer_target_kind} #$followup_pr (state=$followup_state) and preflight is OK."
echo "  Defer first line: $defer_first_line"
echo "  Completing the merge via ``guarded-gh-pr-merge.sh``."

# Retarget any stacked child PRs (targeting THIS PR's head branch)
# to THIS PR's base BEFORE merging — otherwise the repo's
# "auto-delete head branch after merge" setting deletes the parent's
# branch and GitHub auto-closes every child PR that targeted it.
# Retargeting is metadata-only; it doesn't touch any commit.
# Origin: QTP #2301 (2026-05-20) — closed 3 s after #2300 merged
# because the daemon couldn't retarget pre-merge due to a parallel
# writer-lease conflict it was escalating.
retarget_script="$(dirname "${BASH_SOURCE[0]}")/pr-retarget-stacked-children.sh"
if [[ -x "$retarget_script" ]]; then
  retarget_args=("$PR" "--repo" "$REPO")
  if [[ "$DRY_RUN" == "1" ]]; then
    retarget_args+=("--dry-run")
  fi
  if ! bash "$retarget_script" "${retarget_args[@]}"; then
    echo "pr-finish-deferred-merge: pr-retarget-stacked-children.sh failed; refusing to merge parent until stacked children are safely retargeted." >&2
    exit 2
  fi
else
  # Fail CLOSED on missing retarget helper. A missing helper is an
  # unsafe state — merging the parent without retargeting stacked
  # children means GitHub auto-closes them when the parent's head
  # branch is deleted on merge. The previous WARNING+continue path
  # masked that as "best-effort" but the resulting auto-close is
  # silent and recoverable only by re-opening each child manually.
  # (KLLM PR #380 round-1 finding.)
  echo "pr-finish-deferred-merge: FAIL — pr-retarget-stacked-children.sh not found at $retarget_script. Stacked children would auto-close on parent merge; refusing to proceed. Fix the script path or pass --skip-retarget to bypass." >&2
  exit 2
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "  [--dry-run] would run: bash guarded-gh-pr-merge.sh $PR --repo $REPO --squash --delete-branch"
  exit 0
fi

# Pre-merge attribution comment. The local agent-audit log (next
# step) is invisible on GitHub; without this comment, the PR thread's
# last entry is whatever the deferring session posted minutes ago,
# and a reader inspecting the thread cannot tell which daemon /
# operator / host completed the actual merge. The footer carries the
# same sigil as the codex/claude daemons' other attribution posts so
# downstream tooling can grep ``<!-- hstack-attribution -->`` to
# enumerate daemon-driven activity. Best-effort: a transient gh
# failure here MUST NOT block the merge itself — log and continue.
_attribution_kind="${HSTACK_DAEMON_KIND:-pr-finish-deferred-merge}"
_attribution_agent="${OWN_PR_DAEMON_AGENT:-${CLAUDE_AGENT:-${HSTACK_DAEMON_AGENT:-unknown}}}"
_attribution_host="${HSTACK_DAEMON_HOST:-$(hostname)}"
_attribution_ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
_premerge_body="🔧 Merging deferred parent via \`pr-finish-deferred-merge.sh\` (deferral target: ${defer_target_kind} #${followup_pr}).

---
<!-- hstack-attribution -->
<sub>🤖 ${_attribution_kind} · agent=${_attribution_agent} · host=${_attribution_host} · pid=$$ · ${_attribution_ts} · event=pre-merge defer_target=${defer_target_kind}#${followup_pr}</sub>
"
if ! _premerge_comment_output="$(gh pr comment "$PR" --repo "$REPO" --body "$_premerge_body" 2>&1)"; then
  if [[ -n "$_premerge_comment_output" ]]; then
    echo "pr-finish-deferred-merge: WARNING — failed to post pre-merge attribution comment for PR #$PR in $REPO; gh said: $_premerge_comment_output; proceeding with merge." >&2
  else
    echo "pr-finish-deferred-merge: WARNING — failed to post pre-merge attribution comment for PR #$PR in $REPO; gh returned no diagnostic text; proceeding with merge." >&2
  fi
fi

guarded_merge_script="$(dirname "${BASH_SOURCE[0]}")/guarded-gh-pr-merge.sh"
if [[ ! -x "$guarded_merge_script" ]]; then
  echo "pr-finish-deferred-merge: FAIL — guarded-gh-pr-merge.sh not found at $guarded_merge_script. Final merge must route through the shared guarded chokepoint; refusing to run a bare gh pr merge." >&2
  exit 1
fi
guarded_output=""
guarded_rc=0
set +e
if [[ -n "$LEASE_REPO_ROOT" ]]; then
  guarded_output="$( (cd "$LEASE_REPO_ROOT" && bash "$guarded_merge_script" "$PR" --repo "$REPO" --squash --delete-branch) 2>&1)"
  guarded_rc=$?
else
  guarded_output="$(bash "$guarded_merge_script" "$PR" --repo "$REPO" --squash --delete-branch 2>&1)"
  guarded_rc=$?
fi
set -e
if [[ -n "$guarded_output" ]]; then
  printf '%s\n' "$guarded_output"
fi
# rc 14 = merged, but the branch moved past the merged head (lost commits,
# hstack#3119) or could not be re-read: the merge is real, so report it, then
# still exit 14.
if [[ "$guarded_rc" -eq 14 ]]; then
  echo "pr-finish-deferred-merge: PR #$PR merged (deferred to ${defer_target_kind} #$followup_pr), but commits pushed after verification did NOT reach the base, or the branch could not be re-read to rule that out (see the ERROR line above); exiting 14." >&2
  exit 14
fi
if [[ "$guarded_rc" -ne 0 ]]; then
  if [[ "$guarded_rc" -eq 9 ]] || grep -qx 'held=do-not-merge' <<<"$guarded_output"; then
    echo "pr-finish-deferred-merge: PR #$PR held by do-not-merge (operator hold); skipping merge, will resume if removed." >&2
    exit 9
  fi
  echo "pr-finish-deferred-merge: guarded-gh-pr-merge.sh failed for PR #$PR. Inspect the error above and retry." >&2
  exit 1
fi

echo "pr-finish-deferred-merge: PR #$PR merged (deferred to ${defer_target_kind} #$followup_pr)."
exit 0
