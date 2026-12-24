"""Child shell script, parts 7-12 of 16 (joined in order by ``_child_salvage``).

Pure text: each part returns its slice of the script verbatim; the split exists only
to keep every function and module under the size caps (#1489).
"""

from __future__ import annotations

from codex_own_pr._child_script_vars import ScriptVars


def part_07(_v: ScriptVars) -> str:
    return (
        '        if [[ "$_early_git_dir" != /* ]]; then _early_git_dir="$WORKTREE_PATH/$_early_git_dir"; fi\n'
        '        sidecar_path="$_early_git_dir/own-pr-merged-base"\n'
        '      fi\n'
        '      unset _early_git_dir\n'
        '    fi\n'
        '    if [[ -n "$pr_head" ]]; then\n'
        '      local salvage_log="/dev/null"\n'
        '      if [[ -n "$cleanup_log_dir" ]]; then\n'
        '        salvage_log="${cleanup_log_dir}/own-pr-salvage-$$.log"\n'
        '      fi\n'
        '      local salvage_tracking_ref="refs/own-pr-salvage/${PR_NUMBER}-$$"\n'
        # Fetch the live PR head into a unique temp ref and probe THAT
        # object directly. Using ``origin/<pr_head>`` couples the
        # salvage logic to a repo-shared tracking ref that may be
        # missing/stale in a fresh worktree or changed by other git
        # activity. The temp ref gives us a deterministic object to
        # compare against and keeps failures loud in one transcript.
        '      if (cd "$WORKTREE_PATH" && git fetch --quiet --no-tags --no-write-fetch-head --refmap= origin "refs/heads/${pr_head}:${salvage_tracking_ref}") >>"$salvage_log" 2>&1; then\n'
        '        local ahead=0 ahead_probe=""\n'
        '        local ahead_probe_failed=0\n'
        '        if ahead_probe="$(cd "$WORKTREE_PATH" && git rev-list --count "${salvage_tracking_ref}..HEAD" 2>>"$salvage_log")"; then\n'
        '          ahead="$ahead_probe"\n'
        '        else\n'
        '          ahead_probe_failed=1\n'
        '          echo "NOTE: salvage-push ahead-count probe failed for ${salvage_tracking_ref} (${pr_head}) in $WORKTREE_PATH; falling through to quarantine. Salvage-push transcript:" >&2\n'
        '          cat "$salvage_log" >&2\n'
        '        fi\n'
        '        local descended=0\n'
        '        local merge_base_rc=0\n'
        '        if (cd "$WORKTREE_PATH" && git merge-base --is-ancestor "$salvage_tracking_ref" HEAD) 2>>"$salvage_log"; then\n'
    )

