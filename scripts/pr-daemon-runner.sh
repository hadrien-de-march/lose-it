#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# Resolve the SHARED checkout root even when invoked from a linked worktree.
# ``git rev-parse --git-common-dir`` can be either relative (``.git``) or
# absolute (``/path/to/shared/.git``). The previous ``cd "${COMMON_GIT_DIR}/.."``
# was a no-op from the wrong CWD when the common-dir came back relative, so
# the runner ended up exporting ``${PREFIX}_REPO`` to whatever the caller
# happened to be in rather than the shared checkout.  Always cd into
# REPO_ROOT first, resolve the common dir, then normalise to absolute.
_common_raw="$(cd "${REPO_ROOT}" && git rev-parse --git-common-dir)"
if [[ "${_common_raw}" != /* ]]; then
  _common_raw="${REPO_ROOT}/${_common_raw}"
fi
COMMON_GIT_DIR="$(cd "${_common_raw}" && pwd)"
SHARED_REPO_ROOT="$(cd "${COMMON_GIT_DIR}/.." && pwd)"

# Dropbox-safety hard guard: the codex worker must run from a linked
# worktree, never from the shared (Dropbox-synced) checkout. Running
# permissionless agents in the shared checkout would leak in-flight
# branch switches and writes to every other agent via Dropbox sync.
# REPO_ROOT is derived from this script's directory, so if the script
# was invoked via the shared checkout's scripts/ — directly or through
# a stale symlink — REPO_ROOT will equal SHARED_REPO_ROOT and we must
# refuse before exporting env vars or starting the worker.
if [[ "${REPO_ROOT}" == "${SHARED_REPO_ROOT}" ]]; then
  echo "pr-daemon-runner: REPO_ROOT (${REPO_ROOT}) is the shared checkout" \
       "(${SHARED_REPO_ROOT}); refusing to launch codex worker from a" \
       "Dropbox-synced repository. Run the daemon from a linked worktree" \
       "outside Dropbox (e.g., ~/ClaudeWorktrees/<repo>/<slot>)." >&2
  exit 3
fi

# Derive the consumer-facing env-var prefix from .hstack.yaml so the daemon
# exports ``${PREFIX}_REPO`` / ``${PREFIX}_WORKTREE_ROOT`` etc. matching the
# target repo rather than hardcoding a single donor's prefix.
repo_env_prefix() {
  local yaml="${SHARED_REPO_ROOT}/.hstack.yaml"
  [[ -f "${yaml}" ]] || { printf 'HSTACK\n'; return 0; }
  # The matched=1 flag below is load-bearing: ``exit`` in awk still
  # runs the END block, so without explicitly setting matched the
  # fallback ``print "HSTACK"`` would emit a second line after the
  # real prefix and corrupt downstream indirect-expansion variable
  # names.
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
# Validate the prefix is a syntactically-valid shell identifier before
# using it for indirect expansion / export — hyphens, spaces, leading
# digits, or other non-[A-Za-z0-9_] characters would otherwise produce
# opaque "bad substitution" / "not a valid identifier" errors that do
# not name the offending .hstack.yaml value.
if [[ ! "${REPO_ENV_PREFIX}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
  echo "pr-daemon-runner: invalid env_var_prefix '${REPO_ENV_PREFIX}' from" \
       "${SHARED_REPO_ROOT}/.hstack.yaml — must match [A-Za-z_][A-Za-z0-9_]*" >&2
  exit 2
fi
PR_DAEMON_PREFIX="${REPO_ENV_PREFIX}_PR_DAEMON"

_pr_var="${PR_DAEMON_PREFIX}_PR_NUMBER"
_state_var="${PR_DAEMON_PREFIX}_STATE_DIR"
_max_age_var="${PR_DAEMON_PREFIX}_WORKER_MAX_AGE_SECONDS"
_codex_bin_var="${PR_DAEMON_PREFIX}_CODEX_BIN"
_worktree_root_var="${REPO_ENV_PREFIX}_WORKTREE_ROOT"
_repo_var="${REPO_ENV_PREFIX}_REPO"

PR_NUMBER="${!_pr_var:-}"
STATE_DIR="${!_state_var:-${REPO_ROOT}/coordination/.pr-daemon}"
LOG_DIR="${STATE_DIR}/logs"
RUNNER_LOG="${LOG_DIR}/runner.log"
WORKER_LOG="${LOG_DIR}/worker.log"
LOCK_DIR="${STATE_DIR}/runner.lock"
WORKER_LOCK_DIR="${STATE_DIR}/worker.lock"
WORKER_MAX_AGE_SECONDS="${!_max_age_var:-1800}"
CODEX_BIN="${!_codex_bin_var:-codex}"

mkdir -p "${LOG_DIR}"

log() {
  printf '[%s] %s\n' "$(date -u +"%Y-%m-%dT%H:%M:%SZ")" "$*" | tee -a "${RUNNER_LOG}"
}

acquire_lock() {
  local lock_dir="$1"
  if ! mkdir "${lock_dir}" 2>/dev/null; then
    return 1
  fi
  printf '%s\n' "$$" > "${lock_dir}/pid"
}

release_lock() {
  local lock_dir="$1"
  rm -rf "${lock_dir}"
}

lock_pid_is_live() {
  local lock_dir="$1"
  local pid_file="${lock_dir}/pid"
  [[ -f "${pid_file}" ]] || return 1
  local pid
  pid="$(cat "${pid_file}")"
  [[ -n "${pid}" ]] || return 1
  kill -0 "${pid}" 2>/dev/null
}

lock_age_seconds() {
  local lock_dir="$1"
  python3 - <<'PY' "${lock_dir}"
import os, sys, time
path = sys.argv[1]
try:
    print(int(time.time() - os.path.getmtime(path)))
except OSError:
    print(-1)
PY
}

ensure_no_stale_lock() {
  local lock_dir="$1"
  if [[ ! -d "${lock_dir}" ]]; then
    return 0
  fi
  if lock_pid_is_live "${lock_dir}"; then
    return 0
  fi
  log "removing stale lock ${lock_dir}"
  release_lock "${lock_dir}"
}

# Take the worker lock for next_action $1, terminating a holder older than
# WORKER_MAX_AGE_SECONDS. Sets WORKER_LOCK_SKIPPED=1 when this action is skipped
# (logged), 0 when the lock is held. Split out of run_worker.
_acquire_worker_lock() {
  local next_action="$1"
  WORKER_LOCK_SKIPPED=0
  ensure_no_stale_lock "${WORKER_LOCK_DIR}"
  if ! acquire_lock "${WORKER_LOCK_DIR}"; then
    local worker_age worker_pid
    worker_age="$(lock_age_seconds "${WORKER_LOCK_DIR}")"
    worker_pid="$(cat "${WORKER_LOCK_DIR}/pid" 2>/dev/null || true)"
    if [[ "${worker_age}" =~ ^[0-9]+$ ]] && (( worker_age > WORKER_MAX_AGE_SECONDS )) && [[ -n "${worker_pid}" ]]; then
      log "worker lock older than ${WORKER_MAX_AGE_SECONDS}s; terminating pid=${worker_pid}"
      kill "${worker_pid}" 2>/dev/null || true
      sleep 1
      ensure_no_stale_lock "${WORKER_LOCK_DIR}"
      if ! acquire_lock "${WORKER_LOCK_DIR}"; then
        log "worker lock still busy after terminating pid=${worker_pid}; skipping next_action=${next_action}"
        WORKER_LOCK_SKIPPED=1
        return 0
      fi
    else
      log "worker already running; skipping next_action=${next_action}"
      WORKER_LOCK_SKIPPED=1
      return 0
    fi
  fi
}

# The codex worker prompt for next_action $1. Split out of run_worker.
_worker_prompt() {
  local next_action="$1"
  cat <<EOF
You are the background PR daemon for PR #${PR_NUMBER} running from this existing worktree:

- repo_root: ${REPO_ROOT}
- shared_checkout: ${SHARED_REPO_ROOT}
- branch: $(git -C "${REPO_ROOT}" branch --show-current)
- next_action: ${next_action}

Rules:
- Continue working autonomously on PR #${PR_NUMBER} from this worktree.
- Do not pause just because you report status.
- Treat a merge conflict as an immediate blocker to clear, even if checks are still running or not yet populated.
- If checks failed, inspect the failing job or latest agent review and patch immediately.
- If mergeable is CONFLICTING, resolve the merge conflict and continue.
- If checks are green and mergeable, merge the PR.
- Stop only if the PR merges or you hit a real escalation condition.

Begin by inspecting current PR state with gh, then take the next required action now.
EOF
}

# The scheduled-job contract of plan actor-budgets-2026-12, row 4 (docs/plans/actor-budgets-2026-12.md): a job
# asks `actor_budgets.py check` before it starts NEW work. Exit 75 (OVER) sheds this start with a logged, named
# reason; 0 (OK, or UNKNOWN, which only warns) goes on; a check that is missing or fails never stops the job, and
# running work is never stopped. The actor is this repo x codex; --no-measure, since a measure takes minutes.
# Returns 1 to shed the worker. A job with no shedding of its own runs `actor_budgets.py check ... || exit 75`.
_budget_allows_worker() {
  local checker="${SCRIPT_DIR}/actor_budgets.py" out rc=0
  [[ -f "${checker}" ]] || return 0
  out="$(python3 "${checker}" check --cwd "${REPO_ROOT}" --runtime codex --no-measure 2>&1)" || rc=$?
  printf '%s\n' "${out}" >> "${RUNNER_LOG}"
  [[ "${rc}" -eq 75 ]] || return 0
  log "actor budget OVER (${out%%$'\n'*}); shedding the codex worker for next_action=$1 until the next tick"
  return 1
}

run_worker() {
  local next_action="$1"
  local prompt worker_pid

  if ! command -v "${CODEX_BIN}" >/dev/null 2>&1; then
    log "codex CLI not found at ${CODEX_BIN}; cannot execute worker for next_action=${next_action}"
    return 1
  fi
  _budget_allows_worker "${next_action}" || return 0

  # Called plainly, NOT from an `||` list, so errexit still covers every command
  # inside it exactly as it did inline; the skip comes back in WORKER_LOCK_SKIPPED.
  _acquire_worker_lock "${next_action}"
  [[ "${WORKER_LOCK_SKIPPED}" == 0 ]] || return 0

  prompt="$(_worker_prompt "${next_action}")"

  log "starting codex worker for next_action=${next_action}"
  (
    cd "${REPO_ROOT}"
    # shellcheck disable=SC2163  # indirect export required for parameterised prefix
    export "${_repo_var}=${SHARED_REPO_ROOT}"
    if [[ -z "${!_worktree_root_var:-}" ]]; then
      # shellcheck disable=SC2163
      export "${_worktree_root_var}=$(dirname "${REPO_ROOT}")"
    fi
    source "${REPO_ROOT}/scripts/activate-safety-hooks.sh"
    exec "${CODEX_BIN}" exec -C "${REPO_ROOT}" -s danger-full-access --dangerously-bypass-approvals-and-sandbox "${prompt}"
  ) >> "${WORKER_LOG}" 2>&1 &
  worker_pid="$!"
  printf '%s\n' "${worker_pid}" > "${WORKER_LOCK_DIR}/pid"

  wait "${worker_pid}" || {
    local exit_code=$?
    log "codex worker failed for next_action=${next_action} exit_code=${exit_code}"
    release_lock "${WORKER_LOCK_DIR}"
    return "${exit_code}"
  }

  log "codex worker finished for next_action=${next_action}"
  release_lock "${WORKER_LOCK_DIR}"
}

main() {
  if [[ -z "${PR_NUMBER}" ]]; then
    log "${_pr_var} is not set; refusing to run daemon tick"
    exit 1
  fi
  ensure_no_stale_lock "${LOCK_DIR}"
  if ! acquire_lock "${LOCK_DIR}"; then
    log "runner already active; skipping tick"
    exit 0
  fi
  trap 'release_lock "${LOCK_DIR}"' EXIT

  local output next_action
  output="$(bash "${REPO_ROOT}/scripts/pr-daemon.sh" tick)"
  printf '%s\n' "${output}" >> "${RUNNER_LOG}"
  next_action="$(printf '%s\n' "${output}" | awk -F= '/^next_action=/{print $2}' | tail -1)"

  case "${next_action}" in
    ""|wait_and_poll|pause)
      log "no worker action required next_action=${next_action:-none}"
      ;;
    inspect_ci_failure|read_latest_agent_review|resolve_merge_conflict|merge_pr|inspect_pr_state)
      run_worker "${next_action}"
      ;;
    *)
      log "unknown next_action=${next_action}; no worker action taken"
      ;;
  esac
}

main "$@"
