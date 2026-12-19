#!/usr/bin/env bash
# main-ci-batch-flush.sh — DISCHARGE every focus-waiver merge a completed Main
# CI run has now VERIFIED, then dispatch ONE full run covering whatever is
# still pending. Run it whenever you want to know where the batch stands: it is
# idempotent, and it is the ONLY thing that clears the ledger.
#
# Contract:  bash scripts/main-ci-batch-flush.sh
#
# WHY THIS EXISTS
# ===============
# main-ci.yml (rendered when main_ci.mode_select is set) puts every non-push
# run into ONE `main-ci-<ref>-full` concurrency group, and GitHub keeps at most
# one PENDING run per group. A third entrant CANCELS whatever is in the slot —
# silently, with no notification — and that includes runs already EXECUTING.
# A focus-review waiver merges code whose test lanes never ran, so EVERY such
# merge owes a full Main CI run; dispatching one PER MERGE is exactly what
# guarantees the mitigations cancel each other, because a focus window exists
# to produce merge BURSTS.
#
# The answer is the batch: merge the batch, then dispatch ONCE on a SHA
# explicitly checked to be a descendant of every merge in it. This script is
# the discharge-and-dispatch half; `python3 scripts/main_ci_batch.py
# dispatch-or-defer` (called per merge) is the other.
#
#   Ledger: ${MAIN_CI_BATCH_LEDGER:-<main_ci.slot_lock_dir>/main-ci-batch-pending.txt}
#           one SHA per line, appended by whoever merged. This script is the
#           ONE thing that discharges it, and it discharges ON VERDICT, NEVER
#           ON START: before deciding anything it lists COMPLETED full runs on
#           main and drops a SHA only when a job-bearing one that PROVABLY
#           covers it (`git merge-base --is-ancestor <sha> <run head>`)
#           concluded `success` or `failure`. Both are real verdicts, so both
#           discharge — see exit 24 for the red one. `cancelled`, `skipped`,
#           `timed_out`, an unfinished run, and any run with `jobs == 0` prove
#           NOTHING and keep the SHA. Never cleared wholesale — a run verifies
#           its own head and that head's ancestors and NOTHING else. A SHA
#           that cannot be RESOLVED locally (even after a fetch) is likewise
#           kept, and named. This script owns no ledger logic of its own: it
#           is a pure delegation to scripts/main_ci_batch.py.
#
# WHAT IT REFUSES TO DO
# =====================
#   * It never dispatches while a full run is EXECUTING — it names the run and
#     exits 0.
#   * It never flushes a ledger whose SHAs are not all ancestors of
#     origin/main: a run on main would not cover them, so "flushed" would be a
#     lie. It names every orphan and leaves the ledger untouched (exit 22).
#   * It never reads the run STATUS as proof of life — the assertion is on the
#     JOB COUNT (`jobs > 0`), and that is proof of a START, never of a VERDICT.
#   * It never re-dispatches for a merge that is already verified: the
#     discharge pass runs FIRST.
#   * It never surveys or dispatches unsynchronised — the whole decision runs
#     under one host-wide `fcntl.flock` (scripts/main_ci_lock.py). The wait is
#     bounded and FAILS LOUD naming the holder's pid and age; it never
#     silently skips the mitigation.
#
# Exit codes (from scripts/main_ci_batch.py, shared with the merge wrapper):
#   0  — nothing pending; every pending SHA discharged GREEN; deferred behind
#        an executing run; or dispatched AND confirmed started.
#   20 — the mitigation is NOT accounted for: the slot probe, the git
#        resolution, the dispatch itself, or the bounded lock wait failed.
#   21 — the dispatch was accepted but NO run appeared, or the one that did had
#        already COMPLETED with zero jobs.
#   22 — a ledger SHA is not an ancestor of origin/main. OUTRANKED by 24.
#   24 — a COMPLETED run reached a verdict of `failure` on at least one ledger
#        SHA. Those SHAs ARE discharged and named. Fix or revert NOW.
#   23 — our dispatch evicted a run the pre-dispatch survey never saw.
#   25 — a git object/ancestry probe failed for a reason OTHER than its
#        documented answer. OUTRANKS every other code.
#   28 — a ledger row can NEVER be proven covered. An operator removes or
#        corrects it by hand.
#   29 — a well-shaped ledger row's fetch FAILED — TRANSIENT, retried later.
#
#   MAIN_CI_HSTACK_CONFIG   the .hstack.yaml to read (default: the repo root's)
#   MAIN_CI_PYTHON          interpreter with PyYAML (default: python3)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PYTHON="${MAIN_CI_PYTHON:-python3}"
BATCH_DECIDER="${SCRIPT_DIR}/main_ci_batch_cli.py"
BATCH_MODULES=(
  "${SCRIPT_DIR}/main_ci_batch.py"
  "${SCRIPT_DIR}/main_ci_slot.py"
  "${SCRIPT_DIR}/main_ci_ledger.py"
  "${SCRIPT_DIR}/main_ci_lock.py"
  "${SCRIPT_DIR}/main_ci_report.py"
  "${SCRIPT_DIR}/main_ci_batch_flush.py"
)

for required in "$BATCH_DECIDER" "${BATCH_MODULES[@]}"; do
  if [[ ! -f "$required" ]]; then
    printf 'main-ci-batch-flush: required module not found next to this script at %s\n' \
      "$required" >&2
    exit 1
  fi
done

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  printf 'usage: bash scripts/main-ci-batch-flush.sh\n' >&2
  printf '  Discharges every ledger SHA a COMPLETED run has verified, then\n' >&2
  printf '  dispatches ONE full Main CI run covering whatever is still pending.\n' >&2
  exit 2
fi
if [[ "$#" -ne 0 ]]; then
  printf 'main-ci-batch-flush: takes no arguments, got: %s\n' "$*" >&2
  exit 2
fi

# The shared checkout that owns the object store every ledger SHA lives in —
# resolved via the git common dir rather than assumed to be this script's own
# parent, so a copy running from a worktree still fetches and probes ancestry
# against the ONE repository CLAUDE.md guarantees stays on main.
COMMON_DIR="$(git -C "$SCRIPT_DIR" rev-parse --path-format=absolute --git-common-dir)" || {
  printf 'main-ci-batch-flush: could not resolve the git common dir from %s — refusing to flush blind.\n' \
    "$SCRIPT_DIR" >&2
  exit 20
}
REPO_ROOT="$(dirname "$COMMON_DIR")"
if [[ ! -d "$REPO_ROOT" ]]; then
  printf 'main-ci-batch-flush: resolved repo root %s is not a directory — refusing to flush blind.\n' \
    "$REPO_ROOT" >&2
  exit 20
fi

CONFIG_ARGS=()
if [[ -n "${MAIN_CI_HSTACK_CONFIG:-}" ]]; then
  CONFIG_ARGS=(--config "${MAIN_CI_HSTACK_CONFIG}")
fi

exec "$PYTHON" "$BATCH_DECIDER" flush --repo-root "$REPO_ROOT" "${CONFIG_ARGS[@]}"
