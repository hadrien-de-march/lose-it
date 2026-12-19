"""Child shell script, parts 1-6 of 16 (joined in order by ``_child_salvage``).

Pure text: each part returns its slice of the script verbatim; the split exists only
to keep every function and module under the size caps (#1489).
"""

from __future__ import annotations

from codex_own_pr._child_script_vars import ScriptVars


def part_01(v: ScriptVars) -> str:
    return (
        "set -euo pipefail\n"
        f"export {v.repo_worktree_root_var}={v.escaped_worktree_root}\n"
        f"{v.shared_repo_export}"
        f"export {v.repo_claim_token_var}={v.claim_token_segment}-{v.escaped_pr_number}-$$-$(date +%s)\n"
        # ``PR_NUMBER`` is exported so the salvage-push step in the
        # cleanup trap can fetch the PR's head branch via ``gh pr
        # view`` at exit time. Without it the trap has no way to
        # know which remote branch to push to.
        f"export PR_NUMBER={v.escaped_pr_number}\n"
        "unset TERM_SESSION_ID\n"
        "lease_heartbeat_pid=\"\"\n"
        "lease_owner_pid=\"$BASHPID\"\n"
        'lease_heartbeat_failed_file="${TMPDIR:-/tmp}/hstack-codex-lease-heartbeat-failed-${BASHPID}"\n'
        'runner_pid_file="${TMPDIR:-/tmp}/hstack-codex-runner-pid-${BASHPID}"\n'
        'rm -f "$lease_heartbeat_failed_file" "$runner_pid_file"\n'
        'if [[ -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" ]]; then\n'
        "  (\n"
        "    lease_sleep_pid=\"\"\n"
        "    trap '[[ -n \"${lease_sleep_pid:-}\" ]] && kill \"$lease_sleep_pid\" >/dev/null 2>&1 || true; exit 0' INT TERM\n"
        "    while true; do\n"
        '      sleep "${HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS:-60}" &\n'
        "      lease_sleep_pid=$!\n"
        '      wait "$lease_sleep_pid" || exit 0\n'
        "      lease_sleep_pid=\"\"\n"
        "      lease_heartbeat_output=\"\"\n"
        f'      if ! lease_heartbeat_output="$(python3 {v.escaped_lease_script} heartbeat "$PR_NUMBER" '
        f'--repo-root {v.escaped_shared_repo_root} '
        '--token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then\n'
    )

def part_02(v: ScriptVars) -> str:
    return (
        '        echo "ERROR: PR writer lease heartbeat failed for PR #${PR_NUMBER}: ${lease_heartbeat_output}" >&2\n'
        '        touch "$lease_heartbeat_failed_file" >/dev/null 2>&1 || true\n'
        '        runner_pid="$(cat "$runner_pid_file" 2>/dev/null || true)"\n'
        '        if [[ -n "$runner_pid" ]]; then\n'
        '          pkill -TERM -P "$runner_pid" >/dev/null 2>&1 || true\n'
        '          kill -TERM "$runner_pid" >/dev/null 2>&1 || true\n'
        "        fi\n"
        '        kill -TERM "$lease_owner_pid" >/dev/null 2>&1 || true\n'
        "        exit 1\n"
        "      fi\n"
        "    done\n"
        "  ) &\n"
        "  lease_heartbeat_pid=$!\n"
        "fi\n"
        "cleanup() {\n"
        "  local rc=$?\n"
        # Move to a guaranteed-existing directory before any cleanup
        # subprocess. If WORKTREE_PATH was purged while the child ran
        # (parent rm -rf, external operator cleanup), the trap fires
        # from a deleted cwd and every subsequent python3 fork crashes
        # with "Fatal Python error: error evaluating path" on startup
        # — masking the cleanup work behind a shell-init crash and
        # leaving the PR writer lease held until manual recovery.
        # hstack#911.
        f"  cd {v.escaped_shared_repo_root} 2>/dev/null \\\n"
        '    || cd "${TMPDIR:-/tmp}" 2>/dev/null \\\n'
        "    || cd / 2>/dev/null \\\n"
        "    || true\n"
        '  if [[ -n "${lease_heartbeat_pid:-}" ]]; then\n'
        '    kill "$lease_heartbeat_pid" >/dev/null 2>&1 || true\n'
        '    wait "$lease_heartbeat_pid" >/dev/null 2>&1 || true\n'
        "  fi\n"
    )

