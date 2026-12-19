# shellcheck shell=bash
# runner-self-heal.sh, part 2 of 5 (kill). Sourced by runner-self-heal.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# After SIGTERM: wait up to $3 ticks for pid $1 (started at $2) to leave, then
# SIGKILL and wait again. 0 = gone; 1 = not, with the reason in _KILL_ERR or the
# pid in _KILL_SURVIVORS. Split out of _terminate_proc.
_await_exit_or_kill() {
  local pid="$1" start="$2" ticks="$3" rc
  _wait_for_exit "$pid" "$start" "$ticks"
  rc=$?
  [[ "$rc" -eq 0 ]] && return 0
  if [[ "$rc" -eq 2 ]]; then
    _kill_failed "cannot confirm pid ${pid} exited after SIGTERM: ${_PROC_START_ERR:-<no stderr>}"
    return 1
  fi
  if ! _signal_pid -KILL "$pid"; then
    _kill_failed "SIGKILL to pid ${pid} was refused: ${_SIGNAL_ERR:-<no stderr>}"
    return 1
  fi
  _wait_for_exit "$pid" "$start" "$ticks"
  rc=$?
  [[ "$rc" -eq 0 ]] && return 0
  [[ "$rc" -eq 2 ]] && {
    _kill_failed "cannot confirm pid ${pid} exited after SIGKILL: ${_PROC_START_ERR:-<no stderr>}"
    return 1
  }
  _KILL_SURVIVORS="${_KILL_SURVIVORS}${_KILL_SURVIVORS:+ }${pid}"
  return 1
}

_terminate_proc() {
  # Terminate pid $1, which must still be the process that started at $2:
  # SIGTERM, up to ``CANCEL_LOOP_TERM_WAIT`` seconds for it to leave, then
  # SIGKILL and the same budget to CONFIRM it left. 0 = it is gone; 1 = it is
  # not, with the reason APPENDED to ``_KILL_ERR`` or the pid to ``_KILL_SURVIVORS``.
  local pid="$1" start="$2" ticks rc signal_rc
  ticks=$(( CANCEL_LOOP_TERM_WAIT * 5 ))
  _signal_pid -TERM "$pid"
  signal_rc=$?
  if [[ "$signal_rc" -eq 2 ]]; then
    # NOT eligible for the benign race below. That race excuses a refusal
    # because the process is gone anyway; it says nothing about a host that
    # could not be read, and letting it cover both reported a healed runner for
    # a tick that had detected an I/O failure (agent-review MEDIUM on #1858).
    _kill_failed "SIGTERM to pid ${pid} was refused and its cause could not be read: ${_SIGNAL_ERR}"
    return 1
  fi
  if [[ "$signal_rc" -ne 0 ]]; then
    # A pid that exited between the identity check and the signal is simply
    # healed-nothing, not a failure. Anything else -- including a ``ps`` that
    # cannot say -- keeps the refusal, because then the Worker may well still be
    # there and the runner is still holding its slot.
    _same_proc "$pid" "$start"
    rc=$?
    [[ "$rc" -eq 1 ]] && return 0
    _kill_failed "SIGTERM to pid ${pid} was refused: ${_SIGNAL_ERR:-<no stderr>}"
    return 1
  fi
  _await_exit_or_kill "$pid" "$start" "$ticks"
}

_terminate_stuck_worker() {
  # Terminate every ``<pid> <start>`` record in $1, and do not stop at the first
  # failure: a second stuck pid is exactly as much of a held slot as the first.
  # 0 = every one of them is gone, 1 = at least one is not (``_KILL_ERR`` /
  # ``_KILL_SURVIVORS``, each naming EVERY failed pid, not only the last).
  local line rc=0
  _KILL_SURVIVORS=""
  _KILL_ERR=""
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    _terminate_proc "${line%% *}" "${line#* }" || rc=1
  done <<<"$1"
  return "$rc"
}

