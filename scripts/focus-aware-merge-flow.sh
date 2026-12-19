# shellcheck shell=bash
# focus-aware-merge.sh, part 3 of 4 (flow). Sourced by focus-aware-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# FATAL too: without them the wrapper can neither keep a never-waived check out
# of its waiver lists nor name the red lanes a waiver merge takes over.
[[ -f "$MERGE_GATE_KNOBS" ]] || die "merge_gate_knobs.py not found next to this script at ${MERGE_GATE_KNOBS}"
[[ -f "$FOCUS_ROLLUP_ROWS" ]] || die "focus_rollup_rows.py not found next to this script at ${FOCUS_ROLLUP_ROWS}"

# ---------------------------------------------------------------------------
# Step 1 — resolve the PR head SHA + state. Refuse a non-OPEN PR outright.
# ---------------------------------------------------------------------------
pr_view_json=""
if ! pr_view_json="$(gh pr view "$pr_number" --repo "$TARGET_REPOSITORY" --json headRefOid,state,baseRefName,mergeStateStatus 2>&1)"; then
  die "could not resolve PR #${pr_number} (gh pr view failed): ${pr_view_json}"
fi

pr_state=""
head_sha=""
base_ref=""
pr_merge_state=""
if ! read -r pr_state head_sha base_ref pr_merge_state < <(
  printf '%s' "$pr_view_json" | python3 -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except Exception as exc:  # malformed gh output — fail loud, do not guess
    print(f"PARSE_ERROR {exc}", file=sys.stderr)
    sys.exit(1)

state = (data.get("state") or "").strip()
head = (data.get("headRefOid") or "").strip()
base = (data.get("baseRefName") or "").strip()
# mergeStateStatus is advisory here (Step 1b): ABSENT prints ABSENT so the
# early conflict check stands down; it never fails this parse.
merge_state = (data.get("mergeStateStatus") or "ABSENT").strip() or "ABSENT"
if not state or not head or not base:
    print("MISSING_FIELDS", file=sys.stderr)
    sys.exit(1)
print(state, head, base, merge_state)
'
); then
  die "could not parse head SHA / state for PR #${pr_number} from: ${pr_view_json}"
fi

if [[ "$pr_state" != "OPEN" ]]; then
  die "PR #${pr_number} is ${pr_state}, not OPEN — refusing to merge."
fi
if [[ -n "$requested_head_pin" && "$requested_head_pin" != "$head_sha" ]]; then
  die "caller-supplied --match-head-commit ${requested_head_pin} does not match observed PR head ${head_sha}"
fi

printf 'focus-aware-merge: PR #%s is OPEN at head %s\n' "$pr_number" "$head_sha" >&2

# ---------------------------------------------------------------------------
# Step 1b — a CONFLICTED head is refused HERE, before anything expensive
# (ported from QTP #9016). The guarded gate already refuses a DIRTY head, so
# this changes no verdict, only WHEN it arrives: reaching it at the end made a
# conflicted PR first pay for the waiver route's base-config read, Main CI
# contract preflight and the local stale-map proof in a throwaway worktree.
# ONLY ``DIRTY`` refuses. ``UNKNOWN`` means GitHub has not finished computing
# mergeability (it answers UNKNOWN for a few seconds after any push or base
# advance) — a different fact from "conflicted" — so it is re-polled a few
# times and then left to the guarded gate, the backstop it already was. An
# ABSENT field (an older ``gh``) skips the early check the same way.
# ---------------------------------------------------------------------------
readonly MERGE_STATE_POLL_TRIES=3
readonly MERGE_STATE_POLL_SLEEP_SEC=2

# repoll_unknown_merge_state — re-read mergeStateStatus while it is UNKNOWN.
# A failed re-read is printed with its cause and ends the polling; the value
# stays UNKNOWN, so the guarded gate decides — never a silent default.
repoll_unknown_merge_state() {
  local try=1 out=""
  while [[ "$pr_merge_state" == "UNKNOWN" && "$try" -le "$MERGE_STATE_POLL_TRIES" ]]; do
    sleep "$MERGE_STATE_POLL_SLEEP_SEC"
    if ! out="$(gh pr view "$pr_number" --repo "$TARGET_REPOSITORY" --json mergeStateStatus 2>&1)"; then
      printf 'focus-aware-merge: re-reading mergeStateStatus for PR #%s failed (try %s): %s\n' \
        "$pr_number" "$try" "$out" >&2
      return 0
    fi
    if ! out="$(printf '%s' "$out" | python3 -c '
import json, sys
print((json.load(sys.stdin).get("mergeStateStatus") or "UNKNOWN").strip() or "UNKNOWN")
' 2>&1)"; then
      printf 'focus-aware-merge: mergeStateStatus re-read for PR #%s was not parseable JSON (try %s): %s\n' \
        "$pr_number" "$try" "$out" >&2
      return 0
    fi
    pr_merge_state="$out"
    try=$((try + 1))
  done
}

repoll_unknown_merge_state
if [[ "$pr_merge_state" == "DIRTY" ]]; then
  printf 'focus-aware-merge: REFUSING PR #%s — its head %s CONFLICTS with base %s (mergeStateStatus=DIRTY).\n' \
    "$pr_number" "$head_sha" "$base_ref" >&2
  printf '  NOTHING HAS MERGED. A conflicted head can never merge, whatever its review says, so this refusal comes before any waiver work.\n' >&2
  printf '  Resolve it on the branch (merge %s in, settle the conflict, push), then re-run. If the PR is SUPERSEDED rather than behind, close it instead.\n' \
    "$base_ref" >&2
  exit 1
fi
if [[ "$pr_merge_state" == "UNKNOWN" || "$pr_merge_state" == "ABSENT" ]]; then
  printf 'focus-aware-merge: PR #%s mergeStateStatus is %s — not treated as conflicted; the guarded gate still refuses a DIRTY head.\n' \
    "$pr_number" "$pr_merge_state" >&2
fi

# ---------------------------------------------------------------------------
# The permanent rule is enforced by the guarded merge itself from the base. --refresh fetches the base into
# this worktree's own ref (refs/worktree/...), never the shared origin/<base> a sibling's fetch races on (hstack#5742).
rule_knobs="$(python3 "${SCRIPT_DIR}/fast_platform_rule.py" --base "$base_ref" --refresh --merge-knobs)" \
  || die "cannot refresh or read the base rule of ${base_ref}"
rule="$(sed -n '5p' <<<"$rule_knobs")"
unset "${WAIVER_ENV_VARS[@]}"
if [[ "$rule" == "true" ]]; then
  if [[ "$(sed -n '6p' <<<"$rule_knobs")" == "review_and_no_conflict" ]]; then
    printf 'focus-aware-merge: base merge.gate is review_and_no_conflict (hstack#6696): a green Agent Review on the exact head plus no conflict merges; no lane gates it.\n' >&2
  else
    printf 'focus-aware-merge: base rule requires SUCCESS for %s plus Agent Review.\n' "$(sed -n '2p' <<<"$rule_knobs")" >&2
  fi
  exec bash "$GUARDED_MERGE" "$pr_number" "${guarded_args[@]}"
fi

waiver_reason="base fast_platform rule OFF; timed windows ignored"