def part_03(_v: ScriptVars) -> str:
    return (
        '  if [[ -f "$lease_heartbeat_failed_file" ]]; then\n'
        '    runner_pid="$(cat "$runner_pid_file" 2>/dev/null || true)"\n'
        '    if [[ -n "$runner_pid" ]]; then\n'
        '      pkill -TERM -P "$runner_pid" >/dev/null 2>&1 || true\n'
        '      kill -TERM "$runner_pid" >/dev/null 2>&1 || true\n'
        "    fi\n"
        '    rm -f "$lease_heartbeat_failed_file" "$runner_pid_file"\n'
        '    echo "ERROR: preserving PR writer lease after heartbeat failure; runner may still be shutting down" >&2\n'
        "    exit $rc\n"
        "  fi\n"
        '  rm -f "$runner_pid_file"\n'
        '  if [[ -n "${WORKTREE_PATH:-}" && -d "$WORKTREE_PATH" ]]; then\n'
        '    local release_target="${HSTACK_WORKTREE_SLOT:-${WORKTREE_PATH:-}}"\n'
        '    local cleanup_log_dir="${TMPDIR:-/tmp}"\n'
        '    if [[ ! -d "$cleanup_log_dir" || ! -w "$cleanup_log_dir" ]]; then\n'
        '      if [[ -d /tmp && -w /tmp ]]; then\n'
        '        echo "WARNING: cleanup log dir $cleanup_log_dir unavailable; falling back to /tmp" >&2\n'
        '        cleanup_log_dir="/tmp"\n'
        '      elif [[ -n "${HOME:-}" && -d "${HOME}" && -w "${HOME}" ]]; then\n'
        '        echo "WARNING: cleanup log dir $cleanup_log_dir unavailable and /tmp is unusable; falling back to HOME=$HOME" >&2\n'
        '        cleanup_log_dir="$HOME"\n'
        '      else\n'
        '        echo "WARNING: cleanup log dir $cleanup_log_dir unavailable, /tmp is unusable, and HOME is not writable; cleanup transcripts disabled" >&2\n'
        '        cleanup_log_dir=""\n'
    )

def part_04(v: ScriptVars) -> str:
    return (
        '      fi\n'
        '    fi\n'
        '    local release_log="/dev/null"\n'
        '    if [[ -n "$cleanup_log_dir" ]]; then\n'
        '      release_log="${cleanup_log_dir}/own-pr-release-$$.log"\n'
        '    fi\n'
        f'    if [[ -n "${{{v.repo_runtime_state_var}:-}}" ]]; then\n'
        '      local final_local_head_oid="" final_local_head_probe=""\n'
        '      if final_local_head_probe="$(cd "$WORKTREE_PATH" && git rev-parse HEAD 2>&1)"; then\n'
        '        :\n'
        '      else\n'
        '        echo "WARNING: failed to record final_local_head_oid for $WORKTREE_PATH: $final_local_head_probe" >&2\n'
        '        final_local_head_probe=""\n'
        '      fi\n'
        '      if [[ -n "$final_local_head_probe" ]]; then\n'
        '        final_local_head_oid="$final_local_head_probe"\n'
        f'        if ! printf "final_local_head_oid=%s\\n" "$final_local_head_oid" >> "${{{v.repo_runtime_state_var}}}"; then\n'
        f'          echo "WARNING: failed to persist final_local_head_oid to ${{{v.repo_runtime_state_var}}}" >&2\n'
        '        fi\n'
        '      fi\n'
        '    fi\n'
        # Pre-release cleanup. The daemon child owns this slot. On
        # exit, three states matter:
        #   * untracked-only scratch (__pycache__, .pytest_cache,
        #     transient logs) → safe to ``git checkout -- . && git clean -fdx``;
        #     release succeeds, slot freed.
        #   * tracked-file modifications (agent edited code but didn't
        #     commit — push failure, interrupt, context exhaustion) →
        #     this is RECOVERABLE work that must not be silently
        #     destroyed AND a slot leak is unacceptable. Resolution:
        #     ``git stash push -u`` with a labeled stash entry
        #     (``auto-stash <PR> <timestamp> <branch>``) preserves the
        #     work in the worktree's local stash store, then reset+clean
        #     frees the tree, then release succeeds. Operator recovery
        #     is ``cd <slot> && git stash list`` to inspect, ``git stash
        #     apply stash@{N}`` to restore. The stash is loud-logged on
        #     stderr so the operator sees the entry name.
        #   * git error (corrupt repo, permission, missing HEAD) →
        #     surface stderr, skip everything, slot leaks loud.
        # Prior ``preserve unflushed work AND leak the slot by design``
        # behavior (PR #230 round-3) cost real operator time on every
        # daemon-child failure and forced manual ``release --force``
        # cycles; the stash bypass keeps the recoverability guarantee
        # without the leak (issue #229 + QTP daemon wedge live-reported
        # 2026-04-25).
        '    local reset_failed=0 diff_err diff_rc=0 stash_label="" current_branch=""\n'
        '    diff_err="$(cd "$WORKTREE_PATH" && git diff --quiet HEAD 2>&1)" || diff_rc=$?\n'
        '    case "$diff_rc" in\n'
    )

