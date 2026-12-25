# shellcheck shell=bash
# focus_merge_routes.sh — the opt-in deferral route of scripts/focus-aware-merge.sh.
#
# SOURCED by focus-aware-merge.sh (never run on its own); it reads the
# wrapper's globals (TARGET_REPOSITORY, base_ref, pr_number, head_sha,
# ENV_VAR_PREFIX, guarded_args, requested_head_pin, WAIVER_* constants) and its
# helpers (run_capture, die, never_waived_filter, resolve_waiver_bookkeeping_knobs).
#
# The knobs live under ``focus_review:`` in the BASE branch's .hstack.yaml (a PR
# can never configure its own route); the contracts are documented in
# src/hstack/focus_review_knobs.py. The default is canonical behaviour, so a
# consumer that sets none of them sees no change:
#
#   deferral_route_skips_pending_lanes (default false) — a head whose review
#     classifies as medium_only_defer lands WITHOUT waiting for lanes that have
#     not reported. This RELAXES the tests-must-pass rule: a lane still running
#     at merge time is never seen by the merge gate. A lane that already
#     reported RED still refuses (no waive-FAILED knob is set), and the guarded
#     gate still validates the deferral artifacts on the CURRENT head and still
#     refuses HIGH, DESIGN_CONFLICT and a conflicted head.
#
# ``dispatch_main_ci_after_merge`` and ``stale_map_advisory`` belonged to the
# retired timed-window waiver. They are still validated when present (an
# existing base config keeps loading) and are otherwise ignored.

ROUTE_DEFERRAL_SKIPS_PENDING="false"
BASE_CONFIG_ERROR=""
base_config_text=""

# read_base_config_text — fetch the PR BASE branch's .hstack.yaml into
# base_config_text. Non-zero with BASE_CONFIG_ERROR set on any failure; the
# caller decides whether that refuses (focus route) or falls back to the full
# gate (every other route).
read_base_config_text() {
  local b64="" decoded=""
  if ! b64="$(gh api --method GET "repos/${TARGET_REPOSITORY}/contents/.hstack.yaml" \
      -f "ref=${base_ref}" --jq .content 2>&1)"; then
    BASE_CONFIG_ERROR="could not read base-owned .hstack.yaml from ${TARGET_REPOSITORY}@${base_ref} before merge: ${b64}"
    return 1
  fi
  if ! decoded="$(BASE_CONFIG_B64="$b64" python3 -c '
import base64, os, sys
try:
    print(base64.b64decode(os.environ["BASE_CONFIG_B64"], validate=False).decode("utf-8"), end="")
except Exception as exc:
    sys.exit(f"invalid base-owned .hstack.yaml content: {exc}")
')"; then
    BASE_CONFIG_ERROR="could not decode base-owned .hstack.yaml from ${TARGET_REPOSITORY}@${base_ref}"
    return 1
  fi
  base_config_text="$decoded"
}

# resolve_route_knobs — read the route knobs out of base_config_text.
# Non-zero (cause printed by run_capture) on a non-boolean value.
resolve_route_knobs() {
  local source_label="${TARGET_REPOSITORY}@${base_ref}:.hstack.yaml" line
  RUN_STDIN="$base_config_text"
  run_capture "focus_review route knobs read from ${source_label}" \
    python3 "$FOCUS_MERGE_KNOBS" route-knobs --source "$source_label" || return 1
  while IFS= read -r line; do
    case "$line" in
      deferral_route_skips_pending_lanes=true|deferral_route_skips_pending_lanes=false)
        ROUTE_DEFERRAL_SKIPS_PENDING="${line#*=}" ;;
      dispatch_main_ci_after_merge=true|dispatch_main_ci_after_merge=false) ;;
      stale_map_advisory=true|stale_map_advisory=false) ;;
      *)
        printf 'focus-aware-merge: unexpected route-knob line %q from %s\n' "$line" "$FOCUS_MERGE_KNOBS" >&2
        return 1 ;;
    esac
  done <<< "$RUN_OUT"
}

