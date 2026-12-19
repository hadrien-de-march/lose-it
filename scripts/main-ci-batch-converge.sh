#!/usr/bin/env bash
# main-ci-batch-converge.sh — keep flushing the Main CI batch ledger, on its
# own, until every merge in it has a COMPLETED VERDICT.
#
# Contract:
#   bash scripts/main-ci-batch-converge.sh                    # == ensure
#   bash scripts/main-ci-batch-converge.sh ensure             # start one unless live
#   bash scripts/main-ci-batch-converge.sh status             # read-only: what is owed
#   bash scripts/main-ci-batch-converge.sh report             # unanswered outcomes; rc != 0 while any
#   bash scripts/main-ci-batch-converge.sh ack --token <tok>  # the review you read was acted on
#   bash scripts/main-ci-batch-converge.sh run                # the loop, in FOREGROUND
#
# WHY THIS EXISTS
# ===============
# scripts/main_ci_batch.py makes the DISPATCH decision correct: it never
# evicts an executing run and discharges a ledger SHA only on a COMPLETED,
# job-bearing run that provably covers it. Every path that cannot dispatch
# ends by telling a human to run scripts/main-ci-batch-flush.sh "later", and
# nothing runs it. This is the missing half: a bounded, single-instance,
# DETACHED loop that re-runs the same flush until the ledger is empty. It
# invents no discharge path; retrying is safe because each round re-reads the
# slot and DEFERS behind an executing run instead of evicting it.
#
# THE REPO ROOT IS THE SHARED CHECKOUT, ON PURPOSE
# ================================================
# The converger outlives the agent session that started it, and agent sessions
# work in worktrees that get RELEASED. So the root is resolved through
# `git rev-parse --git-common-dir`, exactly as main-ci-batch-flush.sh does:
# the directory that owns the object store every ledger SHA lives in. Only
# read-only git runs there.
#
# CONFIGURATION: every file lives under `main_ci.slot_lock_dir`, the deadline
# is `main_ci.converge_timeout_minutes`, and each has a MAIN_CI_CONVERGE_*
# override (see scripts/main_ci_converge_paths.py). MAIN_CI_HSTACK_CONFIG names
# the .hstack.yaml, as for every Main CI script. The gh identity is pinned in
# Python (codex_own_pr._gh_account), so a detached loop survives a peer's
# `gh auth switch`.
#
# Exit codes: see scripts/main_ci_converge.py (0, 20, 24, 26, 27).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PYTHON="${MAIN_CI_PYTHON:-python3}"
CONVERGER="${SCRIPT_DIR}/main_ci_converge.py"
# Every module the converger imports, so a missing one fails with the PATH it
# is missing rather than as a Python traceback. The converger's own half is
# DISCOVERED by its shared prefix, so a future split cannot drift out of it.
CONVERGE_MODULES=(
  "${SCRIPT_DIR}"/main_ci_converge_*.py
  "${SCRIPT_DIR}/main_ci_batch.py"
  "${SCRIPT_DIR}/main_ci_batch_cli.py"
  "${SCRIPT_DIR}/main_ci_batch_flush.py"
  "${SCRIPT_DIR}/main_ci_slot.py"
  "${SCRIPT_DIR}/main_ci_ledger.py"
  "${SCRIPT_DIR}/main_ci_lock.py"
  "${SCRIPT_DIR}/main_ci_report.py"
  "${SCRIPT_DIR}/codex_own_pr/_gh_account.py"
)

for required in "$CONVERGER" "${CONVERGE_MODULES[@]}"; do
  if [[ ! -f "$required" ]]; then
    printf 'main-ci-batch-converge: required module not found next to this script at %s\n' \
      "$required" >&2
    exit 1
  fi
done

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  sed -n '2,11p' "${BASH_SOURCE[0]}" >&2
  exit 2
fi

COMMAND="${1:-ensure}"
case "$COMMAND" in
  ensure|status|report|ack|run) ;;
  *)
    printf 'main-ci-batch-converge: unknown command %s (expected ensure, status, report, ack or run)\n' \
      "$COMMAND" >&2
    exit 2
    ;;
esac
if [[ "$#" -gt 0 ]]; then
  shift
fi
# `ack` is the ONE command that takes an argument, and it is REQUIRED: it must
# name the review whose outcomes were read. Acking without naming one would
# clear outcomes somebody else reviewed, so every other command refuses extras.
EXTRA_ARGS=()
if [[ "$COMMAND" == "ack" ]]; then
  if [[ "$#" -ne 2 || "$1" != "--token" || -z "${2:-}" ]]; then
    printf 'main-ci-batch-converge: ack requires --token <token> naming the review you read.\n' >&2
    printf '  Run "bash scripts/main-ci-batch-converge.sh report" and ack the token it prints.\n' >&2
    exit 2
  fi
  EXTRA_ARGS=("$1" "$2")
  shift 2
fi
if [[ "$#" -ne 0 ]]; then
  printf 'main-ci-batch-converge: %s takes no further arguments, got: %s\n' "$COMMAND" "$*" >&2
  exit 2
fi

COMMON_DIR="$(git -C "$SCRIPT_DIR" rev-parse --path-format=absolute --git-common-dir)" || {
  printf 'main-ci-batch-converge: could not resolve the git common dir from %s — refusing to converge blind.\n' \
    "$SCRIPT_DIR" >&2
  exit 20
}
REPO_ROOT="$(dirname "$COMMON_DIR")"
if [[ ! -d "$REPO_ROOT" ]]; then
  printf 'main-ci-batch-converge: resolved repo root %s is not a directory — refusing to converge blind.\n' \
    "$REPO_ROOT" >&2
  exit 20
fi

CONFIG_ARGS=()
if [[ -n "${MAIN_CI_HSTACK_CONFIG:-}" ]]; then
  CONFIG_ARGS=(--config "${MAIN_CI_HSTACK_CONFIG}")
fi

exec "$PYTHON" "$CONVERGER" "$COMMAND" --repo-root "$REPO_ROOT" \
  ${CONFIG_ARGS[@]+"${CONFIG_ARGS[@]}"} ${EXTRA_ARGS[@]+"${EXTRA_ARGS[@]}"}
