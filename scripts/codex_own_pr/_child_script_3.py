"""Child shell script, parts 13-16 of 16 (joined in order by ``_child_salvage``).

Pure text: each part returns its slice of the script verbatim; the split exists only
to keep every function and module under the size caps (#1489).
"""

from __future__ import annotations

import shlex

from codex_own_pr._child_script_vars import ScriptVars


def part_13(v: ScriptVars) -> str:
    return (
        '            echo "NOTE: salvage-push of $ahead local commit(s) to origin/${pr_head} failed (likely non-fast-forward or auth issue) — falling through to quarantine. Salvage-push transcript:" >&2\n'
        '            cat "$salvage_log" >&2\n'
        '          fi\n'
        '        fi\n'
        '      else\n'
        '        echo "NOTE: salvage-push pre-fetch of ${salvage_tracking_ref} (${pr_head}) failed in $WORKTREE_PATH; falling through to quarantine. Transcript:" >&2\n'
        '        cat "$salvage_log" >&2\n'
        '      fi\n'
        '      local update_ref_rc=0\n'
        '      if ! (cd "$WORKTREE_PATH" && git update-ref -d "$salvage_tracking_ref") >>"$salvage_log" 2>&1; then\n'
        '        update_ref_rc=$?\n'
        '        echo "WARNING: failed to delete temporary salvage ref ${salvage_tracking_ref} in $WORKTREE_PATH (git rc=$update_ref_rc); stale salvage refs can poison future pre-fetches. Salvage-push transcript:" >&2\n'
        '        cat "$salvage_log" >&2\n'
        '      fi\n'
        # Sidecar invalidation (hstack#297 round-8 HIGH): delete the
        # own-pr-merged-base sidecar at the end of every salvage attempt
        # so the next daemon-child cycle starts fresh. Without this,
        # a stale sidecar from a prior cycle could be reused by a later
        # cycle whose agent merged but failed to (re-)write the sidecar
        # — silently green-lighting a salvage push with the wrong merge
        # metadata. The agent's prompt always writes a fresh sidecar
        # after every Step 0 stale-base merge, so an invalidated-and-
        # rewritten file is the steady state; deleting at trap exit
        # ensures cycles cannot inherit stale records.
        '      if [[ "$salvage_log" != "/dev/null" ]]; then rm -f "$salvage_log"; fi\n'
        '    fi\n'
        # UNCONDITIONAL sidecar invalidation. This runs OUTSIDE the
        # ``if [[ -n "$pr_head" ]]`` block so it fires regardless of
        # which path the salvage trap took — pr_head lookup failure,
        # fetch failure, FF-only, multi-merge refusal, validated push,
        # or any other early exit. Without unconditional cleanup, a
        # stale sidecar from a prior cycle could be reused by a later
        # cycle whose agent merged but failed to (re-)write the
        # sidecar (hstack#297 round-9 HIGH). The agent\'s prompt always
        # writes a fresh sidecar after every Step 0 stale-base merge,
        # so an invalidated-and-rewritten file is the steady state.
        '    if [[ -n "$sidecar_path" && -f "$sidecar_path" ]]; then\n'
        '      rm -f "$sidecar_path" || \\\n'
        '        echo "WARNING: failed to delete own-pr-merged-base sidecar ${sidecar_path} after salvage; stale sidecars from prior cycles can be reused by later cycles, undermining the wrong-base-publish guard. Operator: rm the file manually before the next cycle." >&2\n'
        '    fi\n'
        # Release failures MUST surface — silent ``|| true`` here leaks
        # claimed slots (worker exits cleanly while the lock stays held
        # with a now-orphan token). Capture stdout+stderr, print on
        # failure, and bubble rc=1 so the parent daemon records the
        # child as failed-but-with-context instead of silently-OK.
        # ``--quarantine-on-refusal`` (worktree-claim.sh v0.7.5+) is
        # the daemon-child contract: when normal release would refuse
        # because the worktree has unpublished commits OR uncommitted
        # local changes that the auto-stash above could not capture
        # (e.g. agent committed work locally but never pushed, or a
        # transient git failure during stash), migrate the worktree+
        # lock atomically to the incidents sidecar — preserves the
        # unpushed work for operator recovery via
        # ``worktree-claim.sh incidents``, frees the slot for the
        # next claim. Closes the recurring "release refused on
        # unpublished commits → slot leaked" loop that auto-stash
        # alone did not cover (live QTP daemon report 2026-04-25 on
        # PR #1576-2).
        f'    if ! (cd "$WORKTREE_PATH" && bash {v.escaped_claim_script} release --quarantine-on-refusal "$release_target") >>"$release_log" 2>&1; then\n'
        f'      echo "ERROR: failed to release claimed worktree $WORKTREE_PATH via {v.escaped_claim_script}" >&2\n'
        '      cat "$release_log" >&2\n'
        "      rc=1\n"
    )

