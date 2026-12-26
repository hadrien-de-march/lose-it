# shellcheck shell=bash
# worktree-claim: the actor's disk budget at claim (programme actor-budgets-2026-12, row 4; docs/plans/
# actor-budgets-2026-12.md). Sourced by worktree-claim-admission.sh; not executable on its own.
#
# Before a top-level claim takes its slot, `actor_budgets.py check` (beside this file) reads the claiming actor's
# held disk (`disk_gib`) and net disk rate (`disk_net_gib_per_hour`) against its budget in `actor_budgets:`
# (OPERATOR RULING 2026-12-01, DECIDED on QuantTradingPoule#18222, comments 7316500222 and 7318102239). The actor is
# this repo (its slug) x the runtime of the pool the claim lands in (WORKTREE_ROOT, or HSTACK_WORKTREE_RUNTIME).
#   * OK or UNKNOWN: the claim goes on. UNKNOWN (no fresh measure, a check that cannot run) only warns: a budget
#     check that fails never blocks a claim. The check never measures here (--no-measure): a measure takes minutes.
#   * OVER: THIS actor's own idle slots are reaped first, by the same auto-safe sweep a disk-floor refusal runs,
#     restricted to the claim's own pool root (CLEAN_OWN_ROOT), so another runtime's or repo's slot is never
#     touched (one sweep, shared: worktree-claim-budget-sweep.sh); then the claim checks once more (the check
#     credits what every release and reap freed since the measure); then, still OVER, it refuses with exit 75,
#     naming the actor, each reading, its budget, the sweep's state, the time spent and how to clear it.
#   * OVER on the net disk rate: refused at once. The check credits a reap against the held disk only; the rate is the
#     newest measure's own figure, so no sweep brings this claim under. The sweep is still started, for the next measure.
#   * --urgent (money at risk or the operator's approval, hstack#4582) passes an OVER: the check logs the override
#     with the urgent reason to its override log, and the claim takes its usual urgent path.
# The gate runs once per claim, in the outermost claim only: a locked child and a retry skip it. Running work is
# never stopped. HSTACK_WORKTREE_BUDGET_CHECK=0 turns the gate off for one command (said on stderr). A host with
# no measure history has nothing to check: the check itself resolves the history ($HSTACK_ACTOR_HISTORY_LOG, else
# the configured actor_budgets.history.path, the file `history record` writes) and, given --if-history, answers OK
# without one. This script never guesses that path (hstack#5666: a configured path was missed and the gate skipped).

# shellcheck source=worktree-claim-budget-sweep.sh
source "${BASH_SOURCE[0]%/*}/worktree-claim-budget-sweep.sh"

CLAIM_BUDGET_REFUSED_RC=75
CLAIM_BUDGET_RESOURCES=(--resource disk_gib --resource disk_net_gib_per_hour)

# The check's answer for this claim: stdout is the check's text, the return code its exit status.
_claim_budget_check() {
  python3 "$_wc_dir/actor_budgets.py" check --repo "${repo_slug:-}" --cwd "$WORKTREE_ROOT" \
    --runtime "${HSTACK_WORKTREE_RUNTIME:-auto}" --no-measure --if-history "${CLAIM_BUDGET_RESOURCES[@]}" "$@"
}

# Run the check; sets CLAIM_BUDGET_VERDICT to OK, OVER or UNKNOWN and CLAIM_BUDGET_TEXT to its answer.
_claim_budget_read() {
  local rc=0
  CLAIM_BUDGET_TEXT="$(_claim_budget_check "$@")" || rc=$?
  CLAIM_BUDGET_VERDICT=UNKNOWN
  if [[ "$rc" -eq "$CLAIM_BUDGET_REFUSED_RC" ]]; then
    CLAIM_BUDGET_VERDICT=OVER
  elif [[ "$rc" -eq 0 && "$CLAIM_BUDGET_TEXT" == OK:* ]]; then
    CLAIM_BUDGET_VERDICT=OK
  elif [[ "$rc" -ne 0 ]]; then
    CLAIM_BUDGET_TEXT="the budget check exited ${rc}: ${CLAIM_BUDGET_TEXT}"
  fi
  return 0
}