# deferral_route_applies — 0 when the base opted into
# focus_review.deferral_route_skips_pending_lanes AND own_pr_review_state.py
# classifies the CURRENT head as medium_only_defer or test_only_high_defer. Any resolution failure is
# announced and answers "no" (the full gate — the safe direction).
deferral_route_applies() {
  [[ "$ROUTE_DEFERRAL_SKIPS_PENDING" == "true" ]] || return 1
  run_capture "own_pr_review_state.py for PR #${pr_number}" \
    python3 "$OWN_PR_REVIEW_STATE" "$pr_number" --repo "$TARGET_REPOSITORY" --json || return 1
  RUN_STDIN="$RUN_OUT"
  run_capture "reading the review state of PR #${pr_number}" python3 -c '
import json, sys
data = json.load(sys.stdin)
state = data.get("state") if isinstance(data, dict) else None
if not isinstance(state, str) or not state.strip():
    sys.exit(f"the classifier payload carries no non-empty state: {data!r}"[:500])
print(state.strip())
' || return 1
  if [[ "$RUN_OUT" != "medium_only_defer" && "$RUN_OUT" != "test_only_high_defer" ]]; then
    printf 'focus-aware-merge: deferral route not taken for PR #%s — the review state is %s, not medium_only_defer or test_only_high_defer.\n' \
      "$pr_number" "$RUN_OUT" >&2
    return 1
  fi
}

# deferral_route_exempt_names — the seed plus every lane on this head that has
# NOT reported (focus_rollup_rows.py PENDING), minus merge_gate.never_waived_checks.
# Dies when the rollup cannot be read: an exemption nobody computed is refused.
deferral_route_exempt_names() {
  local pending
  run_capture "gh pr view --json statusCheckRollup for PR #${pr_number}" \
    gh pr view "$pr_number" --repo "$TARGET_REPOSITORY" --json statusCheckRollup \
    || die "could not read the rollup of PR #${pr_number} (cause above) — refusing rather than exempt lanes nobody read"
  RUN_STDIN="$RUN_OUT"
  run_capture "splitting the statusCheckRollup of PR #${pr_number}" python3 "$FOCUS_ROLLUP_ROWS" \
    || die "could not split the rollup of PR #${pr_number} (cause above) — refusing rather than exempt lanes nobody read"
  pending="$(sed -n 's/^PENDING=//p' <<< "$RUN_OUT")"
  never_waived_filter "${WAIVER_EXEMPT_SEED}${pending:+,${pending}}"
}

# run_deferral_route_merge — export the deferral knobs and hand off to the
# guarded gate. Never returns: the gate's exit status is this wrapper's.
run_deferral_route_merge() {
  local exempt
  local -a merge_args
  resolve_waiver_bookkeeping_knobs "$base_config_text" "${TARGET_REPOSITORY}@${base_ref}:.hstack.yaml" \
    || die "merge_gate knob preflight failed before the deferral-route merge (cause above)"
  exempt="$(deferral_route_exempt_names)" || exit 1
  unset "${WAIVER_ENV_VARS[@]}"
  printf 'focus-aware-merge: DEFERRAL ROUTE for PR #%s (base opted in: focus_review.deferral_route_skips_pending_lanes: true).\n' "$pr_number" >&2
  printf '  The review is deferrable, so lanes that have NOT reported are not waited on — this RELAXES the tests-must-pass rule.\n' >&2
  printf '  A lane that already reported RED still refuses; the guarded gate still validates the deferral artifacts and refuses HIGH / DESIGN_CONFLICT / a conflicted head.\n' >&2
  printf '    %s_TESTS_GREEN_EXEMPT_CHECK_NAMES=%s\n' "$ENV_VAR_PREFIX" "$exempt" >&2
  printf '    %s_TESTS_GREEN_PRESENCE_CHECKS=%s\n' "$ENV_VAR_PREFIX" "$WAIVER_PRESENCE" >&2
  printf '    %s_REQUIRED_PR_CHECKS=%s\n' "$ENV_VAR_PREFIX" "$WAIVER_REQUIRED_CHECKS" >&2
  export "${ENV_VAR_PREFIX}_TESTS_GREEN_EXEMPT_CHECK_NAMES=$exempt"
  export "${ENV_VAR_PREFIX}_TESTS_GREEN_PRESENCE_CHECKS=$WAIVER_PRESENCE"
  export "${ENV_VAR_PREFIX}_REQUIRED_PR_CHECKS=$WAIVER_REQUIRED_CHECKS"
  merge_args=("${guarded_args[@]}")
  [[ -n "$requested_head_pin" ]] || merge_args+=(--match-head-commit "$head_sha")
  exec bash "$GUARDED_MERGE" "$pr_number" "${merge_args[@]}"
}
