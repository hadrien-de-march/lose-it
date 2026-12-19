#!/usr/bin/env bash
# provision-runner-host-api.sh -- what the SERVER says about a runner name.
#
# SOURCED, never executed, and sourced BEFORE the lifecycle library that calls
# it. Like its sibling it is deliberately not standalone: it reads REPO,
# RUNNER_PATH, RUNNER_STATE_ERR_FILE and RUNNER_STATE_STATUS_FILE from its
# caller and uses the caller's ``die``, ``note`` and ``require_whole_number``.
# That last one is called at SOURCE time, to validate GH_REQUEST_TIMEOUT before
# any request is made, so ``provision-runner-preflight-lib.sh`` must already be
# sourced -- which is the order the entrypoint uses and its comment explains.
#
# Split out when the lifecycle library reached the 400-line cap for the third
# time. The seam is the one that was already implicit: everything here ASKS
# GitHub and returns an answer, and nothing here touches a file or a service.

# ---------------------------------------------------------------------------
# Every request to GitHub, with a deadline on the REQUEST.
# ---------------------------------------------------------------------------
# ``confirm_online_to_github`` counts the pauses BETWEEN queries, so its bound
# described only the part of the wait this script controls. A ``gh`` that hangs
# -- a half-open socket, a proxy that accepts and never answers, a DNS lookup
# with no resolver -- is the part it does not, and one of those blocks
# provisioning forever while the promised refusal is never reached
# (round-27 review of hstack#1727).
#
# Enforced here rather than with ``timeout(1)``, which macOS does not ship: this
# template runs on the fleet's Macs, and requiring coreutils to bound a request
# would make the guard depend on the very host setup it exists to verify. The
# request runs in the background and is signalled if it outlives the bound, and
# the expiry status is 124 -- ``timeout``'s own convention, so a reader who
# knows one knows the other.
GH_REQUEST_TIMEOUT="${GH_REQUEST_TIMEOUT:-30}"
require_whole_number "$GH_REQUEST_TIMEOUT" 1 "GH_REQUEST_TIMEOUT" \
  "It bounds a single GitHub API request. At 0 the request would be signalled before it could answer, so every query would report a timeout."

# How long a timed-out child is given to exit on SIGTERM before SIGKILL.
GH_TERM_GRACE_SECONDS="${GH_TERM_GRACE_SECONDS:-5}"
require_whole_number "$GH_TERM_GRACE_SECONDS" 1 "GH_TERM_GRACE_SECONDS" \
  "It is how long a timed-out request is given to exit on SIGTERM before SIGKILL. At 0 the grace loop would never run and a well-behaved gh would be killed outright."

# The bounded-child mechanics -- TERM, a bounded grace, KILL, reap, over the
# whole process tree -- live in the bounded library, shared with the two
# ``config.sh`` invocations (hstack#1894). Sourced HERE, after the grace it is
# handed is validated, because this is the first library that starts a child.
# shellcheck source=./provision-runner-bounded-lib.sh
. "$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/provision-runner-bounded-lib.sh" || {
  printf '\nprovision-runner: cannot source provision-runner-bounded-lib.sh, the half that bounds every child this script waits for. Restore it with a sync; refusing to start a child that could never be stopped.\n' >&2
  exit 2
}

# End a request that outlived its bound. The grace exists so an ordinary ``gh``
# gets to flush and exit cleanly; only a process that ignores TERM reaches KILL.
_gh_stop() {
  stop_child_tree "$1" "$GH_TERM_GRACE_SECONDS"
}

# The smaller of two whole numbers. Named because ``min`` in shell is an
# open-coded ``[ ]`` test every time, and this one decides how long a caller
# waits: written inline it was read as an accumulator once already.
_lesser() {
  if [ "$1" -le "$2" ]; then
    printf '%s' "$1"
  else
    printf '%s' "$2"
  fi
}

# How long ONE request may take, given what is left of a caller's bound. The
# termination grace is part of what a TIMED-OUT request costs, so it leaves the
# budget BEFORE the cap rather than being spent on top of it: capping only the
# wait let _gh_stop add the whole GH_TERM_GRACE_SECONDS after it, so a caller
# bound of 1s took about six (agent-review MEDIUM on hstack#1727). Floored at 1,
# since a request handed zero seconds cannot answer -- so a bound shorter than
# the grace is still overrun by it, a property of the grace, named not hidden.
# Here rather than at the call site because the grace it subtracts is defined in
# this file, and a copy of this arithmetic beside a different constant is how
# the two drift apart.
_REQUEST_BUDGET_WARNED=0

