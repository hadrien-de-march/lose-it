#!/usr/bin/env bash
# Own-PR batch run — delegates to Python package.
# Legacy bash version: scripts/legacy/codex-own-pr-batch.sh.bak
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Operator kill-switch — refuse the batch run too when codex-own-pr spend is cut,
# BEFORE delegating to Python (belt-and-suspenders: each one-shot it fans out to
# also self-gates via the same helper).
# shellcheck source=_own_pr_killswitch.sh
source "${SCRIPT_DIR}/_own_pr_killswitch.sh" codex
export PYTHONPATH="${SCRIPT_DIR}:${PYTHONPATH:-}"
# Resolve a Python 3.11+ interpreter (hstack#634 defect 1).
# shellcheck source=_pick_codex_pr_python.sh
source "${SCRIPT_DIR}/_pick_codex_pr_python.sh"
exec "$CODEX_PR_PYTHON" -m codex_own_pr batch "$@"
