#!/usr/bin/env bash
# never-waived-green.sh -- canonical pre-merge check run by guarded-gh-pr-merge.sh.
#
# Every check named in the BASE branch's `merge_gate.never_waived_checks` must be
# COMPLETED/SUCCESS on the EXACT head being merged. The guarded merge runs this
# hook LAST on every route (full gate, focus waiver, MEDIUM/ultramerge deferral)
# and, like every hook in this directory, no waiver knob reaches it. The rule is
# scripts/never_waived_green_check.py. With the knob empty (the default) this
# hook proves nothing and lets the merge proceed, making no API call.
#
# Contract (every hook in merge_gate.pre_merge_checks_dir):
#   never-waived-green.sh <owner/repo> <pr-number> <validated-head-sha> <base-ref>
# run from the repository root, with HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS set by
# the gate to the base-owned names (comma-separated). Exit 0 lets the merge
# proceed; ANY non-zero refuses it.
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "never-waived-green: usage: never-waived-green.sh <owner/repo> <pr-number> <head-sha> <base-ref> (got $# args)" >&2
  exit 2
fi
if [[ -z "${HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS+set}" ]]; then
  echo "never-waived-green: HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS is unset -- this hook reads the base-owned list from guarded-gh-pr-merge.sh; run the merge through that script. Refusing rather than guessing the list." >&2
  exit 2
fi
if [[ -z "$HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS" ]]; then
  echo "never-waived-green: merge_gate.never_waived_checks is empty on ${4}; no never-waived check to prove." >&2
  exit 0
fi

repo_root="$(git rev-parse --show-toplevel)"
checker="${repo_root}/scripts/never_waived_green_check.py"
if [[ ! -f "$checker" ]]; then
  echo "never-waived-green: ${checker} is missing -- refusing rather than merging without the never-waived verdicts. Re-run hstack sync to restore it." >&2
  exit 2
fi

check_args=()
IFS=',' read -r -a never_waived <<<"$HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS"
for name in "${never_waived[@]}"; do
  [[ -n "$name" ]] && check_args+=(--check "$name")
done
if [[ ${#check_args[@]} -eq 0 ]]; then
  echo "never-waived-green: HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS=${HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS} names no check -- refusing rather than proving nothing." >&2
  exit 2
fi

exec python3 "$checker" --repo "$1" --pr "$2" --head "$3" "${check_args[@]}"