def part_14(v: ScriptVars) -> str:
    return (
        '    elif [[ $reset_failed -eq 1 ]]; then\n'
        '      echo "NOTE: release succeeded but pre-release reset had errors; transcript:" >&2\n'
        '      cat "$release_log" >&2\n'
        "    fi\n"
        '    if [[ "$release_log" != "/dev/null" ]]; then rm -f "$release_log"; fi\n'
        "  fi\n"
        '  if [[ -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" ]]; then\n'
        '    local lease_release_output=""\n'
        f'    if ! lease_release_output="$(python3 {v.escaped_lease_script} release "$PR_NUMBER" '
        f'--repo-root {v.escaped_shared_repo_root} '
        '--token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then\n'
        '      echo "ERROR: failed to release PR writer lease for PR #${PR_NUMBER}: ${lease_release_output}" >&2\n'
        "      rc=1\n"
        "    fi\n"
        "  fi\n"
        "  exit $rc\n"
        "}\n"
        "trap cleanup EXIT INT TERM\n"
        # Exit 75 (EX_TEMPFAIL) when ``worktree-claim.sh claim`` fails
        # so the parent daemon can distinguish a recoverable pool-
        # exhaustion condition from generic child failures. ``claim``
        # already performs one auto-safe cleanup retry internally
        # (hstack#151); reaching this branch means the pool is
        # genuinely held by other live work. The daemon keys on this
        # exit code to apply a tighter backoff cap and escalate via a
        # one-shot PR comment after N consecutive exhaustions instead
        # of disappearing into a silent 300s retry loop. hstack#156.
        f'if ! claim_env_raw="$(bash {v.escaped_claim_script} claim {shlex.quote(v.claim_agent)})"; then\n'
        f'  echo "Failed to claim dedicated worktree for PR {v.pr_number} — pool exhausted." >&2\n'
        "  exit 75\n"
        "fi\n"
        # Defensive stdout filtering: ``worktree-claim.sh claim`` is
        # supposed to emit only ``export …`` lines on stdout, but any
        # accidental git output ("Deleted branch X", "Preparing
        # worktree …") would otherwise be ``eval``'d as shell commands
        # and crash the child with ``branch: command not found`` or
        # similar. Strip to export-only lines before eval, and fail
        # loud if nothing survives — that means the claim script's
        # contract broke and the canonical bug should be fixed in
        # hstack, not silently swallowed here.
        'claim_env="$(printf \'%s\\n\' "$claim_env_raw" | grep \'^export \' || true)"\n'
        'if [[ -z "$claim_env" ]]; then\n'
    )

