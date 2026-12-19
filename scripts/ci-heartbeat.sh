#!/usr/bin/env bash
# Host CI heartbeat — runs every 60s via the <label-prefix>ci-heartbeat LaunchAgent.
#
# Probes the failure modes this runner pool has actually hit (each one caused a
# real CI outage — see the host-CI incident notes):
#   1. Runner.Listener processes dead for registered consumer runners
#   2. Docker daemon (colima) unresponsive
#   3. Dangling ~/.docker/config.json credsStore key (breaks image pulls on
#      cache-miss PRs) — the ONLY probe that auto-remediates: removing the key
#      is idempotent and side-effect-free
#   4. Host disk exhaustion (the 2026-07-01 "load-109 thrash / false-green" root cause)
#   5. Colima VM /var/lib/docker exhaustion (image pulls fail)
#   6. Host load thrash (CI jobs balloon 3min -> 60min timeouts)
#   6b. Runner QoS jail (taskpolicy -b E-core confinement) + load-vs-idle
#      divergence — the 2026-07-16 outage class: load 67 with the host 70%
#      idle, invisible from the repo for days
#   6c. Ungated heavy test work: pytest / xdist processes outside every
#      recorded host admission (pool, semaphore record or slot holder), one
#      problem line per offender -- REPORTED, never blocked (hstack#1740)
#   7. GitHub queue depth (>5 runs queued >10min) + zombie queued runs (>6h),
#      mirroring .github/workflows/runner-health-watchdog.yml thresholds, aged
#      by the CURRENT attempt (run_started_at), never created_at. A zombie is
#      CANCELLED (bounded, tokened) only while, for EVERY queued job of that
#      run, an online runner that is explicitly idle carries all the job's
#      labels; a failed cancel is retried next tick and reported, never
#      auto-allowlisted. Run ids in zombie-allowlist.txt (documented immortal
#      zombies GitHub refuses to cancel/delete) are excluded from BOTH counts.
#   8. IPv4 ephemeral-port exhaustion (auto-remediates orphaned Colima usernet).
#      A `limactl usernet`/`hostagent` left running for a Colima instance that no
#      longer exists busy-loops localhost connections, filling the IPv4 ephemeral
#      range with TIME_WAIT sockets → every new IPv4 connect() fails EADDRNOTAVAIL,
#      which masquerades as a total "Wi-Fi is dead" outage (localhost exhaustion
#      survives Wi-Fi<->hotspot switches). Triple-gated kill: only fires when
#      Colima is confirmed NOT running AND limactl procs exist AND localhost
#      TIME_WAIT > 5000 — so it can never kill a healthy or mid-startup instance.
#      See memory ipv4-port-exhaustion-masked-by-ipv6-2026-07-05.
#
# Output:
#   status.json  — machine-readable current state (ts, healthy, problems, remediations)
#   heartbeat.log — one line per tick, rotated
#   macOS notification on HEALTHY<->DEGRADED transitions and on any remediation
#
# A probe error is NEVER silently skipped: it becomes a DEGRADED problem naming
# the probe and the cause (fail-loud, per hstack canonical principles).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
RUNNER_MAINTAIN="$SCRIPT_DIR/runner-maintain.sh"
# Repo identity (slug, owner/name, gh account, launchd label prefix, runner
# plist roster) resolves at runtime from the consuming repo's .hstack.yaml via
# the shared resolver — canonical templates carry no donor tokens.
# shellcheck source=host_ci_config.sh
source "$SCRIPT_DIR/host_ci_config.sh"
HOST_CI_SCRIPT_DIR="$SCRIPT_DIR"
if ! resolve_host_ci_config; then
  echo "ci-heartbeat FAILED: cannot resolve repo identity (see host_ci_config diagnostics above)" >&2
  exit 1