def part_05(_v: ScriptVars) -> str:
    return (
        '      0)\n'
        '        if ! (cd "$WORKTREE_PATH" && git checkout -- . && git clean -fdx) >>"$release_log" 2>&1; then\n'
        '          reset_failed=1\n'
        '          echo "WARNING: pre-release reset failed in $WORKTREE_PATH (continuing to release)" >&2\n'
        '        fi\n'
        '        ;;\n'
        '      1)\n'
        '        current_branch="$(cd "$WORKTREE_PATH" && git rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown-branch)"\n'
        # Label includes pid + nanosecond timestamp + branch so it is
        # unique across concurrent daemon-children in the same repo —
        # even ones that fire in the same wall-clock second.
        '        stash_label="auto-stash daemon-child pid=$$ $(date -u +%Y-%m-%dT%H:%M:%S.%NZ) ${current_branch}"\n'
        '        if (cd "$WORKTREE_PATH" && git stash push --include-untracked -m "$stash_label") >>"$release_log" 2>&1; then\n'
        # ``refs/stash`` is REPO-SHARED across worktrees; ``stash@{0}``
        # shifts whenever any other daemon-child stashes in the same
        # repo, so a recovery message that points at ``stash@{0}`` (or
        # any racy post-push ``rev-parse stash@{0}``) can restore the
        # WRONG PR\'s saved work. Search the entire stash list for our
        # UNIQUE label (pid+ns-ts+branch) — that label was captured
        # BEFORE push and identifies our entry regardless of how many
        # other stashes interleaved between push and lookup. (QTP
        # #1602 reviewer HIGH 1, plus the round-2 reviewer HIGH 1
        # follow-up that flagged the rev-parse race.)
        '          local stash_sha\n'
        '          stash_sha="$(cd "$WORKTREE_PATH" && git stash list --format=\'%H %gs\' 2>/dev/null | awk -v lbl="$stash_label" \'index($0, lbl) {print $1; exit}\')"\n'
        '          if [[ -n "$stash_sha" ]]; then\n'
        '            echo "NOTE: tracked-file modifications in $WORKTREE_PATH stashed as commit $stash_sha (label: \\"$stash_label\\") — recover with: cd \\"$WORKTREE_PATH\\" && git stash apply $stash_sha (the stash COMMIT SHA is stable AND was located by unique label, not by positional ref, so concurrent daemon-child stashes cannot have shifted the lookup)" >&2\n'
        '          else\n'
        '            echo "NOTE: tracked-file modifications in $WORKTREE_PATH stashed (label: \\"$stash_label\\") but the label-keyed lookup found no matching stash entry — recover by searching: cd \\"$WORKTREE_PATH\\" && git stash list | grep -F \\"$stash_label\\"" >&2\n'
        '          fi\n'
        '          if ! (cd "$WORKTREE_PATH" && git checkout -- . && git clean -fdx) >>"$release_log" 2>&1; then\n'
        '            reset_failed=1\n'
        '            echo "WARNING: post-stash reset failed in $WORKTREE_PATH (stash $stash_label preserved; continuing to release)" >&2\n'
        '          fi\n'
        '        else\n'
        '          reset_failed=1\n'
        '          echo "ERROR: git stash push failed in $WORKTREE_PATH; skipping reset — release will refuse on dirty (transcript follows)" >&2\n'
    )

