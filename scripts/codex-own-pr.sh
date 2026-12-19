#!/usr/bin/env bash
# Own-PR single run — prefers the preserved legacy shell runner on the
# bare ``<pr_ref> [extra...]`` hot path so the wrapper exposes the
# runner's exact exit semantics (0 / 2 / 4 / 17 / 23 / 24) without an
# intermediate Python subprocess that can be SIGKILLed (-9) under high
# CI concurrency (hstack#639, surfaced by QTP#2039 / hstack#641).
#
# Resolution order:
#   1. **Hot path** (legacy contract: bare ``<pr_ref> [extra...]`` with
#      optional ``--`` separator, no ``-`` flags):
#      ``exec`` ``scripts/legacy/codex-own-pr.sh.bak`` directly when it
#      exists. This is the only invocation shape the daemon and the
#      ``codex-fix-issue.sh`` caller produce — and the only one ever hit
#      by the high-concurrency CI runs that surface the OOM kill.
#   2. **Flag path** (any leading ``-`` argument: ``--engine claude``,
#      ``--model gpt-5.5``, ``-h``, ``--help``, etc.):
#      delegate to ``python3 -m codex_own_pr run "$@"`` so argparse
#      handles the flags. The Python ``_cmd_run`` itself walks the
#      runner-resolution chain to ``_compat_script_path`` →
#      ``scripts/legacy/codex-own-pr.sh.bak`` and inherits the same
#      exit semantics from the .bak. The flag path is operator-only and
#      not covered by the OOM failure surface.
#   3. **Fallback** (no .bak on disk AND hot-path arg shape):
#      delegate to ``python3 -m codex_own_pr run "$@"`` for checkouts
#      that no longer ship the preserved bash runner.
#
# Argument contract on the hot path: the legacy runner takes a PR ref
# as ``$1`` and joined extra instructions as ``$2``. The wrapper:
#   * passes the PR ref as ``$1``;
#   * strips an optional ``--`` separator that callers may have inserted
#     to match the Python contract;
#   * joins any remaining tail tokens into a single ``$2`` string.
#
# The literal substring ``python3 -m codex_own_pr`` MUST remain in this
# file (and does, in both delegate paths) so the daemon's runner-
# resolver ``_resolve_executing_runner_path`` in ``codex_own_pr/child.py``
# keeps treating this wrapper as the "thin Python shim" and walks the
# .bak resolution chain. Removing the marker would route the engine
# probe at the wrapper itself instead of the runner that actually
# executes.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Operator kill-switch — refuse a DIRECTLY-INVOKED one-shot when codex-own-pr
# spend is cut, BEFORE any lease acquisition or codex work (closes the hole the
# daemon-only switch left for manual / batch / rerun-loop invocations).
# The executor argument is REQUIRED: the helper covers both executors since
# hstack#1620, and a sourced file with no argument would inherit this script's
# own $1 (a PR number).
# shellcheck source=_own_pr_killswitch.sh
source "${SCRIPT_DIR}/_own_pr_killswitch.sh" codex

_hstack_pr_lease_heartbeat_pid=""
_hstack_pr_lease_acquired=0
_hstack_pr_lease_owner_pid=""
_hstack_pr_lease_writer_pid=""
_hstack_pr_lease_heartbeat_failed_file=""
_hstack_pr_lease_writer_pid_file=""
_hstack_pr_lease_acquired_repo_root=""

# Move to a guaranteed-existing directory before any cleanup subprocess.
# If the cwd has been deleted (worktree purge while the child runs, parent
# rm -rf), every subsequent bash + python3 invocation fails with
# "getcwd: cannot access parent directories" / "Fatal Python error: error
# evaluating path" — masking the actual cleanup work behind a generic
# shell-init crash and leaving the PR writer lease held until manual
# recovery. hstack#911.
_hstack_chdir_to_safe_dir() {
  local candidate
  for candidate in \
      "${_hstack_pr_lease_acquired_repo_root:-}" \
      "${HSTACK_PR_WRITER_LEASE_REPO:-}" \
      "${SCRIPT_DIR:-}" \
      "${HOME:-}" \
      "/tmp" \
      "/"; do
    [[ -n "$candidate" && -d "$candidate" ]] || continue
    if cd "$candidate" 2>/dev/null; then
      return 0
    fi
  done
  return 0
}

