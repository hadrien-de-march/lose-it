#!/usr/bin/env bash
# OPERATOR-INVOKED ONLY (no auto-reverts of merged work, operator directive
# 2026-07-14): the Python helper refuses to run without --operator-requested.
# Gate slips are re-verified IN PLACE and escalated, never auto-reverted.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
exec python3 "${SCRIPT_DIR}/revert_bad_pr_merge.py" "$@"
