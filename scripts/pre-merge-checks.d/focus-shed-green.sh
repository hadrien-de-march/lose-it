#!/usr/bin/env bash
# focus-shed-green.sh -- canonical pre-merge check run by guarded-gh-pr-merge.sh.
#
# Every check named in the BASE branch's `merge_gate.focus_shed_checks` is
# REQUIRED on the EXACT head being merged, on every route (full gate, MEDIUM or
# ultramerge deferral), with ONE exception: under the base fast_platform rule
# the lane is SHED (its job never runs), so the head passes without it (operator
# ruling 2026-09-26, hstack's `pytest-targeted`). The rule is RE-READ here from
# the base config and never inherited from the caller: no waiver knob reaches
# this hook. With the rule off the lane must be
# green, or SKIPPED with its selector's proof that nothing was selected. The rule
# is scripts/focus_shed_green_check.py. With the knob empty (the default) this
# hook proves nothing and lets the merge proceed, making no API call.
#
# Contract (every hook in merge_gate.pre_merge_checks_dir):
#   focus-shed-green.sh <owner/repo> <pr-number> <validated-head-sha> <base-ref>
# run from the repository root, with HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS set by
# the gate to the base-owned names (comma-separated). Exit 0 lets the merge
# proceed; ANY non-zero refuses it.
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "focus-shed-green: usage: focus-shed-green.sh <owner/repo> <pr-number> <head-sha> <base-ref> (got $# args)" >&2
  exit 2
fi
if [[ -z "${HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS+set}" ]]; then
  echo "focus-shed-green: HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS is unset -- this hook reads the base-owned list from guarded-gh-pr-merge.sh; run the merge through that script. Refusing rather than guessing the list." >&2
  exit 2
fi
if [[ -z "$HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS" ]]; then
  echo "focus-shed-green: merge_gate.focus_shed_checks is empty on ${4}; no focus-shed check to prove." >&2
  exit 0
fi

repo_root="$(git rev-parse --show-toplevel)"
checker="${repo_root}/scripts/focus_shed_green_check.py"
if [[ ! -f "$checker" ]]; then
  echo "focus-shed-green: ${checker} is missing -- refusing rather than merging without the focus-shed verdicts for PR #${2} head ${3}. Re-run hstack sync to restore it." >&2
  exit 2
fi

check_args=()
IFS=',' read -r -a shed_checks <<<"$HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS"
for name in "${shed_checks[@]}"; do
  [[ -n "$name" ]] && check_args+=(--check "$name")
done
if [[ ${#check_args[@]} -eq 0 ]]; then
  echo "focus-shed-green: HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS=${HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS} names no check -- refusing rather than proving nothing." >&2
  exit 2
fi

exec python3 "$checker" --repo "$1" --pr "$2" --head "$3" --base "$4" "${check_args[@]}"