def part_06(_v: ScriptVars) -> str:
    return (
        '          cat "$release_log" >&2\n'
        '        fi\n'
        '        ;;\n'
        '      *)\n'
        '        echo "ERROR: pre-release diff probe failed in $WORKTREE_PATH (git rc=$diff_rc): $diff_err — preserving worktree, skipping reset" >&2\n'
        '        ;;\n'
        '    esac\n'
        # Salvage-push: if the local branch has commits ahead of the
        # PR's remote head AND those commits fast-forward, push them
        # BEFORE the release. The pattern this prevents (live QTP
        # report 2026-04-26 on PR #1576): every cycle's daemon child
        #   1. claims a fresh worktree carved from the PR head
        #   2. does the Step 0 stale-base merge (origin/main →
        #      local), creating a merge commit
        #   3. starts working, hits a snag (test failure, runtime
        #      cap, idle timeout)
        #   4. dies, trap runs auto-stash + quarantine
        #   5. slot frees, next cycle starts FRESH from PR head
        # Result: the merge-from-main commit is recreated every
        # cycle, NEVER pushed, the PR makes zero remote progress.
        # The salvage-push lands the merge (and any actual fix
        # commits the agent did make before dying) on the remote PR
        # head so the next cycle inherits a non-stale base. CI will
        # surface any breakage; the prior failure mode hid all
        # progress in the sidecar where the next cycle could not
        # reach it. Push is non-force AND HEAD must be a descendant
        # of ``origin/<pr_head>`` — if either guard fails, we fall
        # through to the existing quarantine path. ``gh pr view`` is
        # the source of truth for the PR head branch name; no
        # daemon-side knowledge required. PR_NUMBER is exported by
        # the parent shell.
        '    local salvage_pushed=0 pr_head=""\n'
        '    if [[ -n "${PR_NUMBER:-}" ]] && command -v gh >/dev/null 2>&1; then\n'
        '      local pr_head_lookup_log="/dev/null"\n'
        '      if [[ -n "$cleanup_log_dir" ]]; then\n'
        '        pr_head_lookup_log="${cleanup_log_dir}/own-pr-salvage-head-$$.log"\n'
        '      fi\n'
        '      if ! pr_head="$(cd "$WORKTREE_PATH" && gh pr view "$PR_NUMBER" --json headRefName --jq .headRefName 2>"$pr_head_lookup_log")"; then\n'
        '        echo "NOTE: salvage-push skipped because gh pr view could not resolve the head branch for PR #${PR_NUMBER}; falling through to quarantine. Transcript:" >&2\n'
        '        cat "$pr_head_lookup_log" >&2\n'
        '        pr_head=""\n'
        '      fi\n'
        '      if [[ "$pr_head_lookup_log" != "/dev/null" ]]; then rm -f "$pr_head_lookup_log"; fi\n'
        '    fi\n'
        # Resolve the sidecar path UPFRONT, before any salvage logic
        # branch can short-circuit. The trap-exit cleanup
        # (rm -f "$sidecar_path") below uses this to invalidate the
        # sidecar regardless of which branch the salvage logic took
        # — fetch failure, FF-only, multi-merge refusal, or
        # validated push (hstack#297 round-9 HIGH). Without upfront
        # resolution, an early exit leaves the sidecar persistent and
        # a later cycle could reuse a stale record.
        '    local sidecar_path=""\n'
        '    if [[ -n "${WORKTREE_PATH:-}" && -d "${WORKTREE_PATH:-}" ]]; then\n'
        '      local _early_git_dir=""\n'
        '      if _early_git_dir="$(cd "$WORKTREE_PATH" && git rev-parse --git-dir 2>/dev/null)"; then\n'
    )


PARTS = (part_01, part_02, part_03, part_04, part_05, part_06,)
