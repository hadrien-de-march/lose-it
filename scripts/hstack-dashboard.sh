#!/usr/bin/env bash
# hstack-dashboard — install / manage the local hstack dashboard
# service from any synced consumer repo.
#
# Why this script exists: the hstack Python package isn't on PyPI.
# Without a wrapper, an operator on a fresh Mac has to either
# ``pip install -e $HSTACK_REPO`` (touches Dropbox-synced state) OR
# hand-write a launchd plist. This script does both in one command:
#
#   bash scripts/hstack-dashboard.sh install   # one-time setup
#   bash scripts/hstack-dashboard.sh status
#   bash scripts/hstack-dashboard.sh uninstall
#
# Internals:
# * Finds a python interpreter that has fastapi / uvicorn / pydantic
#   importable. If none does, pip-installs them with ``--user``.
# * Builds the React bundle in ``$HSTACK_REPO/src/hstack/dashboard/
#   frontend/`` when ``$HSTACK_REPO/src/hstack/resources/
#   dashboard_dist/index.html`` is missing.
# * Writes ``~/Library/LaunchAgents/com.hstack.dashboard.plist`` with
#   ``PYTHONPATH=$HSTACK_REPO/src`` so the dashboard loads the
#   hstack Python package directly from the Dropbox-shared
#   checkout — no pip install of the hstack package itself.
# * ``launchctl load`` to start the service (auto-restart on crash
#   thanks to ``KeepAlive``).
#
# macOS-only. Refuses with an actionable error on Linux/WSL.

set -uo pipefail

_SELF="$(basename "$0")"
readonly _SELF
readonly _PORT="${HSTACK_DASHBOARD_PORT:-8765}"
readonly _LABEL="com.hstack.dashboard"
readonly _PLIST="$HOME/Library/LaunchAgents/${_LABEL}.plist"
readonly _LOG_DIR="$HOME/Library/Logs/hstack"

_log() { echo "[$_SELF] $*" >&2; }
_die() { echo "[$_SELF] ERROR: $*" >&2; exit 1; }

_SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)" \
  || _die "could not resolve the directory of ${BASH_SOURCE[0]}"
readonly _SCRIPT_DIR
# shellcheck source=_hstack_dashboard_plist.sh
source "${_SCRIPT_DIR}/_hstack_dashboard_plist.sh" \
  || _die "could not source ${_SCRIPT_DIR}/_hstack_dashboard_plist.sh (run hstack sync)"

_first_python_candidate() {
  local candidate
  for candidate in python3.14 python3.13 python3.12 python3; do
    local bin
    bin="$(command -v "$candidate" 2>/dev/null)" || continue
    printf '%s\n' "$bin"
    return 0
  done
  return 1
}

_single_line() {
  local value="$1"
  value="${value//$'\n'/ }"
  printf '%s' "$value"
}

_launchctl_list_contains_label() {
  local output="$1"
  awk -v label="$_LABEL" '$3 == label {found=1} END {exit(found ? 0 : 1)}' <<<"$output"
}

_launchctl_list_output_or_die() {
  local context="$1"
  local output rc
  output="$(launchctl list 2>&1)"
  rc=$?
  if [[ $rc -eq 0 ]]; then
    printf '%s' "$output"
    return 0
  fi
  output="$(_single_line "$output")"
  _die "launchctl list failed while $context (rc=$rc): ${output:-no output}"
}

_launchctl_unload_or_die() {
  local context="$1"
  local output rc
  output="$(launchctl unload "$_PLIST" 2>&1)"
  rc=$?
  if [[ $rc -eq 0 ]]; then
    return 0
  fi
  output="$(_single_line "$output")"
  _die "launchctl unload failed while $context (rc=$rc): ${output:-no output}"
}

_launchctl_load_or_die() {
  local output rc
  output="$(launchctl load "$_PLIST" 2>&1)"
  rc=$?
  if [[ $rc -eq 0 ]]; then
    return 0
  fi
  output="$(_single_line "$output")"
  _die "launchctl load failed (rc=$rc): ${output:-no output}"
}

