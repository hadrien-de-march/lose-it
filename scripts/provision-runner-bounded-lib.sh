#!/usr/bin/env bash
# provision-runner-bounded-lib.sh -- a child this script waits for, with a
# deadline, and nothing of it left behind afterwards.
#
# SOURCED, never executed, by ``provision-runner-host-api.sh``, which is the
# first library that starts a bounded child (``gh``). It validates
# RUNNER_CONFIG_TIMEOUT and RUNNER_SVC_TIMEOUT at source time through
# ``require_whole_number``, so ``provision-runner-preflight-lib.sh`` must already
# be sourced -- the order the entrypoint uses. The lifecycle library calls the
# two ``config.sh`` wrappers; the service library calls ``svc_sh_bounded``.
#
# Split out for hstack#1894: ``config.sh remove --local`` and the configuring
# ``config.sh`` were run with NO bound at all. A test child whose ``config.sh``
# blocked on a FIFO was found alive 31 hours later, re-parented to launchd, and
# the real ``config.sh`` can block the same way on a network stall, a prompt or a
# half-open connection to the forge. A provisioning run that never returns holds
# its base dir and reports nothing, which is worse than one that fails.

# The deadline on ONE ``config.sh`` invocation. Generous on purpose: removal is
# local and returns in well under a second, and registration is one round trip
# to the forge that normally takes seconds, so this only ever fires on a call
# that has stopped making progress.
RUNNER_CONFIG_TIMEOUT="${RUNNER_CONFIG_TIMEOUT:-300}"
require_whole_number "$RUNNER_CONFIG_TIMEOUT" 1 "RUNNER_CONFIG_TIMEOUT" \
  "It bounds a single config.sh invocation. At 0 config.sh would be stopped before it could do anything, so every registration would report a timeout."

# The deadline on ONE ``svc.sh`` invocation (install, start, stop, status).
# hstack#2041: these ran with no bound after #1894 bounded config.sh, and they
# are the same class -- ``svc.sh`` drives ``launchctl``, and a launchd that stops
# answering blocks it the way a stalled forge blocks config.sh. Its own knob
# because it is a different wait: every subcommand is local and returns in about
# a second, so a bound sized for a forge round trip would hide a hang for five
# minutes per call, and the repair path makes up to four of them.
RUNNER_SVC_TIMEOUT="${RUNNER_SVC_TIMEOUT:-120}"
require_whole_number "$RUNNER_SVC_TIMEOUT" 1 "RUNNER_SVC_TIMEOUT" \
  "It bounds a single svc.sh invocation. At 0 svc.sh would be stopped before it could do anything, so every service start would report a timeout."

# ``$1`` and every process below it, one PID per line, from ONE ``ps`` snapshot.
#
# The whole tree, not the direct child: the real ``config.sh`` is a shell script
# that runs ``Runner.Listener`` as ITS child, so signalling only the PID this
# script started ends the shell and leaves the listener running, re-parented to
# launchd -- exactly the orphan hstack#1894 found. ``ps -A -o pid= -o ppid=`` is
# POSIX and ships on macOS, where ``setsid`` and ``timeout`` do not.
child_tree_of() {
  local found="$1" frontier="$1" next table pid ppid
  table="$(ps -A -o pid= -o ppid=)" \
    || { printf 'provision-runner: ps could not list processes, so only PID %s itself can be stopped; anything it started may survive it.\n' "$1" >&2; printf '%s\n' "$1"; return 0; }
  while [ -n "$frontier" ]; do
    next=""
    while read -r pid ppid; do
      case " ${frontier} " in *" ${ppid} "*) next="${next} ${pid}" ;; esac
    done <<EOF
${table}
EOF
    found="${found}${next}"
    frontier="${next# }"
  done
  # shellcheck disable=SC2086 # split into one PID per line, deliberately
  printf '%s\n' ${found}
}

# End a child that outlived its bound, with everything it started -- TERM, a
# bounded grace, then KILL -- and REAP it.
#
# A single TERM is a request: a process that traps or ignores it does not stop,
# and the ``wait`` after it would block forever (round-28 review of hstack#1727).
# SIGKILL cannot be trapped, so the escalation is what makes a bound a bound.
# The tree is read ONCE, before the first signal: a descendant whose parent then
# dies is re-parented to launchd and could no longer be found by walking down.
# ``wait`` last, so the direct child cannot outlive the run that abandoned it.
stop_child_tree() {
  local pid="$1" grace_seconds="$2" tree grace=0
  tree="$(child_tree_of "$pid")"
  # shellcheck disable=SC2086 # one PID per word, by construction above
  kill -TERM ${tree} 2>/dev/null || :
  while kill -0 "$pid" 2>/dev/null; do
    [ "$grace" -lt "$grace_seconds" ] || break
    sleep 1
    grace=$(( grace + 1 ))
  done
  # Unconditional: a descendant that ignored TERM outlives a direct child that
  # obeyed it, and that descendant is the orphan this function exists to end.
  # shellcheck disable=SC2086
  kill -KILL ${tree} 2>/dev/null || :
  wait "$pid" 2>/dev/null || :
}

