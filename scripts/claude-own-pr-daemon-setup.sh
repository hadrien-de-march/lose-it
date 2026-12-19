# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 1 of 25 (setup). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LEASE_SCRIPT="${SCRIPT_DIR}/pr-writer-lease.py"

_find_repo_root() {
  local dir="$SCRIPT_DIR"
  while [[ "$dir" != "/" && -n "$dir" ]]; do
    [[ -f "$dir/.hstack.yaml" ]] && { printf '%s\n' "$dir"; return 0; }
    dir="$(dirname "$dir")"
  done
  return 1
}

_yaml_repo_field() {
  # Extract `repo.<key>` from a .hstack.yaml file. Mirrors the parser
  # in templates/scripts/codex_own_pr/state.py:_read_env_var_prefix_from_yaml
  # so both daemons resolve identically.
  local key="$1" file="$2"
  [[ -f "$file" ]] || return 1
  python3 - "$key" "$file" <<'PY'
import re, sys
key, path = sys.argv[1], sys.argv[2]
in_repo = False
with open(path, encoding="utf-8") as fh:
    for line in fh:
        if not in_repo:
            if line.strip() == "repo:":
                in_repo = True
            continue
        if line and not line[0].isspace():
            break
        m = re.match(r"^\s+" + re.escape(key) + r":\s*(.+?)\s*$", line.rstrip("\n"))
        if m:
            print(m.group(1).strip().strip("'\""))
            sys.exit(0)
sys.exit(1)
PY
}

REPO_ROOT="$(_find_repo_root || true)"
HSTACK_YAML="${REPO_ROOT:+$REPO_ROOT/.hstack.yaml}"

# Read repo.env_var_prefix + repo.github from .hstack.yaml. We
# intentionally do NOT swallow errors: an absent .hstack.yaml is a
# legitimate "no prefix configured, use OWN_PR" condition (yaml field
# helper exits 1 when key is absent — caught by ``|| _yaml_rc=$?`` and
# distinguished from a real read error). Any other non-1 exit code
# (parser crash, permission denied, malformed file) is surfaced loudly
# to stderr so a misconfigured ``.hstack.yaml`` cannot silently collapse
# the state-dir segment to ``own_pr-pr-daemon`` (hstack#492 cycle-1
# MEDIUM).
_yaml_rc=0
ENV_VAR_PREFIX="$(_yaml_repo_field env_var_prefix "${HSTACK_YAML:-/dev/null}")" || _yaml_rc=$?
if (( _yaml_rc != 0 && _yaml_rc != 1 )); then
  printf 'claude-own-pr-daemon: failed to read repo.env_var_prefix from %s (exit %d) — fix the malformed yaml, or remove the env_var_prefix field to fall back to OWN_PR\n' \
    "${HSTACK_YAML:-.hstack.yaml}" "$_yaml_rc" >&2
  exit 2
fi
ENV_VAR_PREFIX="${ENV_VAR_PREFIX:-OWN_PR}"
ENV_VAR_PREFIX_LOWER="$(printf '%s' "$ENV_VAR_PREFIX" | tr '[:upper:]' '[:lower:]')"

_yaml_rc=0
REPO_GITHUB_DEFAULT="$(_yaml_repo_field github "${HSTACK_YAML:-/dev/null}")" || _yaml_rc=$?
if (( _yaml_rc != 0 && _yaml_rc != 1 )); then
  printf 'claude-own-pr-daemon: failed to read repo.github from %s (exit %d)\n' \
    "${HSTACK_YAML:-.hstack.yaml}" "$_yaml_rc" >&2
  exit 2
fi

_var_repo_remote="${ENV_VAR_PREFIX}_REPO_REMOTE"
REPO="${!_var_repo_remote:-$REPO_GITHUB_DEFAULT}"

_var_repo_path="${ENV_VAR_PREFIX}_REPO"
_var_daemon_repo_path="${ENV_VAR_PREFIX}_DAEMON_REPO_ROOT"
DRIVE_REPO_PATH="${!_var_daemon_repo_path:-${!_var_repo_path:-$REPO_ROOT}}"

