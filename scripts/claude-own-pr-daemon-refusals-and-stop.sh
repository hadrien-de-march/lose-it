# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 7 of 25 (refusals-and-stop). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Refuse to bring a daemon up while a previous stop left children behind.
#
# ``-e``, not ``-f``: anything at that path blocks. If the stop could not
# write a regular file there -- a directory left by a botched deploy, say --
# the obstruction itself must still refuse the start, or the one case where
# persistence FAILED would be the one case that starts beside a live child
# (review of hstack#1592).
# A daemon that cannot write its own state directory must not start.
#
# This is what makes the stranded contract fail CLOSED. The record write can
# only fail because that directory is unwritable or the path is obstructed;
# the obstruction is caught by the -e/-L test below, and this catches the
# other case -- which the previous revision merely REPORTED, admitting in its
# own error message that both start entries were left unguarded (review of
# hstack#1592). Refusing here is independently right: a daemon that cannot
# record a pidfile, a marker or a claim cannot be supervised at all.
_refuse_if_state_dir_unwritable() {
  local dir probe
  # BOTH directories. STATE_DIR holds the pidfile and the stranded record;
  # ACTIVE_DIR holds the per-child markers that ``drive_pr`` writes. Probing
  # only the first passed a host where ACTIVE_DIR was read-only -- and the
  # marker write then failed inside a call used as an ``if`` condition, where
  # errexit is suppressed, leaving a LIVE child with no marker. cmd_stop then
  # reports a clean stop and a restart launches a second session beside it,
  # which is the precise race this guard exists to prevent (review of
  # hstack#1592).
  for dir in "$STATE_DIR" "$ACTIVE_DIR"; do
    mkdir -p "$dir" 2>/dev/null || true
    probe="${dir}/.write-probe.$$"
    if ! : > "$probe" 2>/dev/null; then
      printf 'REFUSING to start: %s is not writable, so this daemon could not record a\n' "$dir" >&2
      printf 'pidfile, a child marker or a stranded stop -- and an unrecordable child is\n' >&2
      printf 'exactly how a second daemon ends up running beside a live one.\n' >&2
      return 3
    fi
    rm -f "$probe" 2>/dev/null || true
  done
}

_refuse_if_stranded() {
  # ``-e`` follows symlinks and is FALSE for a dangling one, so a stranded
  # record written through a symlink whose target vanished would have let both
  # start entries through -- the one case where persistence failed being the
  # one case that starts beside a live child, which is what this guard exists
  # to make impossible. ``-L`` catches the link itself (review of hstack#1592).
  [[ -e "$STRANDED_FILE" || -L "$STRANDED_FILE" ]] || return 0
  printf 'REFUSING to start: a previous stop left children unaccounted for.\n' >&2
  # CHECKED: the refusal is useless without the reason, and "could not read
  # it either" is itself the diagnostic an operator needs (review of
  # hstack#1592).
  if ! cat "$STRANDED_FILE" >&2; then
    printf 'and the record itself could not be read; inspect %s directly\n' "$STRANDED_FILE" >&2
  fi
  printf 'Investigate, then remove %s to allow a start.\n' "$STRANDED_FILE" >&2
  return 3
}