def part_08(_v: ScriptVars) -> str:
    return (
        '          descended=1\n'
        '        else\n'
        '          merge_base_rc=$?\n'
        '          if [[ "$merge_base_rc" -gt 1 ]]; then\n'
        '            echo "NOTE: salvage-push descendant probe failed for ${salvage_tracking_ref} (${pr_head}) in $WORKTREE_PATH; falling through to quarantine. Salvage-push transcript:" >&2\n'
        '            cat "$salvage_log" >&2\n'
        '          fi\n'
        '        fi\n'
        # Sidecar-based wrong-base-publish guard (hstack#297 round-5
        # HIGH redesign). The agent's merge step writes
        # ``.git/own-pr-merged-base`` containing TWO lines:
        #   line 1: branch name fetched (e.g. ``main`` or
        #           ``feature/parent``).
        #   line 2: the OID of ``origin/<branch>`` at fetch time
        #           — this is parent[1] of the resulting stale-base
        #           merge.
        # The salvage trap reads the sidecar and validates against the
        # LIVE PR state at exit time:
        #   1. ``live_base_name == sidecar_branch`` — catches retarget
        #      to a different base branch (cycle-6 HIGH).
        #   2. ``sidecar_oid is_ancestor live_base_oid`` — catches
        #      force-push/rebase of the same base (round-5 HIGH);
        #      a normal advance (base + new commits on top) keeps
        #      sidecar_oid as an ancestor of live_oid.
        # Both checks must pass; either failure refuses salvage with
        # a specific diagnostic.
        #
        # The sidecar is ONLY required if there is a merge commit in
        # the salvage range — fast-forward / non-merge-only ranges
        # have no merge to validate against the base, so they pass
        # without the sidecar. Without this gate, ahead-only fix
        # commits made without a stale-base merge step would be
        # quarantined unnecessarily (hstack#297 round-6 HIGH).
        #
        # If the sidecar file is absent AND a merge IS in the range,
        # the agent merged but did not record the base. FAIL-CLOSED:
        # refuse salvage. Per hstack's ``Fail more — no hidden
        # failures`` rule.
        '        local retarget_check_passed=0\n'
        # NOTE: do NOT redeclare ``local sidecar_path=""`` here. ``local``
        # is FUNCTION-scoped in bash; a redundant ``local sidecar_path=""``
        # at this site re-zeros the variable already resolved above (line
        # ~212) and assigned at line ~217. The merge-range validation
        # block immediately after would then unconditionally fall through
        # the ``elif [[ -z "$sidecar_path" ]]`` refusal branch, breaking
        # all single-merge salvage even when the sidecar exists and was
        # correctly resolved (hstack#371; surfaced on QTP#1721 round-1
        # review HIGH).
        '        local merges_in_range=0\n'
        '        if [[ "$ahead_probe_failed" -eq 0 && "$merge_base_rc" -le 1 && "$ahead" -gt 0 && "$descended" -eq 1 ]]; then\n'
        '          local merges_count_probe=""\n'
        '          if merges_count_probe="$(cd "$WORKTREE_PATH" && git rev-list --count --merges "${salvage_tracking_ref}..HEAD" 2>>"$salvage_log")"; then\n'
        '            merges_in_range="$merges_count_probe"\n'
        '          else\n'
        '            echo "NOTE: salvage-push refused: failed to count merge commits in salvage range ${salvage_tracking_ref}..HEAD; cannot decide whether sidecar validation is required. Falling through to quarantine. Salvage-push transcript:" >&2\n'
        '            cat "$salvage_log" >&2\n'
        '            merges_in_range="UNKNOWN"\n'
        '          fi\n'
        '          if [[ "$merges_in_range" == "0" ]]; then\n'
        # No merge in salvage range — only fast-forward / non-merge
        # commits on top of the live PR head. There is no merge whose
        # base parent could differ from the live base, so the wrong-
        # base-publish failure mode does not apply. Pass without the
        # sidecar. CI on the PR will surface any breakage.
        '            retarget_check_passed=1\n'
        '          elif [[ "$merges_in_range" == "UNKNOWN" ]]; then\n'
        '            :\n'  # already refused above
        # The own-pr-merged-base sidecar records ONE merge (the
        # most-recent stale-base merge). With multiple merges in the
        # range, only the last is covered by the sidecar — earlier
        # merges could be against a wrong/rebased base and still slip
        # through if validated only via the sidecar's last record.
        # Refuse multi-merge ranges fail-closed (hstack#297 round-7
        # HIGH). The agent's prompt does Step 0 ONCE per cycle, so
        # multi-merge ranges should not occur in the normal flow;
        # if they do, the agent did something unusual and operator
        # review (manual push if confident) is the right path.
        '          elif [[ "$merges_in_range" -gt 1 ]]; then\n'
    )

def part_09(_v: ScriptVars) -> str:
    return (
        '            echo "NOTE: salvage-push refused: salvage range ${salvage_tracking_ref}..HEAD contains ${merges_in_range} merge commits, but the own-pr-merged-base sidecar records only the last merge. Earlier merges in the range cannot be validated against the live base. Refusing fail-closed. Falling through to quarantine; operator can manually push if confident every merge in the range was made against the right base. Salvage-push transcript:" >&2\n'
        '            cat "$salvage_log" >&2\n'
        '          elif [[ -z "$sidecar_path" ]]; then\n'
        '            echo "NOTE: salvage-push refused: failed to resolve .git dir in $WORKTREE_PATH at trap startup; cannot read own-pr-merged-base sidecar. Falling through to quarantine; operator can manually push if confident the PR base is unchanged. Salvage-push transcript:" >&2\n'
        '            cat "$salvage_log" >&2\n'
        '          else\n'
        '          if [[ -n "$sidecar_path" ]]; then\n'
        '            if [[ ! -f "$sidecar_path" ]]; then\n'
        '              echo "NOTE: salvage-push refused: salvage range contains ${merges_in_range} merge commit(s) but own-pr-merged-base sidecar (${sidecar_path}) is missing — the agent merged a base but did not record its branch name + OID. Cannot verify the merge was against the right base. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '              cat "$salvage_log" >&2\n'
        '            else\n'
        '              local sidecar_branch=""\n'
        '              local sidecar_oid=""\n'
        '              if ! { read -r sidecar_branch && read -r sidecar_oid; } < "$sidecar_path"; then\n'
        '                echo "NOTE: salvage-push refused: own-pr-merged-base sidecar (${sidecar_path}) is malformed — expected two lines (branch name, OID), got an unparsable file. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '                cat "$salvage_log" >&2\n'
        '              elif [[ -z "$sidecar_branch" || -z "$sidecar_oid" ]]; then\n'
        '                echo "NOTE: salvage-push refused: own-pr-merged-base sidecar (${sidecar_path}) has empty branch=\'${sidecar_branch}\' and/or oid=\'${sidecar_oid}\'. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '                cat "$salvage_log" >&2\n'
        '              else\n'
        '                local live_base=""\n'
        '                local live_oid=""\n'
        '                local live_lookup_log="/dev/null"\n'
        '                if [[ -n "$cleanup_log_dir" ]]; then\n'
    )