# Answers in REQUEST_BUDGET, not stdout: via $( ) the warned flag died in a subshell (r52).
# shellcheck disable=SC2034 # read by confirm_online_to_github, in the service carrier
_request_budget() {
  local remaining="$1" budget
  # A deadline already past still leaves the request 1s, and the warning says 1.
  [ "$remaining" -ge 1 ] || remaining=1
  budget=$(( remaining - GH_TERM_GRACE_SECONDS ))
  # A bound SHORTER than the grace cannot be honoured: the floor keeps the
  # request runnable, and _gh_stop may then still spend the whole grace on top,
  # so RUNNER_ONLINE_TIMEOUT=1 with a 5s grace really takes about six. That is a
  # property of the grace, not of this arithmetic -- but it was only stated in a
  # comment, so the run claimed a bound it could not keep (agent-review MEDIUM
  # on hstack#1727 round 33). It is now SAID, once, where an operator reading
  # the log can see which number is real.
  if [ "$budget" -lt 1 ]; then
    budget=1
    # `${x:-0}`: under `set -u` an unset counter would ABORT inside the helper
    # that exists to WARN. The file sets it at source time.
    if [ "${_REQUEST_BUDGET_WARNED:-0}" -eq 0 ]; then
      _REQUEST_BUDGET_WARNED=1
      printf 'provision-runner: RUNNER_ONLINE_TIMEOUT leaves %ss, which is under the %ss termination grace, so a timed-out request can overrun the bound by up to that grace. Raise RUNNER_ONLINE_TIMEOUT above GH_TERM_GRACE_SECONDS for the bound to be exact.\n' \
        "$remaining" "$GH_TERM_GRACE_SECONDS" >&2
    fi
  fi
  REQUEST_BUDGET="$(_lesser "$GH_REQUEST_TIMEOUT" "$budget")"
}

_gh_bounded() {
  local out="$1" err="$2"
  shift 2
  PATH="$RUNNER_PATH" gh "$@" > "$out" 2> "$err" &
  _gh_wait_bounded "$!" "$err"
}

# The bounded wait on its own, so the registration-token producer bounds itself.
_gh_wait_bounded() {
  local pid="$1" err="$2" waited=0 rc=0
  # ``kill -0`` writes "No such process" once the child is gone, and here that
  # text IS the answer rather than a cause worth keeping -- the one discarded
  # stream in this file, discarded into a loop condition and not over a failure.
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge "$GH_REQUEST_TIMEOUT" ]; then
      _gh_stop "$pid"
      printf 'the request did not answer within %ss and was stopped; the bound is GH_REQUEST_TIMEOUT\n' \
        "$GH_REQUEST_TIMEOUT" >> "$err"
      return 124
    fi
    sleep 1
    waited=$(( waited + 1 ))
  done
  wait "$pid" || rc=$?
  return "$rc"
}