cmd_start() {
  # Validated on the operator-facing path too, so a malformed knob is refused
  # in the terminal that typed ``start`` rather than only in the daemon log
  # once the fork has already happened.
  _validate_stranded_identity_unknown_limit
  # ---- Operator kill-switch (hstack#1620) ----
  # FIRST statement in the function, before flag parsing, before the gh-config
  # pin, and before ``_persist_startup_claim_state`` claims a worktree slot.
  # Refusing before the CLAIM is the part that matters: the observed damage was
  # a checkout, not a spend — an own-pr run took a consumer worktree onto
  # ``own-pr/25`` and cleaned it, discarding gitignored working state, while
  # the operator believed own-pr was off (it was, for codex only).
  #
  # ``stop`` / ``status`` / ``restart``'s stop half are deliberately NOT gated,
  # so a daemon that is already running can still be inspected and stopped
  # after the switch goes in — same rule as the codex launcher.
  # shellcheck source=_own_pr_killswitch.sh
  source "${SCRIPT_DIR}/_own_pr_killswitch.sh" claude

  # A previous stop left a child alive, or could not tell. Starting beside it
  # is the race the whole stranded path exists to prevent, and the pidfile
  # could not carry the fact: the loop cleanup removes it when the stopping
  # TERM is handled, and this guard only ever refused on a pidfile whose PID
  # was ALIVE (review of hstack#1592). The record is explicit instead.
  _refuse_if_state_dir_unwritable || return $?
  _refuse_if_stranded || return $?
  # Parse optional flags.
  #
  # ``--ultramerge`` flips the daemon into the operator-confirmed
  # velocity-override mode documented in
  # ``templates/claude/commands/own-pr.md`` (see "Ultramerge Mode").
  # The flag persists as a marker file in ``$STATE_DIR`` so subsequent
  # ``status`` / ``restart`` invocations don't lose the setting, and
  # so the ``_loop`` body can detect it on every wake-up without
  # depending on the operator's invocation env.
  #
  # ``--no-ultramerge`` is the EXPLICIT opt-out — a bare ``start`` no
  # longer silently nukes a previously-persisted marker (hstack#335
  # MEDIUM). Operators who genuinely want to disable ultramerge type
  # the negation explicitly; transient operator-typed ``start``
  # invocations preserve the prior mode.
  local ultramerge_set=""
  _start_read_flags "$@"
  if [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; then
    if ! _release_unused_startup_claim_if_needed_on_already_running; then
      exit 1
    fi
    printf 'already running (PID %s)\n' "$(cat "$PIDFILE")" >&2
    exit 1
  fi
  mkdir -p "$STATE_DIR"
  _start_apply_ultramerge_mode
  # Per-daemon gh-config isolation (hstack#870) — MUST precede the
  # freshness gate, which shells git (and git may use ``gh auth
  # git-credential``), and any later gh invocation.
  _setup_daemon_gh_config

  _start_check_source_freshness
  nohup bash "$0" _loop >>"$LOGFILE" 2>&1 &
  echo $! >"$PIDFILE"
  printf 'started PID %s, logging to %s\n' "$!" "$LOGFILE"
}

# Refuse to start (exit 7) when the daemon source is stale and cannot be fast-forwarded
# Split out of cmd_start for the size cap (#1489) and called in place, so it runs in cmd_start's scope.
_start_check_source_freshness() {
  # Source-freshness gate (Phase 2b). The daemon executes whatever
  # code is on disk at process-start; $HSTACK_REPO is Dropbox-synced
  # and another machine's commits arrive asynchronously, so a daemon
  # launched from a stale checkout silently runs old code (2026-05-22
  # incident: 19 commits behind hid a stale-lease fix for ~3 hours).
  # Default: pull (auto-ff-only is the safe daemon-managed behaviour
  # since the pull helper itself refuses dirty/ahead/diverged trees and
  # exits 7 — operators only get blocked on states that need judgment).
  # Set HSTACK_DAEMON_AUTO_PULL=0 to revert to the older refuse-on-stale
  # gate (hstack#907).
  local freshness_mode="pull"
  if [[ "${HSTACK_DAEMON_AUTO_PULL:-}" == "0" ]]; then
    freshness_mode="refuse"
  fi
  local freshness_script="${SCRIPT_DIR}/check-daemon-source-freshness.sh"
  if [[ -x "$freshness_script" ]]; then
    local hstack_root; hstack_root="$(cd "${SCRIPT_DIR}/.." && pwd)"
    local freshness_rc=0
    bash "$freshness_script" "$hstack_root" "$freshness_mode" || freshness_rc=$?
    if [[ $freshness_rc -ne 0 ]]; then
      log_err "daemon refusing to start: source freshness check rc=${freshness_rc} (mode=${freshness_mode})"
      log_err "  resolve: cd ${hstack_root} && git pull --ff-only origin main"
      log_err "  or set HSTACK_DAEMON_AUTO_PULL=0 to disable auto-pull and fail loud instead"
      exit 7
    fi
  else
    log_err "freshness check skipped: ${freshness_script} not executable"
  fi
  return 0
}


# Set, clear or keep the ultramerge marker as the flags ask
# Split out of cmd_start for the size cap (#1489) and called in place, so it runs in cmd_start's scope.
_start_apply_ultramerge_mode() {
  if [[ "$ultramerge_set" == "on" ]]; then
    touch "$STATE_DIR/ultramerge"
    printf 'ultramerge mode ENABLED — daemon will defer HIGH findings via Rule 3 (see own-pr.md)\n'
  elif [[ "$ultramerge_set" == "off" ]]; then
    rm -f "$STATE_DIR/ultramerge"
    printf 'ultramerge mode DISABLED — daemon will treat HIGH findings as absolute merge block\n'
  elif [[ -f "$STATE_DIR/ultramerge" ]]; then
    printf 'ultramerge mode preserved from previous start (use --no-ultramerge to disable)\n'
  fi
  return 0
}


# Read --ultramerge / --no-ultramerge; anything else is a usage error
# Split out of cmd_start for the size cap (#1489) and called in place, so it runs in cmd_start's scope.
_start_read_flags() {
  for arg in "$@"; do
    case "$arg" in
      --ultramerge) ultramerge_set="on" ;;
      --no-ultramerge) ultramerge_set="off" ;;
      *)
        printf 'cmd_start: unknown flag: %s\n' "$arg" >&2
        printf 'usage: %s start [--ultramerge | --no-ultramerge]\n' "$0" >&2
        exit 2
        ;;
    esac
  done
  return 0
}