# Run ``"$@"`` (a command or a shell function) in the background and wait at
# most as many seconds as the knob NAMED by ``$1`` holds (RUNNER_CONFIG_TIMEOUT,
# RUNNER_SVC_TIMEOUT). Returns its status, or 124 -- ``timeout(1)``'s convention
# -- after stopping the tree and SAYING which call stalled, for how long, where,
# and which knob sets the bound. The knob is passed by NAME so the refusal can
# tell the operator what to raise, and so no call site can inherit another
# call's bound by omission.
#
# The INT/TERM/HUP trap covers the other way a child is orphaned: this script
# killed by an operator or a supervisor while it waits. The entrypoint sets no
# trap on those signals, so resetting them to the default afterwards restores
# exactly what was there.
run_runner_script_bounded() {
  local knob="$1" what="$2" dir="$3" bound pid waited=0 rc=0
  bound="${!knob}"
  shift 3
  "$@" &
  pid=$!
  # shellcheck disable=SC2064 # $pid is fixed NOW, on purpose
  trap "stop_child_tree ${pid} ${GH_TERM_GRACE_SECONDS}; exit 130" INT
  # shellcheck disable=SC2064
  trap "stop_child_tree ${pid} ${GH_TERM_GRACE_SECONDS}; exit 143" TERM
  # shellcheck disable=SC2064
  trap "stop_child_tree ${pid} ${GH_TERM_GRACE_SECONDS}; exit 129" HUP
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge "$bound" ]; then
      stop_child_tree "$pid" "$GH_TERM_GRACE_SECONDS"
      trap - INT TERM HUP
      printf 'provision-runner: %s in %s did not return within %ss (%s) and was stopped, with every process it had started; expected it to finish, observed it still running after %ss. Nothing it started is left behind.\n' \
        "$what" "$dir" "$bound" "$knob" "$waited" >&2
      return 124
    fi
    sleep 1
    waited=$(( waited + 1 ))
  done
  trap - INT TERM HUP
  wait "$pid" || rc=$?
  return "$rc"
}

# The two ``config.sh`` invocations, each run through the bound above. Both
# ``exec`` so the PID being waited for IS config.sh, and both send config.sh's
# stdout to stderr: it is the one place config.sh explains a refusal (running as
# root, a spent token, a name policy), and on stdout it could be mistaken for
# this script's own output (review of hstack#1727). A background job's stdin is
# /dev/null, so a config.sh that prompts reads EOF instead of waiting forever.
_config_sh_remove_local() {
  cd "$1" || exit 1
  PATH="$RUNNER_PATH" exec ./config.sh remove --local >&2
}

# The token travels in the ENVIRONMENT, never argv: on macOS every user can read
# a process's argv while its environment is readable only by its owner and root
# (agent-review HIGH on hstack#1727). ``ACTIONS_RUNNER_INPUT_TOKEN`` is the
# runner's OWN mechanism. It is read from the CALLER's ``token`` local rather
# than passed as an argument so it never appears in an xtrace of this call.
# ``cd ... || exit 1``: a failed cd must not run ``./config.sh`` in the caller's
# directory with this runner's token.
# shellcheck disable=SC2154 # ``token`` is the caller's local, set by configure_and_start
_config_sh_configure() {
  local name="$2"
  cd "$1" || exit 1
  if [ -n "$LABELS" ]; then
    ACTIONS_RUNNER_INPUT_TOKEN="$token" PATH="$RUNNER_PATH" exec ./config.sh --unattended \
      --url "https://${GITHUB_HOST}/${REPO}" --name "$name" --labels "$LABELS" --work _work --replace >&2
  fi
  ACTIONS_RUNNER_INPUT_TOKEN="$token" PATH="$RUNNER_PATH" exec ./config.sh --unattended \
    --url "https://${GITHUB_HOST}/${REPO}" --name "$name" --work _work --replace >&2
}

config_sh_remove_local() {
  run_runner_script_bounded RUNNER_CONFIG_TIMEOUT "./config.sh remove --local" "$1" _config_sh_remove_local "$1"
}

config_sh_configure() {
  run_runner_script_bounded RUNNER_CONFIG_TIMEOUT "./config.sh --unattended (registering '$2')" "$1" \
    _config_sh_configure "$1" "$2"
}

# ``svc.sh <subcommand>`` in runner directory ``$1``, under RUNNER_SVC_TIMEOUT.
# Output is left to the CALLER's redirections, which the background child
# inherits: each call site captures or forwards svc.sh's streams differently,
# because svc.sh reports its verdicts on stdout. ``cd ... || exit 1``: a failed
# cd must not run whatever ``./svc.sh`` the caller's directory holds.
_svc_sh() {
  cd "$1" || exit 1
  PATH="$RUNNER_PATH" exec ./svc.sh "$2"
}

svc_sh_bounded() {
  run_runner_script_bounded RUNNER_SVC_TIMEOUT "./svc.sh $2" "$1" _svc_sh "$1" "$2"
}