_proc_alive() {
  local sink rc
  sink="$(mktemp)"
  pgrep -f "$1" >/dev/null 2>"$sink"
  rc=$?
  _PROC_ALIVE_ERR="$(_clip_file_for_log "$sink" 200)"
  rm -f "$sink"
  if _clip_read_failed "$_PROC_ALIVE_ERR"; then
    # A probe whose own diagnostic could not be read is not a probe that can be
    # trusted, whatever pgrep returned. Reporting the ERROR status routes into
    # the fail-safe branch the callers already have -- skip the runner, log the
    # cause, and count it into the tick integrity status -- instead of a
    # successful-looking 0 that hides a detected I/O failure (MEDIUM on #1858).
    return 2
  fi
  case $rc in
    0) return 0 ;;
    1) return 1 ;;
    *) return 2 ;;
  esac
}

# A missing / unreadable pool root must fail LOUD, never look like an empty pool
# (a typo or unmounted pool root would otherwise silently heal nothing
# and report success). ``-d`` alone is not enough: a directory the healer cannot
# read/traverse (wrong owner, restrictive mode) would let the runner scan below
# return an EMPTY set and tick ``checked=0`` as if the pool were genuinely empty,
# hiding the permission fault. Require read AND execute so a scan error surfaces.
if [[ ! -d "$RUNNERS_ROOT" ]]; then
  log "${POOL_ROOT_VAR} is not a readable directory: ${RUNNERS_ROOT} — refusing (healed nothing)"
  exit 2
fi
if [[ -L "$RUNNERS_ROOT" ]]; then
  # A root whose FINAL component is a symlink is refused loudly. ``find "$root"``
  # with the default -P treats a symlinked root as a FILE and never descends, so
  # it would tick ``checked=0`` and leave a loaded dead runner OFFLINE. We refuse
  # rather than silently follow it: a symlinked pool root is an ambiguous operator
  # override whose physical target can be re-pointed out from under a running
  # tick. Point the pool root at the physical pool directory instead. (A
  # NON-symlink root given in a non-canonical spelling — a ``..`` segment or an
  # intermediate symlink component — is NOT refused; it is normalized to its
  # physical path below so find-output stays comparable to launchd's physical
  # ``working directory``.)
  log "${POOL_ROOT_VAR} is a symlink: ${RUNNERS_ROOT} — point it at the physical pool directory (refusing, healed nothing)"
  exit 2
fi
if [[ ! -r "$RUNNERS_ROOT" || ! -x "$RUNNERS_ROOT" ]]; then
  log "${POOL_ROOT_VAR} is not readable/traversable: ${RUNNERS_ROOT} — refusing (healed nothing)"
  exit 2
fi

# Normalize the pool root to its PHYSICAL canonical path so the ownership checks
# below compare like-for-like. ``find`` preserves whatever spelling the operator
# gave the pool root — a valid but non-canonical override such as
# ``/pool/../pool`` yields ``/pool/../pool/<runner>`` — while launchd reports each
# loaded job's PHYSICAL ``working directory`` (``/pool/<runner>``). Left
# un-normalized, the raw-string ownership compare would read a genuine loaded dead
# runner as a stale ``.service`` and leave it OFFLINE. Resolve ONCE here and derive
# every scanned path from the canonical root, so BOTH the working-directory and the
# program ownership checks use canonical find-derived paths. ``cd``+``pwd -P`` is
# bash-3.2 portable (no ``realpath``/``readlink -f`` dependency) and resolves ``..``
# plus any intermediate symlink components; a root that cannot be resolved fails
# loud rather than healing against an ambiguous root. (The symlink-FINAL root is
# already refused above; this only canonicalizes an accepted non-symlink root.)
canonical_root="$(cd "$RUNNERS_ROOT" 2>/dev/null && pwd -P)"
if [[ -z "$canonical_root" ]]; then
  log "${POOL_ROOT_VAR} could not be resolved to a physical path: ${RUNNERS_ROOT} — refusing (healed nothing)"
  exit 2
fi
RUNNERS_ROOT="$canonical_root"