# Exit codes, so a caller can tell "there was nothing to stop" from "the stop
# did not fully succeed". ``restart`` must refuse to start on the latter:
# starting on top of a daemon whose children are still alive is how two claude
# sessions end up racing on the same PR (hstack#1592 review).
readonly CMD_STOP_NOT_RUNNING=0
readonly CMD_STOP_STRANDED=3
readonly CMD_STOP_PIDFILE_UNREMOVED=4

# A PID this daemon is willing to SIGNAL, or empty.
#
# Only leading/trailing whitespace is trimmed. Squeezing INTERNAL whitespace
# manufactured a PID that was never written: `12 34` became `1234`, a real and
# unrelated process. And a digits-only test accepts `0`, where `kill 0` signals
# the whole process group -- the daemon own group included. So the value must
# survive unchanged as a canonical decimal above 1, or it is not a PID at all
# (review of hstack#1592).
_own_pr_signalable_pid() {
  local raw="$1" trimmed
  trimmed="${raw#"${raw%%[![:space:]]*}"}"
  trimmed="${trimmed%"${trimmed##*[![:space:]]}"}"
  [[ "$trimmed" =~ ^[0-9]+$ ]] || return 1
  [[ "$trimmed" != 0* || "$trimmed" == 0 ]] || return 1
  # LENGTH first, because the comparison below is bash arithmetic and bash
  # arithmetic is signed and wraps: under bash 3.2 an unbounded digit string
  # such as 18446744073709551618 evaluates to 2 and sails through a
  # ``> 1`` test. The following kill then fails on a PID that never existed,
  # and the stop reports clean. No operating system this runs on has a pid
  # above seven digits, so anything longer is not a PID whatever it evaluates
  # to (review of hstack#1592).
  (( ${#trimmed} <= 7 )) || return 1
  (( trimmed > 1 )) || return 1
  printf '%s' "$trimmed"
}

# How long ``cmd_stop`` waits for a signalled child WRAPPER to exit on its own.
#
# It must EXCEED the wrapper's own reaper grace, not undercut it. The wrapper
# runs ``_terminate_child_claude_for_cleanup``, which waits up to
# ``CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS`` (default 3) for claude before
# SIGKILLing its process group, and only then releases the worktree slot. A
# flat one-second escalation SIGKILLed the wrapper in the middle of that, so
# ``_release_child_worktree`` never ran and the slot leaked -- and the marker
# was then removed, letting a restart hand the same slot to a new child while
# the old claude was still being reaped (review of hstack#1592).
#
# Derived from the same variable rather than restated as a number, so raising
# the wrapper's grace cannot silently reintroduce the race.
_child_stop_grace_seconds() {
  local grace="${CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS:-3}"
  case "$grace" in
    '') ;;
    *[!0-9]*)
      # SAID, not silently swallowed: an operator who set a cleanup window and
      # got the default back has no way to learn their value was rejected
      # otherwise (review of hstack#1592).
      printf 'WARNING: CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS=%s is not a plain positive integer; using 3\n' \
        "$grace" >&2
      grace=3
      ;;
  esac
  [[ -n "$grace" ]] || grace=3
  # LENGTH-bounded before the arithmetic, because bash arithmetic WRAPS: a
  # digit string past 2^63 evaluates to some small number, so
  # ...551616 yielded a two-second budget and premature SIGKILL -- the
  # opposite of the longer window the operator asked for. The same trap was
  # fixed in _own_pr_signalable_pid earlier in this PR; it lives wherever a
  # validated digit string meets $(( )).
  if (( ${#grace} > 6 )); then
    printf 'WARNING: CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS=%s is implausibly large; using 3\n' \
      "$grace" >&2
    grace=3
  fi
  # 10# forces base TEN. Bash reads a leading-zero literal as octal, so a
  # perfectly ordinary CLAUDE_DAEMON_CHILD_TERM_GRACE_SECONDS=08 -- which the
  # digit-only validation above accepts -- made the arithmetic fail outright.
  # Under `restart` the OR-list suppresses errexit, so the budget came back
  # EMPTY and the wait collapsed to an immediate SIGKILL: the configured
  # cleanup window skipped and its worktree slot leaked, which is the exact
  # failure this budget exists to prevent (review of hstack#1592).
  printf '%s\n' "$((10#$grace + 2))"
}

# Poll rather than sleep the whole budget: the common case is a wrapper that
# finishes its cleanup quickly, and making every stop pay the worst case would
# be a five-second stop for a daemon with nothing to reap.
_await_children_exiting() {
  local budget index alive
  budget="$(_child_stop_grace_seconds)"
  while (( budget > 0 )); do
    alive=0
    index=0
    while (( index < ${#child_pids[@]} )); do
      if kill -0 "${child_pids[$index]}" 2>/dev/null; then
        alive=1
        break
      fi
      index=$((index + 1))
    done
    (( alive == 1 )) || return 0
    sleep 1
    budget=$((budget - 1))
  done
}

# The daemon PID from the pidfile, or a diagnosed refusal.
#
# Prints the PID on stdout and returns 0; on any problem it explains the
# problem on stderr and returns non-zero, so the caller can ``|| return
# "$CMD_STOP_STRANDED"`` without re-deciding anything.
_read_daemon_pid() {
  local read_rc=0 raw_pid="" pid=""
  raw_pid=$(cat "$PIDFILE") || read_rc=$?
  pid="$(_own_pr_signalable_pid "$raw_pid")" || pid=""
  if (( read_rc != 0 )) || [[ -z "$pid" ]]; then
    # The RAW value is reported, not the validated one: printing the empty
    # string the validator returned hid the corrupt content that caused the
    # refusal, which is the one fact an operator needs (review of hstack#1592).
    printf 'ERROR: pidfile %s exists but holds no usable PID (read rc=%s, value=%s); refusing to report a clean stop\n' \
      "$PIDFILE" "$read_rc" "${raw_pid:-<empty>}" >&2
    printf 'the pidfile is being KEPT: a daemon may be running and this stop cannot prove otherwise\n' >&2
    return 1
  fi
  printf '%s\n' "$pid"
}

# SIGTERM, then SIGKILL, then PROVE the daemon process is gone.
#
# Returns non-zero when it is still alive or could not be signalled at all --
# either way the caller must not report a clean stop.
_terminate_daemon_process() {
  local pid="$1"
  kill -0 "$pid" 2>/dev/null || return 0
  if ! kill "$pid" 2>/dev/null; then
    printf 'ERROR: daemon PID %s is alive but could not be signalled; refusing to report a clean stop\n' "$pid" >&2
    return 1
  fi
  sleep 1
  kill -9 "$pid" 2>/dev/null || true
  sleep 1
  if kill -0 "$pid" 2>/dev/null; then
    printf 'ERROR: daemon PID %s survived SIGKILL; refusing to report a clean stop\n' "$pid" >&2
    return 1
  fi
}
