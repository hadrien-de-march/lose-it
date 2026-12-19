# shellcheck shell=bash
# runner-self-heal.sh, part 1 of 5 (bounds). Sourced by runner-self-heal.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

_utf8_safe_cap() {   # $1 = text, $2 = cap in BYTES (default 200)
  # Bound a diagnostic WITHOUT leaving half a character behind, in any locale.
  #
  # The cap is a BYTE bound, taken under a pinned ``LC_ALL=C`` so the indices
  # mean the same thing everywhere: ``${s:0:N}`` counts CHARACTERS only under a
  # UTF-8 ctype, and under ``LC_ALL=C`` -- or macOS bash with the locale
  # variables unset -- it silently counts bytes and cuts inside a character
  # (agent-review HIGH on #1858). Establishing a UTF-8 locale instead would put
  # the promise at the mercy of which locales the host has installed; a byte
  # bound plus the repair below needs none.
  #
  # The repair walks back over at most three continuation bytes (0x80-0xBF) to
  # the lead byte that owns them. The lead says how many bytes the character
  # takes; if the cut left fewer, the whole sequence is dropped, because half a
  # character is exactly what a strict reader refuses. Newlines are collapsed by
  # parameter expansion rather than ``tr``, which exits "Illegal byte sequence"
  # on an incomplete prefix and whose failure the next command hid.
  local LC_ALL=C
  local cap="${2:-200}" s="${1//$'\n'/ }" index value continuations=0 needed
  [[ "${#s}" -le "$cap" ]] || s="${s:0:${cap}}"
  for ((index = ${#s}; index > 0 && continuations < 4; index--)); do
    printf -v value '%d' "'${s:index-1:1}"
    # bash 3.2 -- macOS /bin/bash, which these scripts still run under -- reports
    # the byte as a SIGNED char, so 0x9d arrives as -99 and every test against
    # 128 was silently false there, in every locale.
    [[ "$value" -lt 0 ]] && value=$((value + 256))
    if [[ "$value" -ge 128 && "$value" -lt 192 ]]; then
      continuations=$((continuations + 1))
      continue
    fi
    needed=$(( value < 128 ? 1 : value < 224 ? 2 : value < 240 ? 3 : 4 ))
    [[ "$needed" -eq $((continuations + 1)) ]] || s="${s:0:index-1}"
    break
  done
  printf '%s' "$s"
}

_utf8_safe_cap_tail() {   # $1 = text, $2 = cap in BYTES (default 200)
  # The LAST $2 bytes, with a character the cut split dropped from the FRONT.
  #
  # For a CAUSE, not for captured output. A reader's message is "<path>: <reason>"
  # and the path can be longer than the whole cap on its own, so capping from the
  # front kept the path -- which the caller already prints beside the cause -- and
  # dropped the reason entirely, leaving an excerpt that says only THAT a read
  # failed (agent-review MEDIUM on #1858). The reason is at the end of every such
  # message, in every language, which is why the end is what is kept: nothing here
  # parses the text or matches a word in it.
  local LC_ALL=C
  local cap="${2:-200}" s="${1//$'\n'/ }" value
  if [[ "${#s}" -le "$cap" ]]; then
    printf '%s' "$s"
    return 0
  fi
  s="${s: -$cap}"
  # Drop leading CONTINUATION bytes: the cut can land inside a character, and the
  # incomplete prefix it leaves is what a strict-UTF-8 reader refuses. Same signed
  # -char correction as the head-capping helper, for the same bash 3.2 reason.
  while [[ -n "$s" ]]; do
    printf -v value '%d' "'${s:0:1}"
    [[ "$value" -lt 0 ]] && value=$((value + 256))
    [[ "$value" -ge 128 && "$value" -lt 192 ]] || break
    s="${s:1}"
  done
  printf '%s' "$s"
}

# How a failed capture read announces itself. A command substitution cannot hand
# a flag back to its caller -- the subshell takes any variable with it -- so the
# EXCERPT is the only channel, and this prefix is what a caller matches on. It is
# a constant precisely so the printf below and the predicate beside it cannot
# drift apart. A captured stderr that genuinely began with this text would be
# read as a failed read, which costs a fail-safe skip and never a silent heal.
_CLIP_READ_FAILED_PREFIX='(could not read the captured output at '

# THE RULE THIS PREDICATE EXISTS FOR, stated once, with NO exceptions: every
# probe that captures a diagnostic into a ``_*_ERR`` variable asks this before
# its caller reads its status. A probe whose own diagnostic could not be read
# cannot tell its failure modes apart, and one of them is always the mode that
# licenses healing.
#
# Three review rounds widened this rule one site at a time, and the third of
# them refuted the exception the second had written down: ``_signal_pid``
# captures only after ``kill`` refused, which looked like a failure path that
# needed no guard -- but its CALLER excuses that refusal when the process turns
# out to have exited anyway, and the excuse covered the read failure too. So the
# rule now names no exception, and ``tests/test_log_excerpt_clipping`` pins it
# as an EQUALITY over the file: every bare capture is guarded, none is not
# (agent-review MEDIUM on #1858, rounds 5, 6 and 7).
#
# A capture written INSIDE a ``log`` line is not in scope: it is a diagnostic
# about a failure already being reported, and has no status of its own.
_clip_read_failed() {   # $1 = an excerpt returned by _clip_file_for_log
  [[ "$1" == "${_CLIP_READ_FAILED_PREFIX}"* ]]
}

_clip_file_for_log() {   # $1 = file, $2 = cap in BYTES (default 200)
  # A capped one-line excerpt of a tool's stderr. The read is bounded by the cap
  # itself, so a huge stderr is never held whole, and ``head`` reads the file
  # directly, so nothing upstream can take SIGPIPE when it stops early.
  #
  # A failed read is REPORTED in the excerpt rather than returned as a status: a
  # non-zero status from a command substitution is the status of the assignment
  # that holds it, so returning one here would abort every caller under
  # ``set -e`` -- while the caller is, in every case, already reporting a failure
  # of its own.
  local cap="${2:-200}" text cause
  # ``2>&1`` is applied BEFORE the input redirection on purpose: redirections
  # take effect left to right and a failing one aborts the rest, so with the
  # opposite order the shell's own "No such file or directory" went to the real
  # stderr and the capture came back EMPTY -- measured in bash 3.2 and bash 5
  # alike. The commonest failure here is exactly that one.
  if ! text="$(head -c "$cap" 2>&1 <"$1")"; then
    cause="$(_utf8_safe_cap_tail "$text" "$cap")"
    # An excerpt that says only THAT a read failed cannot be acted on; the
    # reader's own message is the part that names which file, which permission,
    # or which I/O error (agent-review MEDIUM on #1858).
    [[ -n "$cause" ]] || cause='the reader reported no diagnostic'
    # LOGGED here, not merely returned. The excerpt reaches the caller's
    # variable, and on a SUCCESSFUL path -- a probe that matched, with only its
    # unread stderr broken -- that variable is never surfaced, so the failure
    # was invisible (agent-review MEDIUM on #1858). A flag variable cannot carry
    # it either: this function runs in a command substitution, so anything it
    # assigns dies with the subshell. ``log`` writes to stderr, which the
    # substitution does not capture, so the operator sees it either way.
    log "could not read the captured output at $1: $cause"
    printf '%s%s: %s)' "$_CLIP_READ_FAILED_PREFIX" "$1" "$cause"
    return 0
  fi
  _utf8_safe_cap "$text" "$cap"
}

log() {
  printf '%s runner-self-heal: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" >&2
}

# True iff a captured ``launchctl`` stderr NAMES the target SERVICE (or an
# equivalent already-not-loaded state) as the reason for its nonzero exit — as
# opposed to a DOMAIN-scope / bootstrap / permission failure that never reached the
# label. A bare ``could not find`` pattern also matched a DOMAIN error ("Could not
# find domain for gui/501"), so a transient domain-scope failure was wrongly read as
# service-absent and the loaded-but-dead runner behind it was SKIPPED without
# evaluation (hstack#1471, MEDIUM — the sibling of the install-side
# ``_launchctl_stderr_says_absent`` fix that was missed here). The service-absent
# message ALWAYS names the service ("Could not find service \"X\" …", or the legacy
# "not find service" / "no such service"); a domain error names only the domain. So
# require the word ``service`` — ``could not find[a-zA-Z ]*service`` matches "…
# service" and "… specified service" but NEVER "… domain" — plus the legacy
# no-such / not-loaded forms. A domain/permission/bootstrap error matches NONE of
# these, so it is NOT treated as absent (it is surfaced/logged, not silently
# skipped). Same regex shape as install-runner-self-heal-launchd.sh for consistency.
_launchctl_stderr_says_absent() {   # $1 = file holding launchctl stderr
  grep -qiE "could not find[a-zA-Z ]*service|not find service|no such (process|service|file)|not loaded" "$1"
}

# The pool root MUST be absolute: the ownership check compares the loaded job's
# ``working directory`` (always an absolute path) against each runner dir, and a
# relative override (a stray ``<PREFIX>_RUNNERS_ROOT=runners``) would resolve
# against launchd's cwd and either scan nothing or the wrong tree. Refuse it
# loudly rather than heal against an ambiguous root (matches the absolute-path
# guard style used by the ao/ci launchd installers).
if [[ "$RUNNERS_ROOT" != /* ]]; then
  log "${POOL_ROOT_VAR} must be an absolute path: got '${RUNNERS_ROOT}' — refusing (healed nothing)"
  exit 1
fi

# Escape a string for safe LITERAL use inside a pgrep extended-regex pattern. A
# runner path containing regex metacharacters (e.g. a pool named
# ``/tmp/runners[1]``) would otherwise silently fail to match its own live
# Listener/Worker and make a busy runner look idle — then get kickstarted while a
# job is running.
_ere_escape() {
  printf '%s' "$1" | sed 's/[][\.()*+?{}|^$]/\\&/g'
}

# Probe a process pattern. 0 = a match is alive, 1 = no match, 2 = probe ERROR
# (pgrep rc>1). Callers treat 2 as fail-safe (never heal on an unreliable probe).
# On a probe ERROR the pgrep stderr is captured into ``_PROC_ALIVE_ERR`` so the
# caller can surface the CAUSE (permission denied, pattern too long, …) in the
# log instead of a bare "probe failed" — an unexplained fail-safe skip is
# indistinguishable from a code bug during an incident.
_PROC_ALIVE_ERR=""
# The pids matching a pattern, in _PROC_PIDS, with _proc_alive's status
# contract. Identity, not existence: "a Worker is running" and "the Worker I
# decided about is running" are different claims, and the destructive path
# needs the second (review round 4 of hstack#1574).
_PROC_PIDS=""
_proc_pids() {
  local sink rc out
  _PROC_PIDS=""
  sink="$(mktemp)"
  out="$(pgrep -f "$1" 2>"$sink")"
  rc=$?
  _PROC_ALIVE_ERR="$(_clip_file_for_log "$sink" 200)"
  rm -f "$sink"
  # Same contract as _proc_alive, and for the same reason: this one also decides
  # WHICH pids the destructive path may terminate.
  if _clip_read_failed "$_PROC_ALIVE_ERR"; then
    return 2
  fi
  case $rc in
    0) _PROC_PIDS="$(printf '%s' "$out" | tr '\n' ' ')"; return 0 ;;
    1) return 1 ;;
    *) return 2 ;;
  esac
}

# --- process IDENTITY, and terminating exactly the process that was proved ---
# A pid does not name a process on its own: the kernel reuses pids, so "pid
# 4711" means "pid 4711 AS IT WAS WHEN WE LOOKED". The pair (pid, start instant)
# does name one, and that pair is what this script carries from the proof to the
# mutation -- which is the whole reason the cancellation-loop path can terminate
# a process at all without the check and the command meaning different things.
_PROC_START=""
_PROC_START_ERR=""
_proc_start() {
  # The start instant of pid $1, in ``_PROC_START``. Three answers, like every
  # other probe in this file: 0 = read it, 1 = there is no such process, 2 =
  # ``ps`` could not answer (reason in ``_PROC_START_ERR``).
  # ``LC_ALL=C TZ=UTC`` pins the rendering so the captured and the re-read
  # instant cannot differ merely because the locale or the UTC offset moved
  # between them, and ``tr -s`` squashes the column padding ``ps`` inserts for
  # single-digit days.
  local pid="$1" sink out rc
  _PROC_START=""
  _PROC_START_ERR=""
  sink="$(mktemp)"
  out="$(LC_ALL=C TZ=UTC ps -p "$pid" -o lstart= 2>"$sink")"
  rc=$?
  _PROC_START_ERR="$(_clip_file_for_log "$sink" 200)"
  rm -f "$sink"
  # BEFORE the status is read, and for the same reason as in ``_proc_alive``:
  # this probe's own diagnostic is what tells "there is no such process" from
  # "``ps`` could not look", so a diagnostic that could not be READ leaves both
  # unproven -- and one of them licenses skipping the kill and reporting the
  # runner recovered (agent-review MEDIUM on #1858).
  if _clip_read_failed "$_PROC_START_ERR"; then
    return 2
  fi
  if [[ "$rc" -ne 0 ]]; then
    # ``ps`` exits nonzero and says NOTHING for a pid that is not there, which
    # is an ANSWER. A nonzero exit that DID say something is a failure to look,
    # and must never be read as "the process is gone": that answer is what
    # licenses skipping the kill and reporting the runner recovered.
    [[ -z "$_PROC_START_ERR" ]] && return 1
    return 2
  fi
  # Normalised with parameter expansion, not a pipeline: a ``tr | sed`` stage
  # can fail after ``ps`` answered, and its empty output was then read as "no
  # such process" -- the answer that licenses reporting the runner recovered
  # (agent-review MEDIUM on #1574, hstack#1697). Builtins cannot fail here.
  local norm="$out"
  while [[ "$norm" == *"  "* ]]; do norm="${norm//  / }"; done
  norm="${norm# }"
  _PROC_START="${norm% }"
  if [[ -z "$_PROC_START" ]]; then
    # ``ps`` said 0 and printed no instant: that is not an answer about the
    # process, so it can never mean "gone".
    _PROC_START_ERR="ps -p ${pid} exited 0 but printed no start instant"
    return 2
  fi
}

_PROC_IDENTITY=""
_IDENTITY_ERR=""
_capture_proc_identity() {
  # One ``<pid> <start>`` line per pid in $1, in ``_PROC_IDENTITY``. 0 = every
  # pid stamped, 1 = one of them had already exited (the state being decided
  # about is gone), 2 = a start instant could not be read (``_IDENTITY_ERR``).
  local pid rc
  _PROC_IDENTITY=""
  _IDENTITY_ERR=""
  for pid in $1; do
    _proc_start "$pid"
    rc=$?
    if [[ "$rc" -eq 2 ]]; then
      _IDENTITY_ERR="cannot read the start instant of pid ${pid}: ${_PROC_START_ERR:-<no stderr>}"
      return 2
    fi
    [[ "$rc" -eq 0 ]] || return 1
    _PROC_IDENTITY="${_PROC_IDENTITY}${_PROC_IDENTITY:+$'\n'}${pid} ${_PROC_START}"
  done
  [[ -n "$_PROC_IDENTITY" ]] || return 1
}

_IDENTITY_LIVE=""
_IDENTITY_LIVE_PIDS=""
_verify_proc_identity() {
  # Re-read every ``<pid> <start>`` record in $1 and compare it with what that
  # pid is NOW. Called immediately before the signal, so a pid the kernel has
  # since handed to somebody else can never be signalled:
  #   0 = no record names a different process; those still running are left in
  #       ``_IDENTITY_LIVE`` / ``_IDENTITY_LIVE_PIDS`` (EMPTY means they have
  #       all exited, so there is nothing left to terminate);
  #   1 = a pid was RECYCLED -- reason in ``_IDENTITY_ERR``, signal nothing;
  #   2 = a start instant could not be re-read -- reason in ``_IDENTITY_ERR``.
  local line pid want rc
  _IDENTITY_LIVE=""
  _IDENTITY_LIVE_PIDS=""
  _IDENTITY_ERR=""
  while IFS= read -r line; do
    [[ -n "$line" ]] || continue
    pid="${line%% *}"
    want="${line#* }"
    _proc_start "$pid"
    rc=$?
    if [[ "$rc" -eq 2 ]]; then
      _IDENTITY_ERR="cannot re-read the start instant of pid ${pid}: ${_PROC_START_ERR:-<no stderr>}"
      return 2
    fi
    [[ "$rc" -eq 1 ]] && continue
    if [[ "$_PROC_START" != "$want" ]]; then
      _IDENTITY_ERR="pid ${pid} is NOT the process this tick proved stuck — it started at [${_PROC_START}] and the stuck Worker started at [${want}], so the pid was RECYCLED"
      return 1
    fi
    _IDENTITY_LIVE="${_IDENTITY_LIVE}${_IDENTITY_LIVE:+$'\n'}${line}"
    _IDENTITY_LIVE_PIDS="${_IDENTITY_LIVE_PIDS}${_IDENTITY_LIVE_PIDS:+ }${pid}"
  done <<<"$1"
  return 0
}

_SIGNAL_ERR=""
_signal_pid() {
  # ``kill $1 $2`` with its stderr CAPTURED. Three answers, like every other
  # probe here: 0 = delivered, 1 = refused with the cause in ``_SIGNAL_ERR``,
  # 2 = refused AND that cause could not be read.
  #
  # Two answers were not enough. A refusal is EXCUSED by the caller when the
  # process turns out to have exited between the identity check and the signal
  # -- a benign race, and healing nothing is the right outcome there -- and that
  # excuse covered the read failure along with it, so a tick that had detected
  # an I/O failure reported a healed runner (agent-review MEDIUM on #1858). The
  # two facts are separate and now have separate statuses.
  local sink
  _SIGNAL_ERR=""
  sink="$(mktemp)"
  if kill "$1" "$2" 2>"$sink"; then
    rm -f "$sink"
    return 0
  fi
  _SIGNAL_ERR="$(_clip_file_for_log "$sink" 200)"
  rm -f "$sink"
  if _clip_read_failed "$_SIGNAL_ERR"; then
    return 2
  fi
  return 1
}

_same_proc() {
  # 0 = pid $1 is still the process that started at $2, 1 = it is gone (or its
  # pid now names another process, which for "did OUR process leave" is the same
  # answer), 2 = could not look.
  local rc
  _proc_start "$1"
  rc=$?
  [[ "$rc" -eq 2 ]] && return 2
  [[ "$rc" -eq 0 ]] || return 1
  [[ "$_PROC_START" == "$2" ]]
}

_wait_for_exit() {
  # Poll up to $3 200ms ticks for pid $1 (started at $2) to leave.
  # 0 = gone, 1 = still there when the budget ran out, 2 = could not look.
  local waited=0 rc
  while (( waited < $3 )); do
    _same_proc "$1" "$2"
    rc=$?
    [[ "$rc" -eq 2 ]] && return 2
    [[ "$rc" -eq 1 ]] && return 0
    sleep 0.2
    waited=$((waited + 1))
  done
  return 1
}

_KILL_SURVIVORS=""
_KILL_ERR=""
_kill_failed() {
  # APPEND one termination failure to ``_KILL_ERR``. ``_terminate_stuck_worker``
  # keeps going past a failed pid, so an assignment here would keep only the
  # LAST pid's cause and hide every earlier one from the operator (agent-review
  # MEDIUM on #1574, hstack#1697).
  _KILL_ERR="${_KILL_ERR}${_KILL_ERR:+; }$1"
}