# ``_claim_budget_refuse <what was tried>``: the refusal, naming the actor's readings and every way out.
_claim_budget_refuse() {
  echo "ERROR: worktree-claim: claim for agent '${agent}' REFUSED by its actor budget, ${1}. Nothing was claimed. The check said:" >&2
  printf '%s\n' "$CLAIM_BUDGET_TEXT" >&2
  echo "To proceed: release this actor's own finished worktrees (bash ${_wc_entry} list; bash ${_wc_entry} release <slot>), or let the hourly reclaim free the merged ones; the budget is config with its ruling (actor_budgets: in the host .hstack.yaml, python3 ${_wc_dir}/actor_budgets.py budgets); money at risk or the operator's approval: claim ${agent} --urgent <kind>:<what> (logged)." >&2
  return "$CLAIM_BUDGET_REFUSED_RC"
}

# 0 when the net disk rate is over its budget. The check's first line lists the OVER readings and no other.
_claim_budget_rate_is_over() {
  [[ "${CLAIM_BUDGET_TEXT%%$'\n'*}" == *"net disk GiB/h "* ]]
}

# The gate itself: ``_claim_budget_gate <claim arguments>``. Returns 0 to go on with the claim, else the refusal.
_claim_budget_gate() {
  _claim_limit_check || return 1
  [[ "${CLAIM_LOCKED_CHILD:-0}" -eq 0 && "${HSTACK_WORKTREE_AUTO_CLEAN_RETRIED:-0}" != 1 ]] || return 0
  if [[ "${HSTACK_WORKTREE_BUDGET_CHECK:-1}" == 0 ]]; then
    echo "worktree-claim: HSTACK_WORKTREE_BUDGET_CHECK=0: the actor budget is not checked for this claim." >&2
    return 0
  fi
  local agent=""
  _claim_parse_args "$@" || return 1
  _claim_budget_read
  if [[ "$CLAIM_BUDGET_VERDICT" == UNKNOWN ]]; then
    echo "WARNING: worktree-claim: the actor budget could not be read; the claim goes on: ${CLAIM_BUDGET_TEXT%%$'\n'*}" >&2
  fi
  [[ "$CLAIM_BUDGET_VERDICT" == OVER ]] || return 0
  if [[ -n "$CLAIM_URGENT_REASON" ]]; then
    _claim_budget_read --override "urgent claim of ${agent}: ${CLAIM_URGENT_REASON}"
    printf '%s\n' "$CLAIM_BUDGET_TEXT" >&2
    [[ "$CLAIM_BUDGET_VERDICT" != OVER ]] || _claim_budget_refuse "the --urgent override could not be logged" || return $?
    return 0
  fi
  _claim_budget_reap_or_refuse
}

# OVER and not urgent: share the pool's sweep, check once more, refuse if still OVER. Runs in the gate's scope.
_claim_budget_reap_or_refuse() {
  local began="$SECONDS" CLAIM_SWEEP_SAID="" CLAIM_SWEEP_REAPED="after reaping"
  _claim_budget_check_sweep_limit || return 1
  if _claim_budget_rate_is_over; then
    _claim_budget_start_sweep_unwaited
    _claim_budget_refuse "at once: its net disk rate is over, a figure of the newest measure that no reap changes before the next one (a reap is credited against the held disk only); ${CLAIM_SWEEP_SAID}"
    return $?
  fi
  echo "worktree-claim: claim for agent '${agent}': its actor is over its disk budget; reaping its own idle slots under ${WORKTREE_ROOT}, then checking again." >&2
  _claim_budget_share_sweep
  _claim_budget_read
  [[ "$CLAIM_BUDGET_VERDICT" == OVER ]] || return 0
  _claim_budget_refuse "${CLAIM_SWEEP_REAPED} its own idle slots under ${WORKTREE_ROOT}, $((SECONDS - began)) s spent: ${CLAIM_SWEEP_SAID}"
}
