#!/usr/bin/env bash
# Base-owned fast_platform selects the guarded rule path. Timed windows are
# retired. The ordinary route preserves the independent opt-in deferral policy.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"

GUARDED_MERGE="${SCRIPT_DIR}/guarded-gh-pr-merge.sh"
# Reads the focus_review route knobs from the BASE-owned config.
FOCUS_MERGE_KNOBS="${SCRIPT_DIR}/focus_merge_knobs.py"
# merge_gate.never_waived_checks (base-owned) and the filter that keeps those
# checks out of every waiver list; shared with guarded-gh-pr-merge.sh.
MERGE_GATE_KNOBS="${SCRIPT_DIR}/merge_gate_knobs.py"
# The ONE per-name rollup walk (PENDING / FAILED / SUPERSEDED).
FOCUS_ROLLUP_ROWS="${SCRIPT_DIR}/focus_rollup_rows.py"
# The review classifier the opt-in deferral route asks for medium_only_defer.
OWN_PR_REVIEW_STATE="${SCRIPT_DIR}/own_pr_review_state.py"
# The opt-in deferral route knob and its helpers; every default is canonical behaviour.
FOCUS_MERGE_ROUTES="${SCRIPT_DIR}/focus_merge_routes.sh"
[[ -f "$FOCUS_MERGE_ROUTES" ]] || {
  printf 'focus-aware-merge: focus_merge_routes.sh not found next to this script at %s\n' "$FOCUS_MERGE_ROUTES" >&2
  exit 1
}
# shellcheck source=focus_merge_routes.sh
source "$FOCUS_MERGE_ROUTES"

# The rest of this script lives in sibling parts (size cap, #1489), sourced below in their original order so
# every statement runs exactly as before, in this shell. Every part is checked before any loads: a missing one
# stops the run before anything partial executes. The directory is found without dirname (test harnesses run
# this script under a PATH holding only the tools they stub) and made absolute.
_focus_aware_merge_dir="${BASH_SOURCE[0]%/*}"
[[ "$_focus_aware_merge_dir" != "${BASH_SOURCE[0]}" ]] || _focus_aware_merge_dir=.
[[ "$_focus_aware_merge_dir" == /* ]] || _focus_aware_merge_dir="$PWD/$_focus_aware_merge_dir"
for _focus_aware_merge_part in helpers waivers flow land; do
  if [[ ! -f "$_focus_aware_merge_dir/focus-aware-merge-$_focus_aware_merge_part.sh" ]]; then
    printf 'focus-aware-merge: required part %s is missing; refusing to run partially\n' "$_focus_aware_merge_dir/focus-aware-merge-$_focus_aware_merge_part.sh" >&2
    exit 1
  fi
done
unset _focus_aware_merge_part
# shellcheck source=focus-aware-merge-helpers.sh
source "$_focus_aware_merge_dir/focus-aware-merge-helpers.sh"
# shellcheck source=focus-aware-merge-waivers.sh
source "$_focus_aware_merge_dir/focus-aware-merge-waivers.sh"
# shellcheck source=focus-aware-merge-flow.sh
source "$_focus_aware_merge_dir/focus-aware-merge-flow.sh"
# shellcheck source=focus-aware-merge-land.sh
source "$_focus_aware_merge_dir/focus-aware-merge-land.sh"
