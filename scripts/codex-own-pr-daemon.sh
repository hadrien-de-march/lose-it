#!/usr/bin/env bash
# Own-PR daemon — delegates to Python package.
# Legacy bash version: scripts/legacy/codex-own-pr-daemon.sh.bak
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="${SCRIPT_DIR}:${PYTHONPATH:-}"
# Resolve a Python 3.11+ interpreter. ``state.py`` imports
# ``datetime.UTC`` (3.11+); macOS system ``python3`` is 3.9.6 and
# would die with a silent ImportError once the daemon's first
# ``write_pulse`` call fires (hstack#634 defect 1).
# shellcheck source=_pick_codex_pr_python.sh
source "${SCRIPT_DIR}/_pick_codex_pr_python.sh"
if [[ "${1:-}" == "daemon" ]]; then
  shift
fi
# Source-freshness gate (Phase 2b — hstack#907). The Python daemon's
# in-process gate runs AFTER ``import codex_own_pr.daemon``, so a
# pull-then-continue from inside the Python process leaves stale code
# in memory. Running the gate here (before the ``exec``) means any
# fast-forward pull happens BEFORE the Python interpreter loads the
# daemon modules, so the daemon always runs the code on disk after
# the pull. Default: ``pull`` (auto-ff only; the helper itself refuses
# dirty/ahead/diverged trees). Set ``HSTACK_DAEMON_AUTO_PULL=0`` to
# revert to the older refuse-on-stale gate.
#
# Decision shape: GATE BY DEFAULT, skip only on a known non-start
# subcommand. The Python argv normalizer (codex_own_pr.cli) reshapes
# many forms — bare PR number, ``--all`` / ``--all-open``,
# ``--watch-refs``, PR URLs, flag-first starts — into ``daemon start``.
# Enumerating every start alias in bash drifts away from the Python
# layer over time; gating by default is safer (a missed skip-case
# only blocks a state-edit, never a start) and leaves the cli as the
# single source of truth on "what is a start".
_freshness_should_gate=1
case "${1:-}" in
  stop|status|ps|pid|list|gc|tail|config|help|version|""|--help|-h|--version)
    _freshness_should_gate=0
    ;;
  watch)
    # ``watch`` alone starts the daemon; ``watch add`` / ``watch remove``
    # / ``watch list`` are state edits and must not be blocked.
    if [[ -n "${2:-}" ]]; then
      _freshness_should_gate=0
    fi
    ;;