_refuse_non_macos() {
  if [[ "$(uname -s)" != "Darwin" ]]; then
    _die "only macOS (Darwin) is supported. Detected: $(uname -s). \
Manual launch: HSTACK_DASHBOARD_BIND_PORT=$_PORT python3 -m hstack.dashboard"
  fi
}

_resolve_hstack_repo() {
  # Operator convention: $HSTACK_REPO is the Dropbox-shared canonical
  # checkout. The dashboard's Python source lives at
  # $HSTACK_REPO/src/hstack/dashboard/.
  if [[ -z "${HSTACK_REPO:-}" ]]; then
    _die "\$HSTACK_REPO is unset. Set it to the hstack canonical \
checkout path and retry. (Typical: ~/Dropbox/Claude/HStack/hstack-repo)"
  fi
  if [[ ! -d "$HSTACK_REPO/src/hstack/dashboard" ]]; then
    _die "\$HSTACK_REPO=$HSTACK_REPO has no src/hstack/dashboard/. \
Check the path or run ``git pull`` in \$HSTACK_REPO."
  fi
}

# Try each candidate python in order; return the first that satisfies
# the dashboard's runtime requirements (PYTHONPATH + fastapi import).
_find_python() {
  local hstack_src="$HSTACK_REPO/src"
  for candidate in python3.14 python3.13 python3.12 python3; do
    local bin
    bin="$(command -v "$candidate" 2>/dev/null)" || continue
    if PYTHONPATH="$hstack_src" "$bin" -B -c \
        'import hstack.dashboard, fastapi, uvicorn, pydantic' \
        >/dev/null 2>&1; then
      printf '%s\n' "$bin"
      return 0
    fi
  done
  return 1
}

# Install fastapi / uvicorn / pydantic / httpx into the named python's
# --user site-packages. Returns 0 on success.
_install_runtime_deps() {
  local py="$1"
  _log "installing runtime deps into $py --user site-packages"
  "$py" -m pip install --user --quiet \
    'fastapi>=0.115' 'uvicorn[standard]>=0.30' 'pydantic>=2.7' 'httpx>=0.27' \
    || _die "pip install of runtime deps failed."
}

# Build the React bundle if dashboard_dist/index.html is missing.
_ensure_bundle() {
  local index="$HSTACK_REPO/src/hstack/resources/dashboard_dist/index.html"
  if [[ -f "$index" ]]; then
    _log "frontend bundle already built at $(dirname "$index")"
    return 0
  fi
  _log "building frontend bundle (one-time)"
  local frontend="$HSTACK_REPO/src/hstack/dashboard/frontend"
  if [[ ! -d "$frontend" ]]; then
    _die "frontend source missing at $frontend. Check \$HSTACK_REPO."
  fi
  if ! command -v npm >/dev/null 2>&1; then
    _die "``npm`` is not on PATH. Install Node.js \
(``brew install node``) and retry."
  fi
  (cd "$frontend" && npm install --no-audit --no-fund && npm run build) \
    || _die "frontend build failed. Check $frontend output above."
  [[ -f "$index" ]] || _die "build reported success but $index is missing."
}

# Dry-run install: name the interpreter and print the plist that WOULD be
# written, touching nothing.
_install_dry_run() {
  local py
  py="$(_first_python_candidate)" \
    || _die "no python interpreter found on PATH. Install python3.14 \
(``brew install python@3.14``) or add a python3 binary to PATH."
  _log "dry-run using python: $py"
  echo "# would write to $_PLIST"
  _render_plist "$py"
}

# Resolve the python the service will run, installing the runtime deps when
# no interpreter can import them yet. Assigns the caller's ``py``.
_resolve_install_python() {
  if ! py="$(_find_python)"; then
    # Try the most likely candidate, install deps, and re-find.
    local candidate
    for candidate in python3.14 python3.13 python3.12 python3; do
      if command -v "$candidate" >/dev/null 2>&1; then
        _install_runtime_deps "$(command -v "$candidate")"
        if py="$(_find_python)"; then
          break
        fi
      fi
    done
    [[ -n "$py" ]] || _die "no python interpreter found that can run \
the dashboard after attempting dep install. Install python3.14: \
``brew install python@3.14``."
  fi
}