if [[ -z "$REPO" ]]; then
  printf 'claude-own-pr-daemon: cannot resolve GitHub slug — set %s or add repo.github to %s\n' \
    "$_var_repo_remote" "${HSTACK_YAML:-.hstack.yaml}" >&2
  exit 2
fi
if [[ -z "$DRIVE_REPO_PATH" ]]; then
  printf 'claude-own-pr-daemon: cannot resolve repo path — set %s or run from a directory under .hstack.yaml\n' \
    "$_var_repo_path" >&2
  exit 2
fi

STATE_DIR="${HOME}/.claude/${ENV_VAR_PREFIX_LOWER}-pr-daemon"
PIDFILE="${STATE_DIR}/daemon.pid"
LOGFILE="${STATE_DIR}/daemon.log"
ACTIVE_DIR="${STATE_DIR}/active"
# The PID of the ``claude`` process each in-flight ``drive_pr`` child spawned,
# keyed by PR exactly like ``$ACTIVE_DIR``. It lives in the STATE dir, not under
# ``$TMPDIR`` keyed by ``$BASHPID``, because the two readers that matter — the
# operator-typed ``stop`` and a launchd-started daemon's kill-switch — are
# DIFFERENT processes from the one that wrote it and need not share a ``$TMPDIR``
# (macOS gives launchd and a terminal different per-user temp dirs). A path the
# reader cannot reconstruct is a grandchild the kill cannot observe, which is
# the whole hstack#1620 round-3 HIGH.
CHILD_CLAUDE_PID_DIR="${STATE_DIR}/child-claude-pids"
# Where a record is marked UNACCOUNTED: the supervisor writes one of these
# when its wrapper exits $OWN_PR_CHILD_UNACCOUNTED, i.e. when the wrapper
# itself could not say whether claude's process group is gone. A later stop
# reads it, because the wrapper's exit status is a fact only the supervisor
# that waited on it ever sees. Its own directory for the same reason the
# records have one: the orphan sweep treats every entry of
# $CHILD_CLAUDE_PID_DIR as a record.
CHILD_CLAUDE_UNACCOUNTED_DIR="${STATE_DIR}/child-claude-unaccounted"
# The one status the child wrapper invents (see OWN_PR_CHILD_WRAPPER): the
# claude process group could not be accounted for, so this session is
# STRANDED rather than finished.
OWN_PR_CHILD_UNACCOUNTED=144
# How many CONSECUTIVE passes the stranded-child lease keep-alive may hold a
# PR's writer lease while that child's identity cannot be read at all. Under
# it the lease is kept (a transient read must not let a peer into a checkout
# a stranded session still holds); past it the keep-alive stops and the lease
# expires by its TTL (an unidentifiable pid must not block every later writer
# for ever). Both failures are real review findings; the bound is what tells
# them apart.
OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT="${OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT:-5}"
# Validated because the only consumer is an arithmetic comparison inside a
# DETACHED keep-alive: under ``set -u`` a non-numeric value makes ``(( ))`` fail
# with an unbound-variable error, and the caller has already backgrounded that
# subshell and reported success -- so the lease would expire in silence while
# the stranded session may still own the checkout (agent-review HIGH on
# hstack#1633).
#
# Called from the paths that CONSUME it, not at top level before dispatch. Run
# unconditionally at load, it refused every subcommand alike: an inherited
# malformed value made ``stop`` and ``status`` exit 2 without ever reaching
# ``cmd_stop``, so the one command that could end an already-running daemon was
# disabled by a knob that command never reads (agent-review MEDIUM on
# hstack#1633 round 38). Refusing is still loud and still happens before any
# lease is taken.
_validate_stranded_identity_unknown_limit() {
  case "$OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT" in
    "" | *[!0-9]*)
      printf 'own-pr-daemon: OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT must be a whole number of passes; got %s\n' \
        "'${OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT}'" >&2
      exit 2
      ;;
  esac
  # LENGTH-bounded, because bash arithmetic wraps: a digit string past 2^63
  # evaluates to some small number, so an implausibly large limit would become
  # a bound far BELOW the one the operator asked for -- silently, and in the
  # protective direction they did not choose. Same trap, same file, as the
  # length guard on CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS.
  if (( ${#OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT} > 6 )); then
    printf 'own-pr-daemon: OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT=%s is implausibly large; a bound past six digits wraps in bash arithmetic\n' \
      "'${OWN_PR_STRANDED_IDENTITY_UNKNOWN_LIMIT}'" >&2
    exit 2
  fi
}
# Written by ``cmd_stop`` when a child survived or could not be read, and
# honoured by ``cmd_start``.
#
# The pidfile cannot carry this. ``_loop``'s own cleanup removes it when the
# TERM that stops the daemon is handled -- before the child markers are even
# assessed -- and ``cmd_start`` only refuses on a pidfile whose PID is ALIVE,
# so a kept pidfile naming a dead daemon never blocked anything either. The
# guarantee the stop printed was therefore unenforceable in both directions
# (review of hstack#1592). This file is written by the stop itself, after it
# knows the answer, and nothing else deletes it.
STRANDED_FILE="${STATE_DIR}/stranded"
WATCHFILE="${STATE_DIR}/watch.txt"
FOLLOWUP_PARENT_QUARANTINE_DIR="${STATE_DIR}/followup-parent-open"
STARTUP_CLAIM_SLOT_FILE="${STATE_DIR}/startup-claim-slot"
STARTUP_CLAIM_REPO_ROOT_FILE="${STATE_DIR}/startup-claim-repo-root"
# Token source: defaults to ``$LOSEIT_REPO/.env`` (the canonical place for
# the user's checked-out-but-gitignored secrets — `.env` is in `.gitignore`
# repo-wide, so it never travels via git), with optional override via
# ``CLAUDE_DAEMON_TOKENS_FILE``. Falls back to ``$STATE_DIR/tokens.env``
# when neither resolves to an existing file — that lets a multi-repo
# operator pin a daemon-private tokens file outside any working tree.
# Set ``CLAUDE_DAEMON_TOKENS_FILE`` explicitly when the daemon runs
# against a non-QTP repo whose ``.env`` should not be the token source.
if [[ -n "${CLAUDE_DAEMON_TOKENS_FILE:-}" ]]; then
  TOKENS_FILE="$CLAUDE_DAEMON_TOKENS_FILE"
elif [[ -n "${LOSEIT_REPO:-}" && -s "${LOSEIT_REPO}/.env" ]]; then
  TOKENS_FILE="${LOSEIT_REPO}/.env"
else
  TOKENS_FILE="${STATE_DIR}/tokens.env"
fi
ACTIVE_TOKEN_FILE="${STATE_DIR}/active_token"
# ---- Numbers that arrive from outside this process (hstack#1633 round 44) ----
#
# Bash reads a leading-zero literal as OCTAL, so ``08`` -- which every
# digit-only validation in this file accepts, and which a crontab, a config
# file or a two-digit habit produces -- makes the arithmetic FAIL rather than
# compare, and the surrounding ``if`` then takes its false branch. Round 43
# fixed one knob that way and left its siblings, so the same finding came back
# one round later at another one. This is the boundary those numbers now cross.
#
# 0 = ``_OWN_PR_DECIMAL`` holds the base-ten value; 1 = not a plain digit
# string; 2 = too long to survive the arithmetic (bash WRAPS past 2^63, which
# turns an implausibly large bound into a small one, silently).
_OWN_PR_DECIMAL=0
_own_pr_decimal() {
  local value="$1"
  _OWN_PR_DECIMAL=0
  [[ "$value" =~ ^[0-9]+$ ]] || return 1
  if (( ${#value} > 6 )); then
    return 2
  fi
  _OWN_PR_DECIMAL=$(( 10#$value ))
  return 0
}

# One env knob, as a base-ten number, falling back loudly. Printed rather than
# assigned so the knob definitions below stay one line each.
#
# ``printf`` to stderr and not ``log_err``: this runs at LOAD time, before the
# logging helpers further down the file have been defined.
# $4 (optional) is the smallest value that MEANS anything for this knob.
# Zero is a whole number, and a knob that divides is ended by it: with
# ``HSTACK_DAEMON_FLEET_EVERY_N_CYCLES=0`` the poll loop's modulo is a division
# by zero, which under ``set -e`` kills the daemon on its first cycle instead
# of refusing the value (agent-review HIGH on hstack#1633 round 45). Knobs
# where zero is meaningful -- a cap of "no retries", a cooldown of "none" --
# simply do not pass one.
_own_pr_knob_number() {
  local name="$1" raw="$2" fallback="$3" minimum="${4:-0}"
  if _own_pr_decimal "$raw" && (( _OWN_PR_DECIMAL >= minimum )); then
    printf '%s' "$_OWN_PR_DECIMAL"
    return 0
  fi
  printf 'own-pr-daemon: %s=%s is not a usable whole number%s; using %s\n' \
    "$name" "'${raw}'" "$( (( minimum > 0 )) && printf ' of at least %s' "$minimum")" "$fallback" >&2
  printf '%s' "$fallback"
}

# The poll interval goes through the SAME boundary as every other knob. It
# was the one raw assignment left, and it is the knob that reaches `sleep`:
# `CLAUDE_DAEMON_INTERVAL=garbage` let `cmd_start` report success and fork the
# loop, whose first `sleep "$INTERVAL"` then failed under `set -e` and killed
# the daemon -- a daemon reported started, gone one cycle later, with no line
# naming the value that did it (agent-review HIGH on hstack#1633 round 45).
#
# Minimum 60, not 0 or 1 (hstack#4872): a zero poll interval is a spin that pins a core and floods the API, and
# every poll spends the REST bucket one account shares with every session, janitor and scaler (it reached 0 twice
# on 2026-11-25). A value under 60 is refused by name and the daemon polls at 60.
INTERVAL="$(_own_pr_knob_number CLAUDE_DAEMON_INTERVAL "${CLAUDE_DAEMON_INTERVAL:-60}" 60 60)"
MAX_CONCURRENT="$(_own_pr_knob_number CLAUDE_DAEMON_MAX_CONCURRENT "${CLAUDE_DAEMON_MAX_CONCURRENT:-2}" 2 1)"
CI_FAIL_MAX_RETRIES="$(_own_pr_knob_number CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES "${CLAUDE_DAEMON_CI_FAIL_MAX_RETRIES:-2}" 2)"
# Phase 3d: separate cap for INFRA-class CI failures (ENOSPC, runner
# offline, queue eviction, etc.). Auto-rerun via ``gh run rerun
# --failed`` doesn't spawn an LLM session, so we tolerate more
# attempts before escalating than the LLM-burning CODE-class cap.
INFRA_RETRY_CAP="$(_own_pr_knob_number HSTACK_DAEMON_INFRA_RETRY_CAP "${HSTACK_DAEMON_INFRA_RETRY_CAP:-5}" 5)"
# hstack#1251 OPTION A: cancelled-only runs have no failed jobs for
# ``gh run rerun --failed``. Re-run the whole run under a dedicated
# low cap so persistent workflow timeouts reach a human quickly.
CANCEL_RERUN_CAP="$(_own_pr_knob_number HSTACK_DAEMON_CANCEL_RERUN_CAP "${HSTACK_DAEMON_CANCEL_RERUN_CAP:-2}" 2)"

# Infrastructure-GC knobs (Phase 3a/3b/3c). The poll loop runs the
# GC helpers (check-disk-health, check-ip-port-headroom, gc-stale-incidents,
# gc-stale-worktree-locks) once every ``GC_EVERY_N_CYCLES`` polls —
# default 60 polls ≈ 1h at the default 60s interval. The remaining
# knobs match the Python daemon defaults so a host running BOTH
# daemons converges on the same disk-management policy. Set
# ``HSTACK_DAEMON_GC_EVERY_N_CYCLES=0`` to disable GC on this
# daemon entirely. Origin: 2026-05-22 ENOSPC incident.
GC_EVERY_N_CYCLES="$(_own_pr_knob_number HSTACK_DAEMON_GC_EVERY_N_CYCLES "${HSTACK_DAEMON_GC_EVERY_N_CYCLES:-60}" 60)"
GC_INCIDENT_TTL_DAYS="${HSTACK_DAEMON_INCIDENT_TTL_DAYS:-10}"
GC_INCIDENT_MAX_GB="${HSTACK_DAEMON_INCIDENT_MAX_GB:-50}"
GC_DISK_REFUSE_PCT="${HSTACK_DAEMON_DISK_REFUSE_PCT:-95}"
GC_DISK_WARN_PCT="${HSTACK_DAEMON_DISK_WARN_PCT:-90}"
GC_PORT_REFUSE_PCT="${HSTACK_DAEMON_PORT_REFUSE_PCT:-90}"
GC_PORT_WARN_PCT="${HSTACK_DAEMON_PORT_WARN_PCT:-80}"
GC_LOCK_MIN_AGE_HOURS="${HSTACK_DAEMON_LOCK_MIN_AGE_HOURS:-1}"
# Localhost TIME_WAIT count above which an orphaned Colima ``limactl usernet``
# (no live instance) is reaped by ``gc-colima-usernet-orphan.sh``. Only a
# spinning orphan parks thousands of 127.0.0.1 TIME_WAIT sockets, so this gate
# never fires on a healthy or mid-startup Colima. Origin: 2026-07-06 IPv4
# ephemeral-port exhaustion incident.
GC_ORPHAN_TW_THRESHOLD="${HSTACK_DAEMON_ORPHAN_TW_THRESHOLD:-5000}"
# Root-free reclaim for already-parked loopback TIME_WAIT sockets. The daemon
# invokes it only when the IPv4 port probe is WARN/REFUSE and this cooldown has
# expired; the helper itself no-ops below the loopback corpse floor.
GC_TW_RECLAIM_THRESHOLD="${HSTACK_DAEMON_TW_RECLAIM_THRESHOLD:-3000}"
GC_TW_RECLAIM_COOLDOWN_SECONDS="$(_own_pr_knob_number HSTACK_DAEMON_TW_RECLAIM_COOLDOWN_SECONDS "${HSTACK_DAEMON_TW_RECLAIM_COOLDOWN_SECONDS:-600}" 600)"
GC_TW_RECLAIM_MAX_SECONDS="${HSTACK_DAEMON_TW_RECLAIM_MAX_SECONDS:-5}"
# Phase 4 fleet-step cadence — see ``src/hstack/fleet/__init__.py``.
# Counter increments once per poll; fleet step fires when (count %
# FLEET_EVERY_N_CYCLES) == 1 so the FIRST poll triggers detection.
FLEET_EVERY_N_CYCLES="$(_own_pr_knob_number HSTACK_DAEMON_FLEET_EVERY_N_CYCLES "${HSTACK_DAEMON_FLEET_EVERY_N_CYCLES:-5}" 5 1)"
FLEET_CYCLE_COUNT=0
# ``_daemon_orchestrate_defer`` uses this rc to tell ``drive_pr`` to
# retry later WITHOUT falling through to an LLM session on the parent.
# The explicit-watch registration failure path already has an open,
# quarantined follow-up by that point; a parent fallback session can
# let post-session recovery merge the parent while the follow-up is
# still missing from ``WATCHFILE``, orphaning it indefinitely.
# (hstack#776 cycle-16 MEDIUM-1.)
DAEMON_DEFER_NO_PARENT_FALLBACK_RC=42
DO_NOT_MERGE_HELD_RC=9
DAEMON_DO_NOT_MERGE_HELD_RC=43

# ``REGISTRY_DAEMON_ID`` is set by ``cmd_loop`` after the daemon
# registers itself with the SQLite daemon registry
# (``python3 -m hstack.registry``). Subsequent shim calls
# (``heartbeat``, ``pr-phase``, …) address the daemon by this id.
# Empty when registration failed or the registry module is
# unavailable — the daemon keeps running, just without registry
# visibility. (hstack daemon-registry)
REGISTRY_DAEMON_ID=""

# Step-Back signal globals — populated by ``_step_back_classify`` when
# a FAIL verdict triggers the step-back detector, and consumed by
# ``cmd_loop``'s case statement to post the ``USER DECISION REQUIRED``
# comment + mark the PR blocked. Globals (not echoed from
# ``is_actionable``) because the dispatch hinges on the state name,
# which leaves no room to also carry the rendered body / trigger / fp.
# Reset by ``_step_back_classify`` on every entry so a prior PR's
# signal can never leak across the per-PR loop.
STEP_BACK_BODY=""
STEP_BACK_TRIGGER=""
STEP_BACK_FP=""

# Locate the hstack source tree the registry shim imports from. The
# claude daemon often supervises non-hstack repos (loseit/loseit/ds), but
# the registry module lives under hstack. ``$HSTACK_REPO`` is the
# canonical resolver per CLAUDE.md; fall back to the daemon script's
# own ``hstack-repo`` ancestor if it happens to live inside one (e.g.
# the daemon ran out of $HSTACK_REPO itself).
_registry_resolve_hstack_src() {
  if [[ -n "${HSTACK_REPO:-}" && -d "${HSTACK_REPO}/src/hstack/registry" ]]; then
    printf '%s\n' "${HSTACK_REPO}/src"
    return 0
  fi
  local probe
  probe="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
  if [[ -d "${probe}/src/hstack/registry" ]]; then
    printf '%s\n' "${probe}/src"
    return 0
  fi
  return 1
}

# Subprocess shim into ``python3 -m hstack.registry``. Stdout from the
# Python side surfaces to the caller (e.g. ``DAEMON_ID=42`` from
# ``register-daemon``). All errors land in the daemon log; the
# daemon's own work continues even when the registry write fails so
# a SQLite glitch can't kill an in-progress session.
# Run a python module OUT OF the hstack checkout, with PYTHONPATH resolved
# once, here. Every caller that reaches into ``hstack.*`` from this daemon goes
# through this: the registry shim, the fleet step and the meta-fix step all
# need the same two lines, and the meta-fix step shipped without them (#1921).
#
# Redirection is deliberately the CALLER's: one site passes output through,
# one captures combined output, one captures stderr only.
#
# Returns 125 WITHOUT running anything when the checkout cannot be resolved,
# so a caller can tell "there is no hstack here" from "the module failed".
# Not 127: that is what ``python3 -m`` returns when python3 itself is missing,
# and one number for two causes is the exact shape that hid #1921.
_hstack_module_call() {
  local module="${1:-}" hstack_src
  shift || true
  if ! hstack_src="$(_registry_resolve_hstack_src 2>/dev/null)"; then
    return 125
  fi
  PYTHONPATH="${hstack_src}${PYTHONPATH:+:$PYTHONPATH}" \
    python3 -m "$module" "$@"
}

_registry_call() {
  _hstack_module_call hstack.registry "$@"
}

# Best-effort wrapper — never fail the caller. Errors land in the
# daemon log so visibility decay is itself visible. The first arg is
# the registry subcommand; rest are its flags. The subcommand doubles
# as the log label.
_registry_safe_call() {
  local label="${1:-<no-subcommand>}"
  local out rc
  out="$(_registry_call "$@" 2>&1)"
  rc=$?
  if (( rc != 0 )); then
    log "registry: ${label} failed rc=${rc} — visibility may decay. cause: $(_clip_for_log "$out")"
    return "$rc"
  fi
  if [[ -n "$out" ]]; then
    printf '%s\n' "$out"
  fi
  return 0
}