esac
# Classify whether the operator disable sentinel is present, absent, or
# INDETERMINATE because an existing ANCESTOR directory is not searchable — the
# bash mirror of the Python ``_disable_sentinel_present`` os.stat classification
# (hstack#1471). ``[[ -f X ]]`` is false BOTH when X is absent AND when ANY
# component of its path is unsearchable, so it fails OPEN on a chmod-000 ANCESTOR
# (a locked ``$HOME`` above ``~/.codex``, not only the immediate dir): a
# pre-existing sentinel below that ancestor would be read as absent and the
# kill-switch silently reopened. This walks the directory chain from the root
# DOWN, verifying each existing component is a searchable directory BEFORE
# descending into it, so an inaccessible ancestor is detected rather than masked.
# Prints one of: ``present`` / ``absent`` / ``blocked:<path>``. $1 MUST be
# absolute (the launcher canonicalizes it below before calling this).
_classify_disable_sentinel() {
  local target="$1"
  # Direct hit: the file is reachable and present.
  if [[ -f "$target" ]]; then
    printf 'present'
    return 0
  fi
  # Descend directory components from the filesystem root. ``rest`` holds the
  # path with its leading slash stripped; the loop consumes one component per
  # iteration and stops when only the final (filename) component remains.
  local rest="${target#/}"
  local prefix=""
  local comp
  while [[ "$rest" == */* ]]; do
    comp="${rest%%/*}"
    rest="${rest#*/}"
    prefix="${prefix}/${comp}"
    # Every prior prefix was confirmed searchable, so these tests are trustworthy.
    if [[ ! -e "$prefix" ]]; then
      # A path component is genuinely MISSING (ENOENT) — the sentinel cannot be
      # below it, so it is genuinely absent.
      printf 'absent'
      return 0
    fi
    if [[ ! -d "$prefix" || ! -x "$prefix" ]]; then
      # The component EXISTS but is not a searchable directory (permission /
      # ENOTDIR): we cannot look inside it, so the sentinel's presence is
      # INDETERMINATE — the caller MUST fail CLOSED.
      printf 'blocked:%s' "$prefix"
      return 0
    fi
  done
  # Every ancestor directory was searchable, so the initial ``[[ -f ]]`` answer
  # was trustworthy and returned false — the sentinel is genuinely absent.
  printf 'absent'
  return 0
}
if [[ $_freshness_should_gate -eq 1 ]]; then
  # ---- Operator kill-switch (master daemon disable) ----
  # A single switch that turns the POSSIBILITY of running the own-pr daemon off:
  # when disabled, the daemon REFUSES TO START (non-start subcommands like stop /
  # status / list are unaffected, so a running daemon can still be inspected and
  # stopped). This exists so an operator can cut off all autonomous daemon codex
  # spend instantly — without uninstalling the tooling. Two equivalent controls;
  # the sentinel FILE wins because it survives across shells and reboots:
  #   * file: create ``$CODEX_OWN_PR_DAEMON_DISABLE_FILE`` (default
  #     ``~/.codex/codex-own-pr-daemon.disabled``)
  #   * env : export ``CODEX_OWN_PR_DAEMON_DISABLED=1``
  # Re-enable by removing the file / unsetting the env var. Checked BEFORE any
  # gh-config or fetch work so a disabled daemon does nothing.
  #
  # Canonicalize a RELATIVE ``CODEX_OWN_PR_DAEMON_DISABLE_FILE`` override to an
  # ABSOLUTE path (against the CALLER's cwd) and EXPORT it BEFORE the daemon is
  # spawned. The Python daemon-loop child runs with ``cwd=<repo root>`` (its parent
  # forks it with ``cwd=repo_root``), so a relative override would resolve to a
  # DIFFERENT file in this launcher (caller cwd) than in the live daemon (repo
  # root) — the runtime kill-switch would then silently miss a sentinel the
  # operator created beside the launch shell (hstack#1471). Resolving here, against
  # ``$PWD``, and exporting the absolute value makes the launcher and every spawned
  # process agree on ONE path. An already-absolute override is left untouched.
  # ``cd`` + ``pwd -P`` is portable on bash 3.2 / BSD where ``readlink -f`` is absent.
  if [[ -n "${CODEX_OWN_PR_DAEMON_DISABLE_FILE:-}" && "${CODEX_OWN_PR_DAEMON_DISABLE_FILE}" != /* ]]; then
    _rel_dir="$(dirname "${CODEX_OWN_PR_DAEMON_DISABLE_FILE}")"
    _rel_base="$(basename "${CODEX_OWN_PR_DAEMON_DISABLE_FILE}")"
    if _abs_dir="$(cd "$_rel_dir" 2>/dev/null && pwd -P)"; then
      CODEX_OWN_PR_DAEMON_DISABLE_FILE="${_abs_dir}/${_rel_base}"
    else
      # Could not canonicalize the parent — it is MISSING or an ancestor is
      # inaccessible. Still make the override ABSOLUTE (against the caller cwd) so
      # it is unambiguous; the decision is NOT taken here — the fail-closed
      # classifier below (_classify_disable_sentinel) re-evaluates the resolved
      # path and treats an inaccessible ancestor as ENGAGED, so this fallback can
      # never reopen the switch (hstack#1471). Never leave the override relative.
      CODEX_OWN_PR_DAEMON_DISABLE_FILE="${PWD}/${CODEX_OWN_PR_DAEMON_DISABLE_FILE}"
    fi
    export CODEX_OWN_PR_DAEMON_DISABLE_FILE
    unset _rel_dir _rel_base _abs_dir
  fi
  _daemon_disable_file="${CODEX_OWN_PR_DAEMON_DISABLE_FILE:-$HOME/.codex/codex-own-pr-daemon.disabled}"
  # Fail CLOSED on an INACCESSIBLE sentinel. ``[[ -f X ]]`` is false BOTH when X is
  # absent AND when ANY component of its path is unsearchable (permission), so a
  # chmod-000 ANCESTOR (a locked ``$HOME`` above ``~/.codex``, not only the
  # immediate dir) would silently REOPEN the switch. ``_classify_disable_sentinel``
  # walks the whole chain and returns ``blocked:<path>`` when an existing ancestor
  # is not searchable — an INDETERMINATE presence is treated as ENGAGED, naming the
  # blocking path rather than suppressing the cause (hstack#1471).
  _daemon_disabled=0
  _disable_reason=""
  _sentinel_state="$(_classify_disable_sentinel "$_daemon_disable_file")"
  case "$_sentinel_state" in
    present)
      _daemon_disabled=1
      _disable_reason="sentinel file present: $_daemon_disable_file"
      ;;
    blocked:*)
      _daemon_disabled=1
      _disable_reason="sentinel presence INDETERMINATE — ancestor not searchable: ${_sentinel_state#blocked:} — failing closed"
      ;;
    *)
      if [[ "${CODEX_OWN_PR_DAEMON_DISABLED:-0}" == "1" ]]; then
        _daemon_disabled=1; _disable_reason="CODEX_OWN_PR_DAEMON_DISABLED=1"
      fi
      ;;
  esac
  if [[ "$_daemon_disabled" == "1" ]]; then
    printf 'codex-own-pr-daemon: DISABLED by operator kill-switch — refusing to start.\n' >&2
    printf '  reason: %s\n' "$_disable_reason" >&2
    printf '  re-enable: rm -f %q   (or unset CODEX_OWN_PR_DAEMON_DISABLED)\n' \
      "$_daemon_disable_file" >&2
    exit 0
  fi
  # Per-daemon gh-config isolation (hstack#870) MUST be pinned BEFORE
  # the freshness fetch — git uses ``gh auth git-credential`` on some
  # daemon hosts, and the global active account can be the wrong one
  # for THIS repo. Idempotent re-pin from bash gives the freshness
  # fetch the same isolated config the Python daemon will see after
  # the ``exec``.
  _gh_isolation_helper="${SCRIPT_DIR}/setup-daemon-gh-config.sh"
  if [[ -x "$_gh_isolation_helper" ]]; then
    _hstack_root_for_isolation="$(cd "${SCRIPT_DIR}/.." && pwd)"
    _gh_isolation_stderr="$(mktemp -t codex-daemon-gh-isolation.XXXXXX.err)"
    _gh_isolation_rc=0
    _gh_config_dir="$(bash "$_gh_isolation_helper" "$_hstack_root_for_isolation" 2>"$_gh_isolation_stderr")" \
      || _gh_isolation_rc=$?
    if [[ $_gh_isolation_rc -ne 0 || -z "$_gh_config_dir" ]]; then
      # Abort BEFORE the freshness fetch — running it without an
      # isolated ``GH_CONFIG_DIR`` recreates the wrong-gh-account
      # path this gate exists to close (hstack#906). The Python
      # daemon's ``_setup_gh_config_dir`` makes the same call as a
      # SystemExit on failure; the bash launcher mirrors that
      # contract.
      printf 'codex-own-pr-daemon: gh-config isolation FAILED rc=%s; refusing to start to avoid wrong-account fetch.\n' \
        "$_gh_isolation_rc" >&2
      if [[ -s "$_gh_isolation_stderr" ]]; then
        printf '  helper stderr:\n' >&2
        sed 's/^/    /' "$_gh_isolation_stderr" >&2
      fi
      printf '  resolve: bash %s %s   # inspect the helper output, then retry.\n' \
        "$_gh_isolation_helper" "$_hstack_root_for_isolation" >&2
      rm -f "$_gh_isolation_stderr"
      exit 8
    fi
    export GH_CONFIG_DIR="$_gh_config_dir"
    rm -f "$_gh_isolation_stderr"
    unset _hstack_root_for_isolation _gh_config_dir _gh_isolation_stderr _gh_isolation_rc
  else
    # Helper absent — abort symmetrically. Without the helper we
    # can't establish isolation, so the freshness fetch must not
    # proceed under the global gh account.
    printf 'codex-own-pr-daemon: gh-config isolation helper missing at %s — refusing to start.\n' \
      "$_gh_isolation_helper" >&2
    printf '  resolve: re-run `hstack sync` or restore the file, then retry.\n' >&2
    exit 8
  fi
  unset _gh_isolation_helper
  freshness_helper="${SCRIPT_DIR}/check-daemon-source-freshness.sh"
  if [[ -x "$freshness_helper" ]]; then
    hstack_root="$(cd "${SCRIPT_DIR}/.." && pwd)"
    freshness_mode="pull"
    if [[ "${HSTACK_DAEMON_AUTO_PULL:-}" == "0" ]]; then
      freshness_mode="refuse"
    fi
    freshness_rc=0
    bash "$freshness_helper" "$hstack_root" "$freshness_mode" || freshness_rc=$?
    if [[ $freshness_rc -ne 0 ]]; then
      printf 'codex-own-pr-daemon: source freshness gate refused start rc=%s (mode=%s)\n' \
        "$freshness_rc" "$freshness_mode" >&2
      printf '  resolve: cd %s && git pull --ff-only origin main\n' "$hstack_root" >&2
      printf '  or set HSTACK_DAEMON_AUTO_PULL=0 to disable auto-pull and fail loud\n' >&2
      exit 7
    fi
  else
    # Silent bypass on a missing helper is a defect — fix the sync.
    # Log to stderr so the operator sees the skip in foreground output.
    printf 'codex-own-pr-daemon: WARNING freshness gate skipped — helper not executable at %s. Run `hstack sync` or restore the file.\n' \
      "$freshness_helper" >&2
  fi
fi
unset _freshness_should_gate
# Default-on incident-sidecar quarantine for daemon-spawned worktree
# claims (hstack#595 sub-fix 3). When a slot is auto-quarantined
# (poisoned worktree, integrity-reset failure, etc.), the daemon
# preserves the wedged state in the incident sidecar and frees the
# slot for re-claim instead of stalling on a permanently locked-out
# pool. ``HSTACK_WORKTREE_SIDECAR=0`` opts out and keeps the legacy
# in-place quarantine for operators who want strict pool sizing —
# the env var is passed through to ``worktree-claim`` unchanged
# when set explicitly.
export HSTACK_WORKTREE_SIDECAR="${HSTACK_WORKTREE_SIDECAR:-1}"
exec "$CODEX_PR_PYTHON" -m codex_own_pr daemon "$@"