# A reinstall over a loaded service unloads it first; an unloaded one only
# gets its plist overwritten.
_unload_before_reinstall() {
  if [[ -f "$_PLIST" ]]; then
    local list_output
    list_output="$(_launchctl_list_output_or_die "checking existing service before reinstall")" || exit 1
    if _launchctl_list_contains_label "$list_output"; then
      _launchctl_unload_or_die "reloading existing service"
    else
      _log "$_LABEL is not currently loaded; overwriting the plist only"
    fi
  fi
}

_cmd_install() {
  _refuse_non_macos
  _resolve_hstack_repo
  local dry_run=0
  for arg in "$@"; do
    case "$arg" in
      --dry-run) dry_run=1 ;;
      *) _die "unknown ``install`` flag: $arg" ;;
    esac
  done
  _log_ci_passthrough
  if [[ "$dry_run" -eq 1 ]]; then
    _install_dry_run
    return 0
  fi
  _install_and_load
}

# The non-dry-run half of ``install``, split out to keep _cmd_install under the size cap.
_install_and_load() {
  _ensure_bundle
  local py
  _resolve_install_python
  _log "using python: $py"
  mkdir -p "$(dirname "$_PLIST")" "$_LOG_DIR"
  _unload_before_reinstall
  _render_plist "$py" > "$_PLIST"
  _launchctl_load_or_die
  _log "loaded $_PLIST"
  _log "dashboard URL: http://localhost:$_PORT/"
}

_cmd_uninstall() {
  _refuse_non_macos
  if [[ ! -f "$_PLIST" ]]; then
    _log "$_PLIST not present (already uninstalled)."
    return 0
  fi
  local list_output
  list_output="$(_launchctl_list_output_or_die "checking existing service before uninstall")" || exit 1
  if _launchctl_list_contains_label "$list_output"; then
    _launchctl_unload_or_die "uninstalling dashboard service"
  else
    _log "$_LABEL is not currently loaded; removing the plist only"
  fi
  rm -f "$_PLIST"
  _log "removed $_PLIST"
}

# The ``launchd:`` status line, from ``launchctl list``.
_status_launchd_line() {
  local listed pid
  local launchctl_output
  if launchctl_output="$(launchctl list 2>&1)"; then
    listed="$(awk -v label="$_LABEL" '$3 == label {print}' <<<"$launchctl_output")"
    if [[ -n "$listed" ]]; then
      pid="$(echo "$listed" | awk '{print $1}')"
      if [[ "$pid" == "-" ]]; then
        pid="not running"
      fi
      echo "launchd:  loaded   (pid=$pid)"
    else
      echo "launchd:  not loaded"
    fi
  else
    local rc=$?
    launchctl_output="$(_single_line "$launchctl_output")"
    echo "launchd:  unknown  (launchctl list failed: rc=$rc; ${launchctl_output:-no output})"
  fi
}

_cmd_status() {
  _refuse_non_macos
  if [[ -f "$_PLIST" ]]; then
    echo "plist:    present  ($_PLIST)"
  else
    echo "plist:    absent   (run ``$_SELF install``)"
  fi
  _status_launchd_line
  if curl -fsS "http://127.0.0.1:$_PORT/healthz" >/dev/null 2>&1; then
    echo "healthz:  ok       (http://127.0.0.1:$_PORT/)"
  else
    echo "healthz:  unreachable"
  fi
}

_usage() {
  cat >&2 <<EOF
Usage: $_SELF <command> [options]

Commands:
  install [--dry-run]   Install the launchd service (auto-builds bundle,
                        auto-resolves python, writes plist + loads).
  uninstall             Unload and remove the launchd plist.
  status                Report launchd state + healthz probe.

Environment:
  HSTACK_REPO           Required. Path to the canonical hstack checkout.
  HSTACK_DASHBOARD_PORT Optional. Default 8765.

macOS-only (LaunchAgents).
EOF
}

main() {
  if [[ $# -lt 1 ]]; then
    _usage
    exit 2
  fi
  local cmd="$1"
  shift
  case "$cmd" in
    install) _cmd_install "$@" ;;
    uninstall) _cmd_uninstall "$@" ;;
    status) _cmd_status "$@" ;;
    -h|--help|help) _usage; exit 0 ;;
    *) _usage; exit 2 ;;
  esac
}

main "$@"