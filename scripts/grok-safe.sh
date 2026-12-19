#!/usr/bin/env bash
# grok-safe — Safe launcher for the Grok agent with full auto-approval
# while keeping hstack destructive guards active.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PREFIX="LOSEIT"
ALLOW_VAR="${PREFIX}_ALLOW_DANGEROUS"
REPO_VAR="${PREFIX}_REPO"

if [ -n "${!REPO_VAR:-}" ]; then
  REPO_ROOT="${!REPO_VAR}"
fi

HOOKS_DIR="$REPO_ROOT/.safety-hooks/bin"
ACTIVATE_SCRIPT="$REPO_ROOT/scripts/activate-safety-hooks.sh"

export "${ALLOW_VAR}=0"

if [ -x "$ACTIVATE_SCRIPT" ]; then
  source "$ACTIVATE_SCRIPT"
else
  if [ -d "$HOOKS_DIR" ]; then
    case ":$PATH:" in
      *":$HOOKS_DIR:"*) : ;;
      *) export PATH="$HOOKS_DIR:$PATH" ;;
    esac
  fi
fi

echo ""
echo "======================================================================"
echo "  grok-safe — Grok agent with hstack guardrails"
echo "======================================================================"
echo "  Repo prefix : ${PREFIX}"
echo "  Guard status: ACTIVE ( ${ALLOW_VAR}=0 )"
echo ""
echo "  Grok will run with full auto-approval (--permission-mode bypassPermissions)."
echo "  Catastrophic operations remain blocked by the safety wrappers."
echo "======================================================================"
echo ""

exec grok --permission-mode bypassPermissions "$@"