def part_10(_v: ScriptVars) -> str:
    return (
        '                  live_lookup_log="${cleanup_log_dir}/own-pr-salvage-livebase-$$.log"\n'
        '                fi\n'
        # Re-query gh pr view AND fetch the live base tip in one
        # subshell so both stderr streams route to the same log
        # (per round-4 MEDIUM about diagnosability).
        '                if live_base="$(cd "$WORKTREE_PATH" && gh pr view "$PR_NUMBER" --json baseRefName --jq .baseRefName 2>"$live_lookup_log")"; then\n'
        '                  if [[ "$live_base" != "$sidecar_branch" ]]; then\n'
        '                    echo "NOTE: salvage-push refused: PR #${PR_NUMBER} was retargeted from ${sidecar_branch} (recorded at agent merge time) to ${live_base} (live at salvage time) — the agent\'s merge was against the OLD base and must NOT be published to the PR\'s NEW base. Falling through to quarantine; operator can manually push if desired. Salvage-push transcript:" >&2\n'
        '                    cat "$salvage_log" >&2\n'
        '                  else\n'
        # Sole-merge-parent check (hstack#337): the merge-count gate
        # and the live-base check together do NOT verify that the
        # actual merge being published has ``sidecar_oid`` as one of
        # its parents. With exactly one merge in the salvage range,
        # if that merge happens to be a different agent/manual merge
        # created later in the cycle (unrelated to the recorded
        # stale-base merge), the trap could publish that unrelated
        # merge as long as the sidecar happens to describe an
        # unchanged base. Resolve the sole merge in range and assert
        # ``sidecar_oid`` is in its parent set BEFORE falling into
        # the existing live-base ancestry check; refuse fail-closed
        # otherwise. Round-3 review HIGH on QTP #1693.
        '                    local sole_merge="" sole_merge_parents="" sole_merge_check=0\n'
        '                    if sole_merge="$(cd "$WORKTREE_PATH" && git rev-list --merges --max-count=1 "${salvage_tracking_ref}..HEAD" 2>>"$salvage_log")" && [[ -n "$sole_merge" ]]; then\n'
        '                      if sole_merge_parents="$(cd "$WORKTREE_PATH" && git rev-list --parents -n 1 "$sole_merge" 2>>"$salvage_log")"; then\n'
        '                        if [[ " $sole_merge_parents " == *" $sidecar_oid "* ]]; then\n'
        '                          sole_merge_check=1\n'
        '                        fi\n'
        '                      fi\n'
        '                    fi\n'
        '                    if [[ "$sole_merge_check" -ne 1 ]]; then\n'
        '                      echo "NOTE: salvage-push refused: sole merge commit ${sole_merge:-<unresolved>} in salvage range ${salvage_tracking_ref}..HEAD does NOT have sidecar_oid ${sidecar_oid} as a parent (resolved parents: ${sole_merge_parents:-<unresolved>}). The merge being considered for publication is NOT the one the sidecar recorded — publishing it would leak an unrelated merge. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '                      cat "$salvage_log" >&2\n'
        '                    else\n'
        '                    local live_base_ref="refs/own-pr-salvage-livebase/${PR_NUMBER}-$$"\n'
        '                    if (cd "$WORKTREE_PATH" && git fetch --quiet --no-tags --no-write-fetch-head --refmap= origin "refs/heads/${live_base}:${live_base_ref}") >>"$salvage_log" 2>&1; then\n'
        '                      if live_oid="$(cd "$WORKTREE_PATH" && git rev-parse "$live_base_ref" 2>>"$salvage_log")"; then\n'
        '                        if [[ "$live_oid" == "$sidecar_oid" ]]; then\n'
        '                          retarget_check_passed=1\n'
    )