_hstack_release_pr_writer_lease() {
  local rc=$?
  # Repair the cwd FIRST: every subsequent kill/wait is local but the
  # python3 release fork below would inherit a deleted cwd and crash on
  # startup. hstack#911.
  _hstack_chdir_to_safe_dir
  if [[ -n "$_hstack_pr_lease_heartbeat_pid" ]]; then
    kill "$_hstack_pr_lease_heartbeat_pid" >/dev/null 2>&1 || true
    wait "$_hstack_pr_lease_heartbeat_pid" >/dev/null 2>&1 || true
  fi
  if [[ -n "$_hstack_pr_lease_heartbeat_failed_file" && -f "$_hstack_pr_lease_heartbeat_failed_file" ]]; then
    rm -f "$_hstack_pr_lease_heartbeat_failed_file"
    rm -f "$_hstack_pr_lease_writer_pid_file"
    exit "$rc"
  fi
  rm -f "$_hstack_pr_lease_writer_pid_file"
  if [[ "$_hstack_pr_lease_acquired" -eq 1 && -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" && -n "${HSTACK_PR_WRITER_LEASE_PR:-}" ]]; then
    local release_repo_root="${_hstack_pr_lease_acquired_repo_root:-${HSTACK_PR_WRITER_LEASE_REPO:-}}"
    if [[ -z "$release_repo_root" ]]; then
      release_repo_root="$(pwd -P 2>/dev/null || echo "${SCRIPT_DIR}")"
    fi
    local release_output=""
    if ! release_output="$(python3 "${SCRIPT_DIR}/pr-writer-lease.py" release "$HSTACK_PR_WRITER_LEASE_PR" \
      --repo-root "$release_repo_root" \
      --token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then
      printf 'codex-own-pr: failed to release PR writer lease for PR #%s: %s\n' \
        "$HSTACK_PR_WRITER_LEASE_PR" "$release_output" >&2
    fi
  fi
  exit "$rc"
}

_hstack_pr_number_from_ref() {
  local pr_ref="${1:-}"
  if [[ "$pr_ref" =~ ^[0-9]+$ ]]; then
    printf '%s\n' "$pr_ref"
    return 0
  fi
  if [[ "$pr_ref" =~ ^#([0-9]+)$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
    return 0
  fi
  if [[ "$pr_ref" =~ /pull/([0-9]+)([^0-9].*)?$ ]]; then
    printf '%s\n' "${BASH_REMATCH[1]}"
    return 0
  fi
  return 1
}

_hstack_acquire_pr_writer_lease_if_needed() {
  local pr_ref="${1:-}"
  local pr_number=""
  pr_number="$(_hstack_pr_writer_lease_preflight "$pr_ref")" || return $?
  if [[ -n "${HSTACK_PR_WRITER_LEASE_TOKEN:-}" ]]; then
    _hstack_check_inherited_pr_writer_lease "$pr_number"
    return $?
  fi
  local lease_env
  if ! lease_env="$(python3 "${SCRIPT_DIR}/pr-writer-lease.py" acquire "$pr_number" \
    --repo-root "$(pwd -P)" \
    --owner "${OWN_PR_DAEMON_AGENT:-${HSTACK_PR_WRITER_OWNER:-codex}}" \
    --engine "${OWN_PR_DAEMON_ENGINE:-codex}" \
    --holder-kind codex-own-pr-manual \
    --owner-pid "$$" \
    --format shell)"; then
    printf '%s\n' "$lease_env" >&2
    return 75
  fi
  eval "$lease_env"
  _hstack_pr_lease_acquired=1
  _hstack_pr_lease_owner_pid=$BASHPID
  # Snapshot the repo root at lease-acquire time. The cleanup trap may
  # fire from a deleted cwd (worktree purge) where $(pwd -P) errors; using
  # the snapshotted value keeps --repo-root resolvable regardless of the
  # cwd state at trap time. hstack#911.
  _hstack_pr_lease_acquired_repo_root="${HSTACK_PR_WRITER_LEASE_REPO:-$(pwd -P 2>/dev/null || echo "")}"
  _hstack_pr_lease_heartbeat_failed_file="${TMPDIR:-/tmp}/hstack-pr-writer-heartbeat-failed-${BASHPID}"
  _hstack_pr_lease_writer_pid_file="${TMPDIR:-/tmp}/hstack-pr-writer-pid-${BASHPID}"
  rm -f "$_hstack_pr_lease_heartbeat_failed_file"
  rm -f "$_hstack_pr_lease_writer_pid_file"
  trap _hstack_release_pr_writer_lease EXIT INT TERM
  _hstack_start_pr_writer_lease_heartbeat
}

# Print the PR number for $1, or refuse (75) when it cannot be resolved or the
# lease tooling (pr-writer-lease.py, python3) is missing. Side-effect free.
_hstack_pr_writer_lease_preflight() {
  local pr_ref="${1:-}"
  local pr_number=""
  if ! pr_number="$(_hstack_pr_number_from_ref "$pr_ref")"; then
    printf 'codex-own-pr: cannot resolve PR number from %s; refusing to run own-pr without a lease.\n' \
      "${pr_ref:-<empty>}" >&2
    return 75
  fi
  if [[ ! -f "${SCRIPT_DIR}/pr-writer-lease.py" ]]; then
    printf 'codex-own-pr: missing PR writer lease script at %s; refusing to run own-pr without a lease.\n' \
      "${SCRIPT_DIR}/pr-writer-lease.py" >&2
    return 75
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    printf 'codex-own-pr: python3 is required for PR writer leases; refusing to run own-pr without a lease.\n' >&2
    return 75
  fi
  printf '%s\n' "$pr_number"
}

# An inherited lease must be for THIS PR and still valid; 75 refuses the run.
_hstack_check_inherited_pr_writer_lease() {
  local pr_number="$1"
  if [[ "${HSTACK_PR_WRITER_LEASE_PR:-}" != "$pr_number" ]]; then
    printf 'codex-own-pr: inherited PR writer lease is for PR #%s, not requested PR #%s; refusing to run without the correct lease.\n' \
      "${HSTACK_PR_WRITER_LEASE_PR:-<unset>}" "$pr_number" >&2
    return 75
  fi
  local lease_check_output=""
  if ! lease_check_output="$(python3 "${SCRIPT_DIR}/pr-writer-lease.py" check "$pr_number" \
    --repo-root "$(pwd -P)" \
    --token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then
    printf 'codex-own-pr: inherited PR writer lease for PR #%s is invalid: %s\n' \
      "$pr_number" "$lease_check_output" >&2
    return 75
  fi
  return 0
}

# Background heartbeat for the acquired lease: on a failed heartbeat it marks
# the failure, terminates the writer and the owner, and exits.
_hstack_start_pr_writer_lease_heartbeat() {
  (
    _hstack_lease_sleep_pid=""
    trap '[[ -n "${_hstack_lease_sleep_pid:-}" ]] && kill "$_hstack_lease_sleep_pid" >/dev/null 2>&1 || true; exit 0' INT TERM
    while true; do
      sleep "${HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS:-60}" &
      _hstack_lease_sleep_pid=$!
      wait "$_hstack_lease_sleep_pid" || exit 0
      _hstack_lease_sleep_pid=""
      _hstack_heartbeat_output=""
      if ! _hstack_heartbeat_output="$(python3 "${SCRIPT_DIR}/pr-writer-lease.py" heartbeat "$HSTACK_PR_WRITER_LEASE_PR" \
        --repo-root "$(pwd -P)" \
        --token "$HSTACK_PR_WRITER_LEASE_TOKEN" 2>&1)"; then
        printf 'codex-own-pr: PR writer lease heartbeat failed for PR #%s: %s\n' \
          "$HSTACK_PR_WRITER_LEASE_PR" "$_hstack_heartbeat_output" >&2
        touch "$_hstack_pr_lease_heartbeat_failed_file" >/dev/null 2>&1 || true
        _hstack_writer_pid="$(cat "$_hstack_pr_lease_writer_pid_file" 2>/dev/null || true)"
        if [[ -n "$_hstack_writer_pid" ]]; then
          pkill -TERM -P "$_hstack_writer_pid" >/dev/null 2>&1 || true
          kill -TERM "$_hstack_writer_pid" >/dev/null 2>&1 || true
        fi
        kill -TERM "$_hstack_pr_lease_owner_pid" >/dev/null 2>&1 || true
        exit 1
      fi
    done
  ) &
  _hstack_pr_lease_heartbeat_pid=$!
}

# Detect any ``-`` / ``--`` flag in the full argv (not just $1) so that
# operator-only invocations like ``bash codex-own-pr.sh --engine claude
# 15`` or ``--model gpt-5.5 15`` route to the Python parser even when
# the flag follows the PR ref. ``--`` is the standard argparse
# end-of-flags separator: stop scanning at it, since everything after
# is positional "extra instructions" that may legitimately start with
# ``-`` (e.g. ``bash codex-own-pr.sh 123 -- --fix-review``).
has_flag=0
for arg in "$@"; do
  if [[ "$arg" == "--" ]]; then
    break
  fi
  if [[ "$arg" == -* ]]; then
    has_flag=1
    break
  fi
done

# Legacy bash version: scripts/legacy/codex-own-pr.sh.bak
LEGACY_RUNNER="${SCRIPT_DIR}/legacy/codex-own-pr.sh.bak"
if [[ -x "$LEGACY_RUNNER" && "$has_flag" -eq 0 ]]; then
  if [[ $# -lt 1 ]]; then
    # Match the legacy runner's no-args usage exit so callers see
    # the same contract whether or not we shimmed through.
    exec bash "$LEGACY_RUNNER"
  fi
  pr_ref="$1"
  shift
  _hstack_acquire_pr_writer_lease_if_needed "$pr_ref"
  if [[ "${1:-}" == "--" ]]; then
    shift
  fi
  if [[ "$_hstack_pr_lease_acquired" -eq 1 ]]; then
    if [[ $# -gt 0 ]]; then
      bash "$LEGACY_RUNNER" "$pr_ref" "$*" &
    else
      bash "$LEGACY_RUNNER" "$pr_ref" &
    fi
    _hstack_pr_lease_writer_pid=$!
    printf '%s\n' "$_hstack_pr_lease_writer_pid" > "$_hstack_pr_lease_writer_pid_file"
    if wait "$_hstack_pr_lease_writer_pid"; then
      legacy_rc=0
    else
      legacy_rc=$?
    fi
    _hstack_pr_lease_writer_pid=""
    rm -f "$_hstack_pr_lease_writer_pid_file"
    exit "$legacy_rc"
  fi
  if [[ $# -gt 0 ]]; then
    exec bash "$LEGACY_RUNNER" "$pr_ref" "$*"
  fi
  exec bash "$LEGACY_RUNNER" "$pr_ref"
fi

# Either the .bak is missing OR an operator passed flags. Resolve a
# Python 3.11+ interpreter (hstack#634 defect 1) and delegate to the
# package entry point, which itself walks the runner-resolution chain
# to find a .bak in the shared checkout if one exists there.
export PYTHONPATH="${SCRIPT_DIR}:${PYTHONPATH:-}"
# shellcheck source=_pick_codex_pr_python.sh
source "${SCRIPT_DIR}/_pick_codex_pr_python.sh"
exec "$CODEX_PR_PYTHON" -m codex_own_pr run "$@"
