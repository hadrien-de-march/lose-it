#!/usr/bin/env bash
# ci-unit-worker-gate.sh -- QTP's worker-token gate CLI, routed through the ONE
# canonical host admission gate, ``ci-host-semaphore.py run``.
#
# QTP's donor (1,396 lines) kept its own mkdir token bucket, a load-average
# hold, PR-seniority claims, stale-token reaping and a fail-open deadline. Every
# one of those has a canonical successor that this script does NOT duplicate:
#   tokens / seniority / reaping -> the shared compute pool (src/hstack/compute_pool)
#                                   or the host flock semaphore when no pool exists;
#   load hold                     -> the memory-priced admission (ci_host_admission);
#   deadline / job reserve        -> the lane clock charged by the semaphore.
# QTP's own bridge (scripts/ci_compute_pool.py) already mapped ``--tokens N`` to
# ``--cpu N`` on the pool; this is that mapping as a canonical shim, so callers
# written against the donor CLI keep working unchanged while their admission
# becomes the canonical one.
#
# One deliberate difference: the donor ran the command ANYWAY when its deadline
# passed. The canonical gate refuses with exit 75 instead (fail loud), and the
# semaphore annotates that refusal as "not a test failure".
#
# Usage: ci-unit-worker-gate.sh --tokens N|all [--label STR] [--wait-after-deadline] -- <command...>
#   --tokens all           -> --cpu auto (host cores clamped to the pool's usable CPU)
#   --wait-after-deadline  -> accepted for donor compatibility; the canonical gate
#                             already waits inside the lane clock, so it is a no-op.
# Bypass: UNIT_GATE_DISABLE=1 runs the command ungated, announced loudly.
# Exit: the command's status when it ran; 75 when admission was refused;
# 70 when the canonical gate is missing; 2 on a usage error.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GATE="$SCRIPT_DIR/ci-host-semaphore.py"

usage_error() { # usage_error <message>
  echo "unit-worker-gate: $1" >&2
  echo "usage: ci-unit-worker-gate.sh --tokens N|all [--label STR] [--wait-after-deadline] -- <command...>" >&2
  exit 2
}

tokens=""
label="unit-worker-gate"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --tokens) [[ $# -ge 2 ]] || usage_error "--tokens needs a value"; tokens="$2"; shift 2 ;;
    --label) [[ $# -ge 2 ]] || usage_error "--label needs a value"; label="$2"; shift 2 ;;
    --wait-after-deadline) shift ;;
    --) shift; break ;;
    *) usage_error "unknown argument: $1" ;;
  esac
done
[[ $# -gt 0 ]] || usage_error "no command given after --"
case "$tokens" in
  all) cpu="auto" ;;
  ''|*[!0-9]*|0) usage_error "--tokens must be a positive integer or 'all' (got: '$tokens')" ;;
  *) cpu="$tokens" ;;
esac

if [[ "${UNIT_GATE_DISABLE:-}" == "1" ]]; then
  echo "::warning::unit-worker-gate: UNIT_GATE_DISABLE=1 -- running '${label}' UNGATED (no host admission)" >&2
  exec "$@"
fi
if [[ ! -f "$GATE" ]]; then
  echo "unit-worker-gate: canonical admission gate missing at $GATE -- refusing to run '${label}' ungated" >&2
  exit 70
fi

exec python3 "$GATE" run --cpu "$cpu" --label "$label" -- "$@"