def part_15(v: ScriptVars) -> str:
    return (
        f'  echo "ERROR: worktree-claim.sh claim {shlex.quote(v.claim_agent)} emitted no export lines on stdout." >&2\n'
        '  echo "Raw claim stdout follows:" >&2\n'
        '  printf \'%s\\n\' "$claim_env_raw" >&2\n'
        "  exit 1\n"
        "fi\n"
        'eval "$claim_env"\n'
        'if [[ -z "${WORKTREE_PATH:-}" || ! -d "$WORKTREE_PATH" ]]; then\n'
        f'  echo "Claim did not yield a valid WORKTREE_PATH for PR {v.pr_number}" >&2\n'
        "  exit 1\n"
        "fi\n"
        f'if [[ -n "${{{v.repo_runtime_state_var}:-}}" ]]; then\n'
        # ``worktree_root`` is the pool dir worktree-claim.sh wrote into;
        # release MUST scan the same pool, otherwise it falls back to
        # the env-derived default and reports "No matching slot found".
        # Persist as the dirname of $WORKTREE_PATH so release in
        # ``_child_runtime._release_claimed_worktree`` can pin the
        # ``HSTACK_WORKTREE_ROOT`` / ``<PREFIX>_WORKTREE_ROOT`` env vars
        # at subprocess-call time. hstack#912.
        f"  printf 'worktree_path=%s\\nclaim_script=%s\\nclaimed_slot=%s\\nworktree_root=%s\\n' "
        f'"$WORKTREE_PATH" {v.escaped_claim_script} "${{HSTACK_WORKTREE_SLOT:-}}" "$(dirname "$WORKTREE_PATH")" >> "${{{v.repo_runtime_state_var}}}"\n'
        "fi\n"
        # Engine probe-and-refuse (#451 round-3 USER DECISION option B,
        # relocated per round-4 review MEDIUM). Runs AFTER the worktree
        # is claimed so the probe sees the actual per-PR runner the
        # spawned shell will execute, not the daemon's shared checkout.
        # The conditional decision is fully in the Python sub-command
        # ``codex_own_pr.cli._cmd_probe_engine`` — bash just propagates
        # its non-zero exit, so this is one line with no bash
        # conditional shape that could flip-flop across review rounds.
        # Sub-command exits 0 for codex/empty engine, exits 1 with a
        # loud diagnostic when the resolved runner does not read
        # ``OWN_PR_DAEMON_ENGINE``.
        'python3 -m codex_own_pr probe-engine "$WORKTREE_PATH" '
        '"${OWN_PR_DAEMON_ENGINE:-codex}" || exit $?\n'
        'cd "$WORKTREE_PATH"\n'
        # Locate the own-pr runner shell wrapper with a shared-checkout
        # fallback for the first-adoption bootstrap path (hstack#82):
        # when the claim lands on a worktree branched from ``origin/main``
        # that predates the adoption, the worktree lacks
        # ``scripts/codex-own-pr.sh`` even though the invoking shared
        # checkout (which carries the PR's changes) has it. Resolve to
        # the worktree copy when present, otherwise the shared copy; if
        # neither exists surface a loud diagnostic so the operator knows
        # the adoption never landed the wrapper anywhere reachable.
        f'worktree_runner_script="$WORKTREE_PATH/scripts/codex-own-pr.sh"\n'
        f'shared_runner_script={v.escaped_shared_runner_script}\n'
        'if [[ -x "$worktree_runner_script" || -f "$worktree_runner_script" ]]; then\n'
        '  runner_script="$worktree_runner_script"\n'
        'elif [[ -x "$shared_runner_script" || -f "$shared_runner_script" ]]; then\n'
        '  runner_script="$shared_runner_script"\n'
        '  echo "Claimed worktree at $WORKTREE_PATH lacks scripts/codex-own-pr.sh "\\\n'
    )

def part_16(v: ScriptVars) -> str:
    return (
        '       "(origin/main predates the daemon adoption); falling back to the "\\\n'
        '       "shared checkout runner at $shared_runner_script. hstack#82." >&2\n'
        'else\n'
        '  echo "ERROR: codex-own-pr.sh not found at $worktree_runner_script or "\\\n'
        '       "$shared_runner_script. The consuming repo has not adopted the "\\\n'
        '       "own-pr runner at all — run \\`hstack sync\\` in a repo pinned to "\\\n'
        '       "an hstack version that ships scripts/codex-own-pr.sh." >&2\n'
        '  exit 1\n'
        'fi\n'
        # The engine probe-and-refuse runs earlier in this same
        # rendered shell (see the ``python3 -m codex_own_pr
        # probe-engine`` invocation right after the worktree claim).
        # By this point the runner script is resolved and we can
        # invoke it knowing the runner honors ``OWN_PR_DAEMON_ENGINE``.
        f'bash "$runner_script" {v.escaped_pr_number}'
    )


PARTS = (part_13, part_14, part_15, part_16,)