fi
# RUNNERS_ROOT is the pool root for the WHOLE runner family, so it is resolved
# by the ONE shared resolver every member sources rather than read here:
# parameterizing it in a single member split-brains the pool, which is why an
# earlier attempt was reverted (hstack#1502 review, now family-wide via
# hstack#1503). <PREFIX>_RUNNERS_ROOT wins, HSTACK_RUNNERS_ROOT stays honored for
# existing installs, and both set to different roots fails loud.
if ! resolve_runner_pool_root; then
  echo "ci-heartbeat FAILED: cannot resolve the runner-pool root (see host_ci_config diagnostics above)" >&2
  exit 1
fi
# A RELATIVE pool-root override would resolve against launchd's
# working directory (`/`) rather than the layout the installer persisted, so
# HB_DIR (state dir, logs, status.json) and the §10 burst-pattern anchor
# (${RUNNERS_ROOT}/${BURST_PREFIX}) would both point at the wrong place. Refuse
# a non-absolute root before any of that is derived — mirroring the resolver
# exit above (this runs before the status-writing trap is armed). The refusal
# names RUNNER_POOL_ROOT_VAR — the variable the shared resolver actually
# selected — never the legacy name unconditionally: on a host whose root came
# from <PREFIX>_RUNNERS_ROOT that would send the operator to fix a variable that
# is not in play, and setting the legacy name to a second value is then the
# split-brain the resolver refuses (hstack#1508 review round 17 MEDIUM; same
# rule as the healer installer's relative/symlink refusals).
case "${RUNNERS_ROOT}" in
  /*) ;;
  *)
    echo "ci-heartbeat FAILED: ${RUNNER_POOL_ROOT_VAR:-HSTACK_RUNNERS_ROOT}='${RUNNERS_ROOT}' is not an absolute path — HB_DIR, logs, status.json and the burst-runner pattern would resolve against launchd's working directory and diverge from the installed layout. Set an absolute path." >&2
    exit 1
    ;;
esac
_ov_state="${HOST_CI_ENV_PREFIX}_CI_HEARTBEAT_STATE_DIR"
HB_DIR="${!_ov_state:-${RUNNERS_ROOT}/${HOST_CI_SLUG}-ci-heartbeat}"
# A RELATIVE ${_ov_state} override BYPASSES the RUNNERS_ROOT
# guard above: the default HB_DIR inherits the (already-absolute) RUNNERS_ROOT,
# but an explicit relative override resolves against launchd's working directory
# (`/`) for the running heartbeat while the installer created it relative to the
# checkout — status.json, logs, stamps and the §10/§11 counters would then
# silently diverge from where the installer put them. Refuse a non-absolute
# state dir before any of it is derived (this runs before the status-writing
# trap is armed), mirroring the RUNNERS_ROOT guard and the installer's own.
case "${HB_DIR}" in
  /*) ;;
  *)
    echo "ci-heartbeat FAILED: ${_ov_state}='${HB_DIR}' is not an absolute path — status.json, logs, stamps and the §10/§11 counters would resolve against launchd's working directory and diverge from the installed layout. Set an absolute path." >&2
    exit 1
    ;;
esac
LOG="$HB_DIR/heartbeat.log"
STATUS="$HB_DIR/status.json"
STATE_FILE="$HB_DIR/last_state"
ZOMBIE_ALLOWLIST="$HB_DIR/zombie-allowlist.txt"
REPO="${HOST_CI_REPO}"
GH_USER="${HOST_CI_GH_USER}"
# Burst (ephemeral) runner dir/plist prefix and its reboot shelf — derived
# from the slug so each consumer's governor only ever touches its own burst
# pool (the donor fleet's <slug>-temp-* convention, generalized).
BURST_PREFIX="${HOST_CI_SLUG}-temp-"
LAUNCH_AGENTS="$HOME/Library/LaunchAgents"
DOCKER_CFG="$HOME/.docker/config.json"

GH_QUOTA_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)/.safety-hooks/gh-only"
if [[ ! -x "${GH_QUOTA_DIR}/gh" || ! -f "${GH_QUOTA_DIR}/../bin/gh_quota_floor.py" \
      || ! -f "${GH_QUOTA_DIR}/../bin/gh_quota_argv.py" ]]; then
  echo "ci-heartbeat FAILED: quota shim is incomplete at ${GH_QUOTA_DIR}; enable templates.safety_hooks and sync this checkout." >&2
  exit 1
fi
export PATH="${GH_QUOTA_DIR}:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export HSTACK_GH_CLASS=default
# The interactive session runs a French locale — sysctl/uptime print decimal
# COMMAS ("73,37"), which breaks awk float comparisons. Pin C locale.
export LC_ALL=C

problems=()
remediations=()
status_written=0

# Fail-loud backstop: if the script dies before writing status.json, leave a
# DEGRADED status naming the internal error instead of a stale healthy one.
finish_guard() {
  if [[ "$status_written" -ne 1 ]]; then
    printf '{"ts":"%s","healthy":false,"authoritative":false,"authoritative_record":"last_state","problems":["heartbeat INTERNAL ERROR: script exited before writing status — see launchd.err.log"],"remediations":[]}\n' \
      "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$STATUS"
    echo "$(date +%Y-%m-%dT%H:%M:%S%z) INTERNAL-ERROR heartbeat aborted before status write" >> "$LOG"
  fi
}
trap finish_guard EXIT

# The rest of this script lives in sibling parts (size cap, #1489), sourced here at top level in their
# original order, so every statement runs in this shell at the same point of the run as before. Every part
# is checked before any of them runs: a missing one stops the run here, never halfway through. The directory
# is found without dirname (test harnesses run this script under a PATH holding only the tools they stub).
HB_PARTS_DIR="${BASH_SOURCE[0]%/*}"
[[ "$HB_PARTS_DIR" != "${BASH_SOURCE[0]}" ]] || HB_PARTS_DIR=.
[[ "$HB_PARTS_DIR" == /* ]] || HB_PARTS_DIR="$PWD/$HB_PARTS_DIR"
for _ci_heartbeat_part in bound probes host queue wedge colima restart janitor ghosts throttle phantom report phantom-reconcile; do
  if [[ ! -f "$HB_PARTS_DIR/ci-heartbeat-$_ci_heartbeat_part.sh" ]]; then
    printf 'ci-heartbeat: required part %s is missing; refusing to run partially\n' \
      "$HB_PARTS_DIR/ci-heartbeat-$_ci_heartbeat_part.sh" >&2
    exit 1
  fi
done
unset _ci_heartbeat_part
# (The parts check above was moved up here from the parts' source lines, so the first part,
# `with_timeout`, can be sourced where the function itself used to sit, #3714.)
# shellcheck source=ci-heartbeat-bound.sh
source "$HB_PARTS_DIR/ci-heartbeat-bound.sh"

# Capture a command's stdout, stderr, and exit status WITHOUT a fixed-path stderr
# redirect. A `2>"$fixed_file"` can itself fail to OPEN (unwritable/stale target);
# bash then aborts the command substitution with rc 1 WITHOUT running the command,
# which is indistinguishable from the command's own rc 1 (e.g. pgrep "no match").
# mktemp guarantees a fresh writable sink, so a capture failure can never
# masquerade as a benign command result. Results land in CAP_OUT / CAP_ERR /
# CAP_RC; a failed mktemp yields CAP_RC=127 with a named CAP_ERR so callers still
# fail loud instead of reading a phantom success. bash-3.2 safe.
CAP_OUT=""; CAP_ERR=""; CAP_RC=0
capture_cmd() { # capture_cmd <cmd> [args...]
  local _tmp _mktemp_rc
  # Capture mktemp's own diagnostic in-band. Discarding it made the fail-loud
  # fallback GUESS at disk/TMPDIR exhaustion and erased the failing pathname or
  # permission error an operator needs. Merging stderr into the captured path
  # is safe only because a SUCCESS is then proven by the path naming a regular
  # file: a success that also wrote to stderr would otherwise hand the command
  # below a corrupted sink path.
  _tmp="$(mktemp 2>&1)"
  _mktemp_rc=$?
  if [[ "$_mktemp_rc" -ne 0 || ! -f "$_tmp" ]]; then
    CAP_OUT=""
    CAP_ERR="mktemp FAILED (rc=${_mktemp_rc}, TMPDIR='${TMPDIR:-<unset>}'): ${_tmp:-<no stderr/stdout>}"
    CAP_RC=127
    return 127
  fi
  CAP_OUT="$("$@" 2>"$_tmp")"
  CAP_RC=$?
  CAP_ERR="$(cat "$_tmp" 2>/dev/null)"
  rm -f "$_tmp"
  return "$CAP_RC"
}

# Run <cmd...> with stdout redirected to <stdout_file> and stderr to a FRESH mktemp
# sink — never a fixed $HB_DIR path. A `2>"$HB_DIR/.X-probe.err"` can itself fail to
# OPEN (the path is a directory, unwritable, or on a full disk); bash then aborts the
# command WITHOUT running it, the failure branch reads the wrong/empty fixed file,
# and the diagnostic degrades to a causeless "probe FAILED:". capture_cmd cannot be
# reused here because these probes stream a large JSON body to a FILE, not a shell
# variable. Sets PROBE_ERR (the sink path; the CALLER rm -f's it) and PROBE_RC. On
# mktemp failure sets PROBE_ERR="" / PROBE_RC=127 and returns 127 so the caller fails
# loud instead of ever performing a `2>""` redirect. Pass any GH_TOKEN=... as an
# assignment PREFIX on THIS function call (NOT `env`: with_timeout is a shell
# function that `env` cannot exec; bash 3.2 exports a prefix on a function invocation
# through to the grandchild, and with_timeout stays reachable through "$@"). bash-3.2
# safe.
PROBE_ERR=""; PROBE_RC=0
probe_to_file() { # probe_to_file <stdout_file> <cmd...>
  local _out="$1"; shift
  if ! PROBE_ERR="$(mktemp 2>/dev/null)"; then
    PROBE_ERR=""; PROBE_RC=127
    return 127
  fi
  # Install the stderr sink BEFORE the stdout file: redirections apply left to
  # right, so if "$_out" is itself unopenable (e.g. a stale directory at that
  # path) the "cannot open" error lands in the already-installed PROBE_ERR
  # rather than the caller's stderr. The reverse order leaks that error past
  # PROBE_ERR and the failure branch then reports a causeless FAILED — the very
  # masking this helper exists to prevent (hstack#1433 round-21 MEDIUM).
  "$@" 2>"$PROBE_ERR" > "$_out"
  PROBE_RC=$?
  return "$PROBE_RC"
}

# Non-empty cause for a probe/parse failure diagnostic. Pull the useful line from a
# captured stderr file: the FIRST line for a command's own stderr ("first" — gh puts
# its error there), the LAST non-empty line for a Python traceback (default — the
# actionable exception; the first line is the useless "Traceback (most recent call
# last):"). When stderr is EMPTY — a timeout/signal kill leaves none — still name the
# failure so the diagnostic is never causeless: rc 124 (coreutils timeout) and 142
# (128+SIGALRM, the with_timeout alarm) read as a timeout.
err_cause() {  # err_cause <stderr_file> <rc> [first|last]
  local _line
  if [[ "${3:-last}" == first ]]; then
    _line="$(head -1 "$1" 2>/dev/null | tr -d '\r' | tr '\n' ' ')"
  else
    _line="$(awk 'NF{l=$0} END{if(l!="")print l}' "$1" 2>/dev/null | tr -d '\r')"
  fi
  if [[ -n "$_line" ]]; then
    printf '%s' "$_line"
  elif [[ "$2" == 124 || "$2" == 142 ]]; then
    printf '<no stderr — timed out>'
  else
    printf '<no stderr>'
  fi
}

# Read the runner root anchor without erasing plist failures. Callers may use
# the value only when this returns zero; every failure names the plist, exact
# plutil return code, and stderr/stdout so a malformed or unreadable plist is
# distinguishable from a missing runner.
_read_plist_program() { # _read_plist_program <plist>
  local _plist="$1" _output _rc
  _output="$(plutil -extract ProgramArguments.0 raw "$_plist" 2>&1)"
  _rc=$?
  if [[ "$_rc" -ne 0 ]]; then
    printf 'plutil ProgramArguments.0 FAILED for %s (rc=%s): %s\n' \
      "$_plist" "$_rc" "${_output:-<no stderr/stdout>}" >&2
    return "$_rc"
  fi
  if [[ -z "$_output" ]]; then
    printf 'plutil ProgramArguments.0 EMPTY for %s (rc=0)\n' "$_plist" >&2
    return 65
  fi
  printf '%s\n' "$_output"
}

# Bounded recursive process-tree SIGTERM. The burst-runner governor (§10) needs
# this because a Runner.Listener's own SIGTERM handler WAITS for the in-flight
# job to finish before exiting — which defeats load relief — and killing only
# the listener orphans its Runner.Worker + pytest-xdist grandchildren, which
# keep burning cores. killtree walks children-first so nothing is reparented to
# launchd mid-kill. bash-3.2 safe (launchd runs this under /bin/bash).
killtree() { # killtree <pid>
  local p="$1" c children child_rc kill_err
  capture_cmd pgrep -P "$p"
  child_rc="$CAP_RC"
  children="$CAP_OUT"
  if [[ "$child_rc" -gt 1 ]]; then
    printf 'killtree child enumeration FAILED for pid %s (pgrep rc=%s): %s\n' \
      "$p" "$child_rc" "${CAP_ERR:-<no stderr>}" >&2
    return "$child_rc"
  fi
  for c in $children; do
    killtree "$c" || return $?
  done
  if ! kill_err="$(kill -TERM "$p" 2>&1)"; then
    printf 'killtree SIGTERM FAILED for pid %s: %s\n' \
      "$p" "${kill_err:-<no stderr>}" >&2
    return 1
  fi
}

# ERE-escape a fixed string so `pgrep -f` treats a consumer-controlled
# filesystem path LITERALLY. An unescaped `.` matches any character and an
# `actions-runner[1]` path segment reads as a regex character class, so a
# runner could fail to match its OWN process or wrongly match a sibling
# `runner1`, producing false liveness / Worker decisions. Escapes every ERE
# metacharacter except `-` (literal outside a bracket expression, so leaving it
# keeps paths readable and stable). Pure bash-3.2 (no subprocess); the burst
# governor (§10) escapes its pattern via python3 re.escape — this is the same
# intent for the per-runner probes that assemble a pattern in-loop.
ere_escape() { # ere_escape <literal> -> ERE-safe form on stdout
  local _s="$1" _c _out="" _i
  for (( _i = 0; _i < ${#_s}; _i++ )); do
    _c="${_s:_i:1}"
    case "$_c" in
      '\'|'.'|'^'|'$'|'*'|'+'|'?'|'('|')'|'['|']'|'{'|'}'|'|') _out="${_out}\\${_c}" ;;
      *) _out="${_out}${_c}" ;;
    esac
  done
  printf '%s' "$_out"
}

# Cooldown-stamp helpers for the background self-heal launchers (colima
# autostart, loopback-TIME_WAIT reclaim). An ABSENT stamp means "never run" and
# is FRESH (epoch 0, rc 0); a PRESENT-but-unreadable stamp (permission error) or
# non-numeric content is CORRUPT and returns rc 1 with a diagnostic on stderr.
# The old `cat 2>/dev/null || echo 0` collapsed a permission error into epoch 0,
# so the cooldown read as expired and relaunched a background start EVERY 60s;
# callers MUST fail loud and refuse the cooldown-gated action instead.
read_cooldown_stamp() { # read_cooldown_stamp <stamp-file> -> epoch on stdout
  local _f="$1" _val
  if [[ ! -e "$_f" ]]; then
    printf '0'
    return 0
  fi
  if ! _val="$(cat "$_f" 2>&1)"; then
    printf 'cooldown stamp %s exists but is UNREADABLE: %s\n' \
      "$_f" "${_val:-<no stderr>}" >&2
    return 1
  fi
  # Validate the RAW value (command substitution already trimmed the trailing
  # newline). Do NOT strip interior whitespace first: `${_val//[[:space:]]/}`
  # collapsed a corrupt `1 2` into `12` and read it as a valid epoch. Any
  # embedded whitespace means the stamp is corrupt → the fail-loud path. Bound
  # the digit length (1-15 keeps the value far inside intmax) so nothing can
  # overflow the caller's arithmetic.
  if [[ ! "$_val" =~ ^[0-9]{1,15}$ ]]; then
    printf 'cooldown stamp %s holds non-numeric content %q\n' "$_f" "$_val" >&2
    return 1
  fi
  # Normalize base-10 BEFORE returning. A leading-zero stamp like `08` is a
  # valid decimal epoch, but a caller's (( now_epoch - last_epoch > 600 )) reads
  # `08` as INVALID OCTAL under bash 3.2, aborts the arithmetic, and treats the
  # cooldown gate as false WITHOUT surfacing a problem — silently disabling the
  # repair. 10# forces decimal, matching the §10 thrash-tick and §11
  # phantom-streak counters (grep 10# in this file for the established idiom).
  printf '%s' "$((10#$_val))"
}

# Persist a cooldown stamp, failing LOUD on a write error: an unrecorded start
# would relaunch the background job every tick (the failure the cooldown exists
# to prevent), so the caller must skip the launch when this returns non-zero.
# Write via temp+rename (round-19 HIGH): a direct `printf > "$_f"` CANNOT
# overwrite an EXISTING read-only stamp file, so an expired-but-read-only stamp
# left the cooldown UNrecorded and the self-heal relaunched every 60s tick. A
# rename needs write permission on the DIRECTORY, not on the target file, so
# `mv -f "$_f.tmp" "$_f"` succeeds over a read-only stamp when the dir is
# writable, and it makes the stamp write ATOMIC (no torn stamp a concurrent
# read_cooldown_stamp could observe). A genuine failure (e.g. a read-only DIR,
# where the temp cannot even be created) still returns non-zero with its stderr
# reason; clean up any partial temp so it cannot accrete.
write_cooldown_stamp() { # write_cooldown_stamp <stamp-file> <epoch>
  local _f="$1" _epoch="$2" _err
  if ! _err="$( { printf '%s\n' "$_epoch" > "$_f.tmp" && mv -f "$_f.tmp" "$_f"; } 2>&1 )"; then
    rm -f "$_f.tmp"
    printf 'cooldown stamp %s WRITE failed: %s\n' \
      "$_f" "${_err:-<no stderr>}" >&2
    return 1
  fi
}

# shellcheck source=ci-heartbeat-probes.sh
source "$HB_PARTS_DIR/ci-heartbeat-probes.sh"
# shellcheck source=ci-heartbeat-host.sh
source "$HB_PARTS_DIR/ci-heartbeat-host.sh"
# shellcheck source=ci-heartbeat-queue.sh
source "$HB_PARTS_DIR/ci-heartbeat-queue.sh"
# shellcheck source=ci-heartbeat-wedge.sh
source "$HB_PARTS_DIR/ci-heartbeat-wedge.sh"
# shellcheck source=ci-heartbeat-colima.sh
source "$HB_PARTS_DIR/ci-heartbeat-colima.sh"
# shellcheck source=ci-heartbeat-restart.sh
source "$HB_PARTS_DIR/ci-heartbeat-restart.sh"
# shellcheck source=ci-heartbeat-janitor.sh
source "$HB_PARTS_DIR/ci-heartbeat-janitor.sh"
# shellcheck source=ci-heartbeat-ghosts.sh
source "$HB_PARTS_DIR/ci-heartbeat-ghosts.sh"
# shellcheck source=ci-heartbeat-throttle.sh
source "$HB_PARTS_DIR/ci-heartbeat-throttle.sh"
# shellcheck source=ci-heartbeat-phantom.sh
source "$HB_PARTS_DIR/ci-heartbeat-phantom.sh"
# shellcheck source=ci-heartbeat-report.sh
source "$HB_PARTS_DIR/ci-heartbeat-report.sh"