# ---------------------------------------------------------------------------
# Runner inventory. "Already provisioned" is a success, not a no-op to hide.
# ---------------------------------------------------------------------------
# Five answers, and "I could not tell" is one of them. A failed API call must
# never read as "not busy": that reading is the one under which this script
# stops a listener serving somebody's job, and the job is recorded as a FAILURE
# on their pull request head.
#
# gh's stderr is KEPT. "unknown" otherwise collapses a 404, a rate limit and an
# expired login into one word, and the operator is the one who has to tell them
# apart. It lands in a file rather than a variable because every caller reads
# this through a command substitution, and a subshell cannot hand one back.
#
# ``--paginate`` is load-bearing. The REST default is 30 runners per page and
# this fleet's host already registers 19 listeners; past 30, a page-2 runner
# reads as UNREGISTERED -- the one answer that lets ``--replace`` claim a name
# out from under a live job.
#
# ``.status`` is read alongside ``.busy``: a runner whose ``config.sh`` succeeded
# but whose service never started is REGISTERED, not busy, and permanently
# offline. Reading only ``.busy`` calls that "idle", so a re-run reports
# "already provisioned" and starts nothing -- a runner reported healthy that can
# never take a job, which is this file's header failure in other clothes.
# The reply to one state query, or a non-zero status meaning "not established".
#
# Split from ``runner_state`` when bounding the request put that function over
# the 30-executable-line cap, along the seam that was already there: this half
# ASKS and reads, the half below CLASSIFIES. The answer travels in a global
# because ``_gh_bounded`` backgrounds the request into a file, and because
# ``die`` inside a command substitution would exit only that subshell.
RUNNER_STATE_REPLY=""
_runner_state_reply() {
  local name="$1" body="" rc=0 read_rc=0
  RUNNER_STATE_REPLY=""
  body="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-body.XXXXXX")" \
    || die "could not create a temp file in ${TMPDIR:-/tmp} to hold the runner-state response."
  set +e
  _gh_bounded "$body" "$RUNNER_STATE_ERR_FILE" api --hostname "$GITHUB_HOST" --paginate "repos/${REPO}/actions/runners" \
    --jq ".runners[] | select(.name == \"${name}\") | \"\(.busy) \(.status)\""
  rc=$?
  # The READ carries its own status, and losing it would be the round-17 defect
  # in a new place: errexit is suspended here, so a ``cat`` that failed would
  # leave the reply EMPTY, and empty is classified below as ``unregistered`` --
  # the one answer that lets ``--replace`` claim a name out from under a live
  # job. A response this run could not read is not a response.
  RUNNER_STATE_REPLY="$(cat "$body")" || read_rc=$?
  set -e
  [ "$read_rc" -eq 0 ] \
    || printf 'the response this run received could not be read back from %s (cat exited %s)\n' \
      "$body" "$read_rc" >> "$RUNNER_STATE_ERR_FILE"
  rm -f "$body"
  [ "$rc" -eq 0 ] && [ "$read_rc" -eq 0 ]
}

# The state word for runner $1 from its reply line $2, recording the online
# bit (or the unexpected reply) beside it. Split out of runner_state.
_runner_state_word() {
  local name="$1" out="$2"
  case "$out" in
    "") echo "unregistered" ;;
    "true online" | "true offline")
      printf '%s' "${out#* }" > "$RUNNER_STATE_STATUS_FILE"
      echo "busy"
      ;;
    "false online") printf 'online' > "$RUNNER_STATE_STATUS_FILE"; echo "idle" ;;
    "false offline") printf 'offline' > "$RUNNER_STATE_STATUS_FILE"; echo "offline" ;;
    *)
      # The OBSERVED value is recorded where ``runner_state_why`` reads, because
      # the callers diagnose every ``unknown`` as a failed API call and can
      # otherwise print only ``<no stderr>`` -- which names neither the parse
      # failure nor the response that caused it (round-11 review of
      # hstack#1727).
      printf 'the API call SUCCEEDED but its answer for %s was %s, which is none of the four states the API can legitimately produce\n' \
        "$name" "$(printf '%s' "$out" | sed 's/[^[:print:]]/?/g')" > "$RUNNER_STATE_ERR_FILE"
      echo "unknown"
      ;;
  esac
}

runner_state() {
  local name="$1" out
  : > "$RUNNER_STATE_ERR_FILE"
  # Cleared per call, like the stderr file beside it: a status left over from an
  # earlier query would be read as this one answer, which is how a stale
  # ``online`` becomes confirmation for a runner nobody asked about.
  : > "$RUNNER_STATE_STATUS_FILE"
  if ! _runner_state_reply "$name"; then
    echo "unknown"
    return 0
  fi
  out="$RUNNER_STATE_REPLY"
  # One line per matching runner; names are unique, so take the first.
  # Native expansion, not ``| head -1``: this runs with errexit suspended, and a
  # head that failed would blank ``out``, which the case below reads as
  # "unregistered" -- the one answer that lets --replace claim a name out from
  # under a live job (round-17 review of hstack#1727).
  out="${out%%$'\n'*}"
  # EXACT matches only. Prefix patterns turned any successful-but-odd response
  # into a confident answer: ``null online`` read as idle and let ``--replace``
  # proceed on a busy state that was never established. The four combinations
  # the API can legitimately produce are enumerated, and everything else is
  # ``unknown`` -- which the callers already refuse.
  # The BUSY bit and the ONLINE bit are two different facts, and collapsing them
  # cost the one caller that asks the second question. ``busy`` answers "is a
  # job assigned to this name", which is what every caller that REFUSES needs,
  # and both ``true online`` and ``true offline`` are yes there. But
  # ``confirm_online_to_github`` asks "can the server dispatch to it", and ``true
  # offline`` is a listener that accepted a job and then DIED -- reading that as
  # proof of an online runner cleared the pending-restart marker and reported
  # success for a runner that is gone (round-25 review of hstack#1727).
  #
  # So the status bit is KEPT rather than folded into the answer, in a file for
  # the same reason gh stderr is: every caller reads this function through a
  # command substitution, and a subshell cannot hand a variable back. The word
  # this function RETURNS is unchanged, deliberately -- four callers already read
  # that vocabulary to refuse, and renaming it would have needed each of them
  # edited to keep refusing, where a missed one refuses nothing.
  _runner_state_word "$name" "$out"
}