# --- job-cancellation-loop detection ----------------------------------------
# A runner whose Listener is ALIVE is normally healthy, with one measured
# exception: it can spin forever on a cancellation request for a job whose
# Worker will not die (see the header). These knobs describe that signature.
CANCEL_LOOP_STATE_DIR="${HSTACK_RUNNER_SELF_HEAL_STATE_DIR:-$HOME/.local/var/runner-self-heal}"
# How much of the log tail to examine, and how many repeats of the SAME request
# inside it mean "loop" rather than "a cancellation is in progress". A normal
# cancel logs the request a handful of times; the observed loop wrote it tens of
# times per second.
CANCEL_LOOP_TAIL_LINES="${HSTACK_RUNNER_CANCEL_LOOP_TAIL_LINES:-200}"
CANCEL_LOOP_MIN_REPEATS="${HSTACK_RUNNER_CANCEL_LOOP_MIN_REPEATS:-50}"
# A stale log proves nothing: the runner may have finished long ago. Only a log
# still being written counts.
CANCEL_LOOP_MAX_LOG_AGE="${HSTACK_RUNNER_CANCEL_LOOP_MAX_LOG_AGE:-120}"
# How long the pre-kill re-confirmation waits for a FURTHER cancellation message
# for the same job to be appended AFTER THAT RE-CONFIRMATION BEGAN. A log that is
# merely fresh and unchanged is the shape of a runner that just recovered, and a
# log that merely GREW is the shape of one that recovered and went on logging
# ordinary lines, so the re-confirmation demands a new occurrence of the repeating
# message itself — and the observed loop wrote roughly 2 KB/s of exactly that
# message, so a live one re-appears within a fraction of a second while a finished
# one never re-appears.
CANCEL_LOOP_ADVANCE_WAIT="${HSTACK_RUNNER_CANCEL_LOOP_ADVANCE_WAIT:-5}"
# How long the termination waits for the stuck Worker to leave after SIGTERM
# before escalating to SIGKILL, and then how long it waits to CONFIRM the kill
# took. A Worker that is ignoring a cancellation request is unlikely to honour a
# SIGTERM either, so this is a courtesy budget rather than an expectation; the
# tick runs every few minutes, so spending it is free.
CANCEL_LOOP_TERM_WAIT="${HSTACK_RUNNER_CANCEL_LOOP_TERM_WAIT:-10}"
# Written over a two-tick observation record that could not be UNLINKED. Removing
# a record needs write permission on the state DIRECTORY while overwriting it
# needs permission only on the FILE, so a failed removal routinely leaves behind a
# record a later tick can still rewrite — and would then read as its own previous
# observation. Cancellation ids are hex-and-dash, so this token can never equal
# one, which is what makes an unremovable record unusable as evidence.
CANCEL_LOOP_CLEARED_SENTINEL="record-cleared-not-an-id"
# How many bytes of the runner basename the state filename keeps as a
# human-readable prefix. The identity is carried entirely by the digest that
# follows it, so this bound only has to leave room under the 255-byte filename
# component limit for the 29-byte ``-<16 digest chars>.cancel-loop`` suffix.
CANCEL_LOOP_KEY_PREFIX_MAX="${HSTACK_RUNNER_CANCEL_LOOP_KEY_PREFIX_MAX:-64}"

# Out-parameters for the probes below. All are called DIRECTLY, never inside a
# command substitution: a subshell would discard exactly the diagnostic the
# caller has to log. Same shape as ``_proc_alive``/``_PROC_ALIVE_ERR`` above.
_CANCEL_LOOP_GUID=""
_CANCEL_LOOP_ERR=""
# The size of the newest diag log at the moment the PRE-KILL RE-CONFIRMATION
# began. Everything past it was written after that instant, which is what makes
# it evidence the loop is still spinning RIGHT NOW rather than a re-reading of
# bytes the decision had already seen.
_CANCEL_LOOP_BASE_SIZE=""
_CANCEL_LOOP_LOG=""
_FILE_STAMP=""
_LOOP_TAIL_GUID=""
_CANCEL_LOOP_STATE_PATH=""