def part_11(_v: ScriptVars) -> str:
    return (
        '                        else\n'
        '                          local ancestry_rc=0\n'
        '                          (cd "$WORKTREE_PATH" && git merge-base --is-ancestor "$sidecar_oid" "$live_base_ref") 2>>"$salvage_log"\n'
        '                          ancestry_rc=$?\n'
        '                          if [[ "$ancestry_rc" -eq 0 ]]; then\n'
        '                            retarget_check_passed=1\n'
        '                          elif [[ "$ancestry_rc" -eq 1 ]]; then\n'
        '                            echo "NOTE: salvage-push refused: origin/${live_base} has been force-pushed or rebased — recorded merge-base OID ${sidecar_oid} (from agent merge) is NOT an ancestor of live tip ${live_oid}. Publishing the agent\'s merge would publish a stale-base merge against rewritten history. Falling through to quarantine; operator can manually push if confident the rewrite is intentional. Salvage-push transcript:" >&2\n'
        '                            cat "$salvage_log" >&2\n'
        '                          else\n'
        '                            echo "NOTE: salvage-push refused: git merge-base --is-ancestor probe failed (rc=${ancestry_rc}) for sidecar OID ${sidecar_oid} vs live ${live_base_ref}; an unhealthy-repo / missing-object / permission failure cannot be distinguished from a force-push case — failing closed. Salvage-push transcript:" >&2\n'
        '                            cat "$salvage_log" >&2\n'
        '                          fi\n'
        '                        fi\n'
        '                      else\n'
        '                        echo "NOTE: salvage-push refused: failed to resolve OID for ${live_base_ref}; cannot verify base is not force-pushed. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '                        cat "$salvage_log" >&2\n'
        '                      fi\n'
        # Cleanup probe rc-split: rc=0 ref exists → delete; rc=1 ref
        # absent (expected when fetch failed before creating it); rc>1
        # real git failure (corrupt/permission). Surface a WARNING for
        # rc>1 so operators see why the temp ref was left behind, not
        # silently skip cleanup (hstack#297 round-6 MEDIUM).
        '                      local lbr_rc=0\n'
        '                      (cd "$WORKTREE_PATH" && git rev-parse --verify --quiet "$live_base_ref" >/dev/null) 2>>"$salvage_log"\n'
        '                      lbr_rc=$?\n'
        '                      if [[ "$lbr_rc" -eq 0 ]]; then\n'
        '                        (cd "$WORKTREE_PATH" && git update-ref -d "$live_base_ref") >>"$salvage_log" 2>&1 || \\\n'
        '                          echo "WARNING: failed to delete temporary live-base ref ${live_base_ref} in $WORKTREE_PATH; stale refs can poison future pre-fetches. Salvage-push transcript above." >&2\n'
    )

def part_12(_v: ScriptVars) -> str:
    return (
        '                      elif [[ "$lbr_rc" -ne 1 ]]; then\n'
        '                        echo "WARNING: git rev-parse --verify probe for live_base_ref ${live_base_ref} in $WORKTREE_PATH returned rc=$lbr_rc (unhealthy repo, corrupt object, or permission failure) — live-base ref cleanup skipped. Stale refs can poison future pre-fetches. Salvage-push transcript above." >&2\n'
        '                      fi\n'
        '                    else\n'
        '                      echo "NOTE: salvage-push refused: failed to fetch live base ${live_base} into ${live_base_ref}; cannot verify base is not force-pushed. Falling through to quarantine; operator can manually push if confident. Salvage-push transcript:" >&2\n'
        '                      cat "$salvage_log" >&2\n'
        '                    fi\n'
        '                    fi\n'  # close: sole-merge-parent gate (hstack#337)
        '                  fi\n'
        '                else\n'
        '                  echo "NOTE: salvage-push refused: live-base re-query via gh pr view failed at salvage time; cannot verify the PR base is unchanged from agent merge time. Refusing to risk a wrong-base publish. Falling through to quarantine; operator can manually push if confident. Transcript:" >&2\n'
        '                  cat "$live_lookup_log" >&2\n'
        '                fi\n'
        '                if [[ "$live_lookup_log" != "/dev/null" ]]; then rm -f "$live_lookup_log"; fi\n'
        '              fi\n'
        '            fi\n'
        '          fi\n'
        '          fi\n'  # close: if merges_in_range == "0" / elif / else
        '        fi\n'
        '        if [[ "$ahead_probe_failed" -eq 0 && "$merge_base_rc" -le 1 && "$ahead" -gt 0 && "$descended" -eq 1 && "$retarget_check_passed" -eq 1 ]]; then\n'
        '          if (cd "$WORKTREE_PATH" && git push origin "HEAD:refs/heads/${pr_head}") >>"$salvage_log" 2>&1; then\n'
        '            echo "NOTE: salvage-pushed $ahead local commit(s) from $WORKTREE_PATH to origin/${pr_head} before release; PR base validated against sidecar (branch=${sidecar_branch:-unknown} oid=${sidecar_oid:-unknown}) — base name unchanged AND recorded OID still ancestor of live tip. CI will surface any breakage. (Without this, every daemon-child cycle would have re-created and discarded the same commits, making zero remote progress.)" >&2\n'
        '            salvage_pushed=1\n'
        '          else\n'
    )


PARTS = (part_07, part_08, part_09, part_10, part_11, part_12,)