# Why the most recent runner_state call answered "unknown", verbatim from gh.
runner_state_why() {
  local why=""
  [ ! -f "$RUNNER_STATE_ERR_FILE" ] || why="$(tr '\n' ' ' < "$RUNNER_STATE_ERR_FILE" | sed 's/[[:space:]]*$//')"
  printf '%s' "${why:-<no stderr>}"
}

# What the server said about the LISTENER at the most recent ``runner_state``
# call -- ``online``, ``offline``, or EMPTY when that call established neither
# (an unregistered name, a failed API call, an unparseable answer).
#
# ``RUNNER_STATE_STATUS_FILE`` is mktemp'd by the caller beside the stderr file
# and removed by the same EXIT trap, so it is this run's own path in the same
# sense: nothing an operator could have pre-aimed at another file, and nothing
# left behind. Deriving it from the stderr file's name would have saved a line
# and made that claim by inference instead of by construction.
#
# A caller that needs the runner to be REACHABLE must read this rather than
# infer it from the busy answer; ``runner_state`` explains why the two facts
# cannot be one word. Empty is not ``offline``: it means unestablished, and the
# only caller treats it as such.
runner_state_status() {
  local status=""
  [ ! -f "$RUNNER_STATE_STATUS_FILE" ] || status="$(tr -d '[:space:]' < "$RUNNER_STATE_STATUS_FILE")"
  printf '%s' "$status"
}

# A name this host has not configured may still be somebody else's runner.
#
# ``refresh_existing`` asks the busy question, so the refusal looked complete --
# but it only ever ran when a local ``.runner`` file already existed. On the
# path that matters most, a FRESH host, nothing asked, and ``config.sh
# --replace`` would claim the name wherever it was registered: exactly the
# invisible red check on somebody else's pull request that the whole script
# exists to prevent. The question is asked before the tarball is fetched, so a
# refusal costs nothing and leaves nothing behind.
name_is_free_to_claim() {
  local name="$1" state
  state="$(runner_state "$name")"
  case "$state" in
    busy)
      die "the runner name '${name}' is already registered on ${REPO} and is BUSY serving a job. Registering it here passes --replace, which would take the name over and record that job as a failure on somebody's pull request head. Use a different --name-prefix, or re-run when it is idle."
      ;;
    unknown)
      die "could not establish whether the runner name '${name}' is already registered on ${REPO} -- the GitHub API call failed. gh said: $(runner_state_why). Refusing to claim a name whose state is unknown, because --replace takes over whatever holds it. Fix gh authentication for ${REPO} and re-run."
      ;;
    idle | offline)
      # Offline counts. A name registered to a listener that is merely not
      # running is still SOMEBODY'S name, and --replace takes it just as
      # completely as it would an idle one -- leaving that host with a runner
      # directory whose registration has silently moved here.
      note "  NOTE: '${name}' is already registered on ${REPO} (${state}); --replace will take that registration over. If another host owns this name, stop now and choose a different --name-prefix."
      ;;
  esac
}


