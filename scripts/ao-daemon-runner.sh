#!/usr/bin/env bash
# Wrapper that prepares the env and invokes `ao start`.
#
# Called by the launchd plist installed via
# `scripts/install-ao-launchd.sh`. Splitting the plist (dumb,
# launches a single command) from this runner (sets up env) keeps
# both halves debuggable: operators can re-run this script directly
# from a shell to reproduce what launchd would.
#
# Three things this wrapper guarantees that AO would not get on its
# own:
#
# 1. The repo's ``.safety-hooks/bin`` is first on ``$PATH``. AO
#    invokes ``codex`` via ``execFileAsync("codex", [...])``, which
#    resolves through PATH. With the shim first, AO's Codex calls
#    hit ``.safety-hooks/bin/codex`` (which validates the prompt for
#    dangerous patterns) instead of the raw ``/opt/homebrew/bin/
#    codex``. The shim only covers ``claude`` and ``codex``; git/rm
#    are not shimmed.
# 2. Working directory is the consumer's repo root, so AO's first-
#    run wizard (if the config is somehow missing) detects the
#    correct project.
# 3. Idempotent: re-running while AO is already up just no-ops the
#    duplicate startup attempt.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Resolve the shared checkout root even when invoked from a linked
# worktree. Running AO from the shared checkout would violate the same
# Dropbox-safety rule enforced by the legacy PR daemon runner.
_common_raw="$(cd "${REPO_ROOT}" && git rev-parse --git-common-dir)"
if [[ "${_common_raw}" != /* ]]; then
  _common_raw="${REPO_ROOT}/${_common_raw}"
fi
COMMON_GIT_DIR="$(cd "${_common_raw}" && pwd)"
SHARED_REPO_ROOT="$(cd "${COMMON_GIT_DIR}/.." && pwd)"

if [[ "${REPO_ROOT}" == "${SHARED_REPO_ROOT}" ]]; then
  echo "ao-daemon-runner: REPO_ROOT (${REPO_ROOT}) is the shared checkout" \
       "(${SHARED_REPO_ROOT}); refusing to launch AO from a Dropbox-synced" \
       "repository. Run the daemon from a linked worktree outside Dropbox" \
       "(e.g., ~/ClaudeWorktrees/<repo>/<slot>)." >&2
  exit 3
fi

repo_env_prefix() {
  local yaml="${REPO_ROOT}/.hstack.yaml"
  [[ -f "${yaml}" ]] || { printf 'HSTACK\n'; return 0; }
  awk '
    BEGIN { matched=0 }
    /^repo:[[:space:]]*$/ { in_repo=1; next }
    in_repo && /^[^[:space:]]/ { exit }
    in_repo && /^[[:space:]]+env_var_prefix:[[:space:]]*/ {
      line=$0
      sub(/^[[:space:]]+env_var_prefix:[[:space:]]*/, "", line)
      gsub(/[[:space:]]+$/, "", line)
      gsub(/^["'"'"']|["'"'"']$/, "", line)
      print toupper(line)
      matched=1
      exit
    }
    END { if (!matched) print "HSTACK" }
  ' "${yaml}"
}

REPO_ENV_PREFIX="$(repo_env_prefix)"
REPO_ENV_PREFIX="${REPO_ENV_PREFIX:-HSTACK}"
if [[ ! "${REPO_ENV_PREFIX}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "ERROR: invalid env_var_prefix '${REPO_ENV_PREFIX}' from ${REPO_ROOT}/.hstack.yaml." >&2
  exit 2
fi

_repo_var="${REPO_ENV_PREFIX}_REPO"
# Point the protected-repo anchor (read by the safety-hooks shims via
# PROTECTED_REPO_VAR) at the *shared* checkout, never at this linked
# worktree. The wrappers must keep blocking branch-switches against the
# Dropbox-synced repo even when AO drives commands from a worktree.
# shellcheck disable=SC2163  # indirect export is required for the rendered activation script
export "${_repo_var}=${SHARED_REPO_ROOT}"

source "${REPO_ROOT}/scripts/activate-safety-hooks.sh"

# Where AO writes orchestrator logs / state.
export AO_LOG_DIR="${AO_LOG_DIR:-${REPO_ROOT}/coordination/.ao-daemon/logs}"
mkdir -p "${AO_LOG_DIR}"

# Resolve `ao` binary. Honor an explicit override for hosts that
# have AO installed somewhere other than the user-global npm prefix.
AO_BIN="${AO_BIN:-}"
if [[ -z "${AO_BIN}" ]]; then
  if command -v ao >/dev/null 2>&1; then
    AO_BIN="$(command -v ao)"
  else
    echo "ERROR: \`ao\` is not on PATH and AO_BIN is unset." >&2
    echo "Install agent-orchestrator: \`npm install -g @aoagents/ao\`." >&2
    exit 1
  fi
fi

cd "${REPO_ROOT}"
exec "${AO_BIN}" start "${REPO_ROOT}" --no-dashboard