_file_stamp() {
  # ``<mtime>:<size>`` of $1. BSD (macOS) and GNU spell stat differently and this
  # script ships to both, so BOTH forms are attempted — but NEITHER error is
  # discarded. The previous ``2>/dev/null || 2>/dev/null`` pair threw both away
  # and left the caller saying only "cannot stat", which cannot tell a permission
  # fault from a filesystem failure from an unsupported invocation — precisely
  # the distinction an operator needs mid-incident. 0 = stamped, 2 = unstattable
  # with the reason (both forms quoted) in ``_CANCEL_LOOP_ERR``.
  local path="$1" bsd_err gnu_err out
  _FILE_STAMP=""
  _CANCEL_LOOP_ERR=""
  bsd_err="$(mktemp)"
  gnu_err="$(mktemp)"
  if out="$(stat -f '%m:%z' "$path" 2>"$bsd_err")"; then
    _FILE_STAMP="$out"
  elif out="$(stat -c '%Y:%s' "$path" 2>"$gnu_err")"; then
    _FILE_STAMP="$out"
  fi
  if [[ -z "$_FILE_STAMP" ]]; then
    _CANCEL_LOOP_ERR="cannot read the modification time and size of ${path}: the BSD form (stat -f) said [$(_clip_file_for_log "$bsd_err" 150)] and the GNU form (stat -c) said [$(_clip_file_for_log "$gnu_err" 150)]"
    rm -f "$bsd_err" "$gnu_err"
    return 2
  fi
  rm -f "$bsd_err" "$gnu_err"
}

_newest_diag_log() {
  # The newest ``_diag/Runner_*.log`` of runner dir $1, in ``_CANCEL_LOOP_LOG``.
  # 0 = found, 1 = observed and there is none, 2 = UNOBSERVABLE (reason in
  # ``_CANCEL_LOOP_ERR``).
  local dir="$1" diag sink listing newest
  local -a logs
  _CANCEL_LOOP_LOG=""
  _CANCEL_LOOP_ERR=""
  diag="$dir/_diag"
  # No ``_diag`` at all is a DEFINITE observation: nothing has ever run here.
  [[ -e "$diag" ]] || return 1
  if [[ ! -d "$diag" || ! -r "$diag" || ! -x "$diag" ]]; then
    _CANCEL_LOOP_ERR="${diag} is not a readable, traversable directory (permissions?)"
    return 2
  fi
  logs=( "$diag"/Runner_*.log )
  # An unexpanded glob means the runner has simply never written a diag log —
  # observed, and not looping.
  [[ -e "${logs[0]}" ]] || return 1
  sink="$(mktemp)"
  if ! listing="$(ls -t "${logs[@]}" 2>"$sink")"; then
    _CANCEL_LOOP_ERR="cannot list the diag logs in ${diag}: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  rm -f "$sink"
  newest="$(printf '%s\n' "$listing" | head -1)"
  if [[ -z "$newest" || ! -r "$newest" ]]; then
    _CANCEL_LOOP_ERR="the newest diag log in ${diag} is unreadable: ${newest:-<none>}"
    return 2
  fi
  _CANCEL_LOOP_LOG="$newest"
}

# The number of lines of $2 matching pattern $1, in ``_COUNT_MATCHES``.
#   0 = counted, 2 = the count could not be TAKEN (reason in
#   ``_COUNT_MATCHES_ERR``).
# ``grep -c`` exits 1 for a count of zero, which is an ANSWER and not a fault;
# every other non-zero status is grep failing to look. Reading the substitution
# without its status made both counts in this file answer "0 matches" for a
# grep that never counted anything, and 0 is the value that means recovered
# here — so a probe fault was reported as a healthy runner, the evidence was
# then forgotten, and the tick exited clean (round-5 review MEDIUM). This is
# the same three-answer discipline every other probe in this file already
# follows.
_COUNT_MATCHES=0
_COUNT_MATCHES_ERR=""
_count_matches() {
  local sink rc out
  _COUNT_MATCHES=0
  _COUNT_MATCHES_ERR=""
  sink="$(mktemp)"
  out="$(printf '%s\n' "$2" | grep -c "$1" 2>"$sink")"
  rc=$?
  _COUNT_MATCHES_ERR="$(_clip_file_for_log "$sink" 200)"
  rm -f "$sink"
  # A successful ``grep`` whose stderr could not be read is still a count this
  # script cannot vouch for, and 0 is the value that means RECOVERED here
  # (agent-review MEDIUM on #1858).
  if _clip_read_failed "$_COUNT_MATCHES_ERR"; then
    return 2
  fi
  case $rc in
    0|1) _COUNT_MATCHES="${out:-0}"; return 0 ;;
    *) return 2 ;;
  esac
}