# ---------------------------------------------------------------------------
# The registration token, and the shell tracing around it.
# ---------------------------------------------------------------------------
# ``set -x`` prints every expansion this shell performs, and that INCLUDES the
# assignment of a command substitution's result. So a run under ``bash -x``, or
# one that inherited xtrace through ``SHELLOPTS`` or ``BASH_XTRACEFD``, printed
# ``+ token=<the registration token>`` to stderr -- where it persists in
# whatever captured that stream, and where it is enough for anyone reading that
# log to register a runner of their own against the repository (agent-review
# HIGH on hstack#1727).
#
# The state is REMEMBERED and put back, never cleared unconditionally: an
# operator who asked for a trace gets the rest of their trace, exactly as the
# EXIT-trap discipline elsewhere in the fleet restores what it found. It is read
# from ``$-`` rather than from a flag this file sets, so a caller that turned
# tracing on between two guarded regions is still described correctly.
_trace_state() {
  case "$-" in
    *x*) printf 'on' ;;
    *) printf 'off' ;;
  esac
}

_restore_trace() {
  [ "$1" = "on" ] || return 0
  set -x
}

# The status line the token producer writes after gh's output, read with the
# same bound: bash 3.2 cannot ``wait`` on a process substitution, and a file
# would put the token on disk. Only ``__rc=0`` is success.
_token_producer_succeeded() {
  local line=""
  while read -r -t "$GH_REQUEST_TIMEOUT" line <&3; do
    case "$line" in __rc=*) [ "${line#__rc=}" = "0" ]; return ;; esac
  done
  return 1
}

# Fetched, used once, unset: never echoed, written or logged. gh's own stderr
# IS surfaced on failure, so a 404, a rate limit and an expired login stay
# distinguishable. It lives here because it ASKS GITHUB, this file's seam
# (round-16 review of hstack#1727).
fetch_registration_token() {
  local err_file="$1" token rc=0 trace
  # BOTH this function and its caller guard: an assignment is traced in the
  # shell that PERFORMS it, and this body runs in a command-substitution
  # subshell while the caller's ``token=$(...)`` is traced in the caller.
  trace="$(_trace_state)"
  set +x
  # ``--hostname``: otherwise gh talks to github.com whatever ``--github-host``
  # said, and a token minted elsewhere registers a runner that never appears.
  # BOUNDED WITHOUT A FILE: ``_gh_bounded`` captures into a temp file, which
  # would put the token on disk (round 16). A process substitution is a
  # DESCRIPTOR, ``read -t`` bounds the wait without ``timeout(1)`` (bash 3.2.57),
  # and the producer bounds ITSELF through ``_gh_wait_bounded``, since closing
  # fd 3 does not stop gh (round 33). gh's stderr goes to ``err_file``. bash 3.2
  # returns 1 from ``read -t`` for a timeout AND an EOF, so the clock decides
  # which one to report rather than replacing the cause gh wrote.
  local token_fd_rc=0 token_started=0
  token_started="$SECONDS"
  exec 3< <(PATH="$RUNNER_PATH" gh api --hostname "$GITHUB_HOST" -X POST "repos/${REPO}/actions/runners/registration-token" --jq .token 2>"$err_file" & _gh_wait_bounded "$!" "$err_file"; printf '\n__rc=%s\n' "$?")
  read -r -t "$GH_REQUEST_TIMEOUT" token <&3 || token_fd_rc=$?
  # A gh that printed something and then FAILED returned that text as the token
  # (agent-review MEDIUM on hstack#1727): its status is in the producer trailer.
  [ -z "$token" ] || _token_producer_succeeded \
    || { printf 'the registration-token request printed output but did not succeed\n' >> "$err_file"; token=""; }
  exec 3<&-
  # A non-zero `read` with a NON-EMPTY token is EOF without a newline, which
  # bash still assigns: the emptiness decides, not the status.
  if [ "$token_fd_rc" -ne 0 ] && [ -z "$token" ]; then
    if [ $(( SECONDS - token_started )) -ge "$GH_REQUEST_TIMEOUT" ]; then
      printf 'the registration-token request did not answer within %ss and was abandoned; the bound is GH_REQUEST_TIMEOUT\n' \
        "$GH_REQUEST_TIMEOUT" >> "$err_file"
    fi
    rc=1
  fi
  if [ "$rc" -ne 0 ] || [ -z "$token" ]; then
    unset token
    _restore_trace "$trace"
    return 1
  fi
  printf '%s' "$token"
  unset token
  _restore_trace "$trace"
}