_loop_guid_in_tail() {
  # The cancellation id repeated at least ``CANCEL_LOOP_MIN_REPEATS`` times in
  # the log tail $1, in ``_LOOP_TAIL_GUID``. 0 = a repeating id, 1 = none,
  # 2 = the repeats could not be counted (reason in ``_CANCEL_LOOP_ERR``).
  local tail_text="$1" guid count parse_rc
  _LOOP_TAIL_GUID=""
  # The parser is a PIPELINE, so it has a status, and the status is the
  # difference between "no cancellation id in this tail" and "the ids could not
  # be extracted". Reading only the value made both arrive as the empty string,
  # which this function reports as "not looping" — so a sed or tail fault was
  # answered as a healthy runner, the recorded observation was forgotten, and
  # the tick exited clean (round-6 review MEDIUM, the same shape as the two
  # counts below). ``set -o pipefail`` is in force, so this status is the
  # PIPELINE's.
  guid="$(printf '%s\n' "$tail_text" \
    | sed -n 's/.*Job cancellation request \([0-9a-fA-F-][0-9a-fA-F-]*\) received.*/\1/p' \
    | tail -1)"
  parse_rc=$?
  if [[ "$parse_rc" -ne 0 ]]; then
    _CANCEL_LOOP_ERR="cannot extract cancellation ids from the log tail (sed|tail rc=${parse_rc})"
    return 2
  fi
  [[ -n "$guid" ]] || return 1
  if ! _count_matches "Job cancellation request ${guid} received" "$tail_text"; then
    _CANCEL_LOOP_ERR="cannot count the repeats of cancellation request ${guid}: ${_COUNT_MATCHES_ERR:-<no stderr>}"
    return 2
  fi
  count="$_COUNT_MATCHES"
  (( count >= CANCEL_LOOP_MIN_REPEATS )) || return 1
  _LOOP_TAIL_GUID="$guid"
}

_cancellation_loop_guid() {
  # Three ANSWERS, never two, because "could not look" is not "nothing there":
  #   0 = this runner IS in a cancellation loop; the repeating guid is left in
  #       ``_CANCEL_LOOP_GUID`` and the log that carried it in ``_CANCEL_LOOP_LOG``.
  #   1 = observed, and it is NOT looping.
  #   2 = UNOBSERVABLE — the state could not be read at all; the reason is left
  #       in ``_CANCEL_LOOP_ERR`` for the caller to log.
  # An unreadable ``_diag`` used to be swallowed by ``2>/dev/null`` and answered
  # as "not looping": a permission fault was reported as a healthy runner, the
  # recorded observation was then forgotten, and the tick exited 0 hiding it.
  # Purely local: no API call, so this still works during exactly the
  # connectivity failures that cause the loop.
  local dir="$1"
  local rc mtime now sink tail_text
  _CANCEL_LOOP_GUID=""
  _newest_diag_log "$dir"
  rc=$?
  [[ "$rc" -eq 0 ]] || return "$rc"
  _file_stamp "$_CANCEL_LOOP_LOG" || return 2
  mtime="${_FILE_STAMP%%:*}"
  now="$(date +%s)"
  if [[ -z "$now" ]]; then
    # An empty ``now`` would make the freshness arithmetic below evaluate as 0
    # and answer "not looping" — the same hidden failure in a third place.
    _CANCEL_LOOP_ERR="cannot read the current time (date +%s produced nothing)"
    return 2
  fi
  # A stale log proves nothing: the runner may have finished long ago. That is a
  # genuine observation of "not looping", not an unobservable state.
  (( now - mtime > CANCEL_LOOP_MAX_LOG_AGE )) && return 1
  sink="$(mktemp)"
  if ! tail_text="$(tail -n "$CANCEL_LOOP_TAIL_LINES" "$_CANCEL_LOOP_LOG" 2>"$sink")"; then
    _CANCEL_LOOP_ERR="cannot read ${_CANCEL_LOOP_LOG}: $(_clip_file_for_log "$sink" 200)"
    rm -f "$sink"
    return 2
  fi
  rm -f "$sink"
  _loop_guid_in_tail "$tail_text"
  rc=$?
  # 2 propagates as 2: a count that could not be taken is UNOBSERVABLE, and
  # collapsing it into 1 here would restate it as "observed, not looping".
  [[ "$rc" -eq 0 ]] || return "$rc"
  _CANCEL_LOOP_GUID="$_LOOP_TAIL_GUID"
}
