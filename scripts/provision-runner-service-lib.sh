#!/bin/bash
# The SERVICE half of the runner provisioner: starting, restarting and proving
# that a launchd listener actually came up.
#
# Split out of ``provision-runner-host-lib.sh`` to keep each file under the
# 400-line cap, and along the seam that was already there: everything here
# drives ``svc.sh`` and nothing here talks to the GitHub API or writes a
# runner's configuration. Sourced, not executed -- it defines functions and
# relies on the caller for ``die``, ``note``, ``RUNNER_PATH``, ``RESTART_MARKER``,
# ``runner_state`` and ``runner_state_why``.

# A listener that is already running exported its PATH at start, so a rewritten
# ``.path`` reaches it only across a restart. Skipping this would leave the
# script advertising a repair it did not perform -- the precise failure it
# exists to prevent, one level up.
#
# The busy check is repeated immediately before stopping rather than relying on
# the one the caller already did: between the two, a listener can pick up a job,
# and stopping it then records that job as a failure on somebody's pull request.
# The window cannot be closed entirely from outside the runner, so it is made as
# small as the check allows and the residual is stated here rather than hidden.
restart_runner_service() {
  local name="$1" dir="$2" state
  state="$(runner_state "$name")"
  if [ "$state" = "unknown" ]; then
    die "could not establish whether runner '${name}' is busy before restarting its service -- the GitHub API call failed. gh said: $(runner_state_why). Its refreshed PATH is on disk but NOT in effect; fix gh authentication for ${REPO} and re-run. Nothing was stopped."
  fi
  # ONLY idle. ``unregistered`` was allowed through on the reading that there was
  # no live job to disturb, but it means the credentials on disk match nothing on
  # the server: the restart then SUCCEEDS, the marker is cleared, and a host that
  # can accept no job is reported healthy -- this script's own phantom, reached
  # through its repair path.
  if [ "$state" != "idle" ]; then
    die "runner '${name}' is ${state}, not idle, so its service was not restarted and its refreshed PATH is on disk but NOT in effect. Nothing was stopped. Re-run: if it is now unregistered, the re-registration path will rebuild it."
  fi
  # The START half goes through ``service_start_reports_started`` for the same
  # reason the offline path does: ``svc.sh start`` prints ``Stopped`` and exits
  # 0 when launchd loaded the job and its process died. Reading the status alone
  # here cleared the restart marker and reported a listener that is not running
  # as restarted -- the identical defect, on the identical tool, one function
  # away (round-11 review of hstack#1727).
  # ``>&2``, not ``>/dev/null``: svc.sh explains a refused stop on its stdout,
  # and the die below names the operation without the reason (round-12 review of
  # hstack#1727).
  svc_sh_bounded "$dir" stop >&2 \
    || die "could not STOP the service for ${name} after refreshing its PATH (its own output is above). The file is updated but the running listener still has the old one; restart it by hand before trusting this host."
  local restart_rc=0
  service_start_reports_started "$dir" || restart_rc=$?
  [ "$restart_rc" -eq 0 ] \
    || die "could not restart the service for ${name} after refreshing its PATH (rc ${restart_rc}${SERVICE_START_ERR:+: ${SERVICE_START_ERR}}${SERVICE_START_OUT:+; it reported: ${SERVICE_START_OUT}}). It is now STOPPED and its refreshed PATH is on disk but not in effect; start it by hand before trusting this host."
  confirm_online_to_github "$name"
  rm -f "${dir}/${RESTART_MARKER}"
  note "  restarted its service so the refreshed PATH is actually in effect"
}

# Did the listener actually COME UP? ``svc.sh start`` is not evidence on its
# own, and this is measured against the runner this fleet actually runs rather
# than assumed:
#
#   function start() { launchctl load -w "${PLIST_PATH}" || failed ...; status; }
#   function status() { ... if [ ! -z "$status_out" ]; then echo Started: ...
#                           else echo Stopped ... fi }
#
# ``failed`` exits 1, so a load that FAILS is caught by the status. But a load
# that SUCCEEDS while the process immediately dies prints ``Stopped`` and
# returns 0 -- and reading that as started is what clears the pending-restart
# marker and reports a runner that is offline as running (review of
# hstack#1727).
#
# So the check is svc.sh's OWN verdict, read from its stdout, which the caller
# was discarding. Anything that is not ``Started:`` is not started, including
# output this function does not recognise: a version whose wording changed is
# a version whose status this cannot read, and that is a refusal rather than a
# guess.
SERVICE_START_OUT=""
SERVICE_START_ERR=""
SERVICE_START_PID=""
SERVICE_CAPTURE=""

# Read one capture file, or refuse -- with the path and the reason.
#
# ``SERVICE_START_OUT="$(cat "$out_file")"`` discarded ``cat``'s status, and so
# did the stderr read beside it. Every caller invokes
# ``service_start_reports_started`` on the left of an OR-list, which suspends
# ``errexit`` for the whole of its body, so a capture file that could not be
# read simply became an EMPTY string -- and empty output is not ``Started:``.
# An unreadable capture was therefore indistinguishable from a listener that
# did not come up: the caller installed a service that was probably already
# running, or lost the one diagnostic naming why it had not (round-16 review of
# hstack#1727).
#
# Hands the text back through a global rather than returning it, because ``die``
# inside a command substitution exits only that subshell -- the trap this file's
# siblings document. The capture file is deliberately NOT removed on the refusal
# path: it is the evidence, and the message says where it is.
_read_service_capture_or_die() {
  local file="$1" what="$2" rc=0
  SERVICE_CAPTURE=""
  SERVICE_CAPTURE="$(cat "$file")" || rc=$?
  [ "$rc" -eq 0 ] \
    || die "could not read the ${what} svc.sh wrote to ${file} (cat exited ${rc}); refusing to decide whether the listener started from output this run could not read. The file is left in place."
}

service_start_reports_started() {
  local dir="$1" out_file="" err_file="" rc=0
  SERVICE_START_OUT=""
  SERVICE_START_ERR=""
  SERVICE_START_PID=""
  # A capture file we cannot create is OUR failure, not the service's. Returning
  # 1 made it indistinguishable from "the listener did not come up", so the
  # caller went on to INSTALL a service that was probably running (round-12
  # review of hstack#1727). Fatal in place, naming what could not be created.
  out_file="$(mktemp "${TMPDIR:-/tmp}/hstack-svc-out.XXXXXX")" \
    || die "could not create a temp file to capture svc.sh output in ${TMPDIR:-/tmp}. Refusing to guess whether the listener started."
  err_file="$(mktemp "${TMPDIR:-/tmp}/hstack-svc-err.XXXXXX")" \
    || { rm -f "$out_file"; die "could not create a temp file to capture svc.sh errors in ${TMPDIR:-/tmp}. Refusing to guess whether the listener started."; }
  svc_sh_bounded "$dir" start >"$out_file" 2>"$err_file" || rc=$?
  _read_service_capture_or_die "$out_file" "standard output"
  SERVICE_START_OUT="$SERVICE_CAPTURE"
  _read_service_capture_or_die "$err_file" "standard error"
  SERVICE_START_ERR="$SERVICE_CAPTURE"
  rm -f "$out_file" "$err_file"
  # A HUNG start is fatal, never handed to a repair: stopping or installing a
  # service whose launchd is not answering only queues more hung calls.
  [ "$rc" -ne 124 ] || die "${SERVICE_START_ERR} Refusing to repair or report a runner service whose start hung."
  [ "$rc" -eq 0 ] || return "$rc"
  _service_start_confirmed
}

# The PID launchd reports for the started job, or the placeholder it prints
# instead. The first non-empty line AFTER the ``Started:`` heading is the
# launchctl row; its first field is the PID, or ``-`` when nothing is running.
service_start_pid() {
  printf '%s\n' "$1" | /usr/bin/awk 'started && NF { print $1; exit } /^Started:/ { started = 1 }'
}


# The SERVER's answer, not launchd's. Everything above establishes that this
# host started a process and that launchd kept it; none of it establishes that
# the listener reached GitHub, and GitHub is the only party whose opinion
# decides whether a job is ever dispatched. The gap is not hypothetical: on
# 2026-08-23 two runners on a second host were configured, reported a PID,
# showed ``online``, and failed every job they accepted -- the tell was
# invisible from the launchd side, which is where this function looks instead
# (round-17 review of hstack#1727).
#
# Polled, because registration is not instant: the listener opens its long poll
# to the broker after launchd returns, so the first query legitimately answers
# ``offline``. A deadline bounds it, and expiry is a REFUSAL naming the last
# observed state -- never a shrug that lets provisioning report success over a
# runner the server cannot reach.
RUNNER_ONLINE_TIMEOUT="${RUNNER_ONLINE_TIMEOUT:-90}"
RUNNER_ONLINE_POLL_SECONDS="${RUNNER_ONLINE_POLL_SECONDS:-3}"
# Both are VALIDATED, because the loop below advances its own clock by the poll
# interval: at zero, ``waited`` never increases and the deadline is never
# reached, so the one thing this confirmation promises -- that it is bounded --
# is exactly what a zero would remove, turning a refusal into an infinite API
# poll (round-18 review of hstack#1727). A timeout of 0 is legitimate and means
# "ask once"; a poll interval of 0 is not.
#
# ``| 0)`` was how that rejection used to be spelled, and it let ``00`` through
# to become the very loop it was written to prevent: the sleep returns at once
# and ``$(( waited + 00 ))`` is still zero. The shared rule refuses the whole
# family instead of the one member that was noticed -- see
# ``is_plain_whole_number`` for why a leading zero is never safe here
# (round-23 review of hstack#1727).
require_whole_number "$RUNNER_ONLINE_TIMEOUT" 0 "RUNNER_ONLINE_TIMEOUT" \
  "It bounds how long provisioning waits for the server to report the runner; 0 means ask once."
require_whole_number "$RUNNER_ONLINE_POLL_SECONDS" 1 "RUNNER_ONLINE_POLL_SECONDS" \
  "The online check advances its deadline by this interval, so a value that is not a positive whole number of seconds polls the API forever instead of bounding the wait."

# The refusal when runner $1 never read online within the bound ($2 its last
# state word, $3 its listener bit). Split out of confirm_online_to_github.
_report_online_timeout() {
  local name="$1" state="$2" status="$3" elapsed=0
  # REPORTED, not assumed to equal the bound: the last request may have been
  # in flight when the deadline passed, so what the operator needs to see is how
  # long this actually waited.
  elapsed="$SECONDS"
  case "$state" in
    unknown)
      die "runner '${name}' started here, but this run could not ask ${REPO} whether the server sees it -- the API call failed. gh said: $(runner_state_why). Refusing to report a provisioned runner whose reachability was never established."
      ;;
  esac
  # The listener bit is NAMED, not left to be inferred from the state word.
  # ``busy`` at expiry is the interesting case precisely because it does not say
  # on its own whether the runner is reachable, and an operator reading this
  # refusal is the one who has to tell "it took a job and died" from "it is
  # still coming up".
  die "runner '${name}' started on this host -- launchd reports a live process -- but ${REPO} still says '${state}'${status:+ (its listener is ${status})} after ${elapsed}s (the bound is ${RUNNER_ONLINE_TIMEOUT}s). A listener that never reaches the server accepts no job, and reporting success here is exactly the failure this script exists to prevent: check that this host can reach ${GITHUB_HOST}, then re-run."
}

confirm_online_to_github() {
  local name="$1" state="" status="" step=0 remaining=0
  # ONE CLOCK, not a sum of the parts. Three rounds patched this bound by adding
  # another component to an accumulator: the sleep could overshoot it (round 25),
  # the request was not bounded at all (round 27), and the request's DURATION was
  # never counted (round 29) -- with a 90s timeout, a 3s poll and 29s requests
  # the confirmation ran for about seventeen minutes and then reported failing
  # "after 90s". A component sum is only ever as right as its list of components,
  # and that list had been wrong three times.
  #
  # ``SECONDS`` is the wall clock this function actually promises, so a slow
  # request, a slow sleep, and anything added here later are all already in it.
  # Assigned rather than read from a baseline because bash resets it on
  # assignment; nothing else in this provisioner reads it.
  SECONDS=0
  while :; do
    # The request may not outlive what is LEFT of the bound; its own cap knows
    # nothing about this loop (round-30). _request_budget also charges the
    # termination grace to this bound rather than letting _gh_stop spend it on
    # top (agent-review MEDIUM on hstack#1727); it lives beside the grace it
    # subtracts.
    _request_budget "$(( RUNNER_ONLINE_TIMEOUT - SECONDS ))"
    state="$(GH_REQUEST_TIMEOUT="$REQUEST_BUDGET" runner_state "$name")"
    # The LISTENER bit, read from where ``runner_state`` parks it rather than
    # inferred from the busy answer. ``busy`` used to count on its own -- "a
    # runner that already picked up a job is one the server can dispatch to" --
    # and that inference is false in exactly the case this function exists to
    # catch: a listener that accepts a job and then dies reads ``true offline``,
    # so the collapsed answer was ``busy`` and provisioning confirmed, cleared
    # the pending-restart marker and reported success for a runner that is no
    # longer there (round-25 review of hstack#1727).
    status="$(runner_state_status)"
    case "$state" in
      idle) note "  the server confirms ${name} is idle"; return 0 ;;
      # ONLINE and busy is still a confirmation: the runner is reachable and has
      # been dispatched to, which is more than this function asks for. Offline
      # and busy is not, and neither is a status this run could not establish.
      busy)
        if [ "$status" = "online" ]; then
          note "  the server confirms ${name} is busy and online"
          return 0
        fi
        ;;
    esac
    remaining=$(( RUNNER_ONLINE_TIMEOUT - SECONDS ))
    [ "$remaining" -gt 0 ] || break
    # Never sleep PAST the deadline. The wait used to advance by a full poll
    # interval whatever remained of the timeout, so the two knobs did not
    # compose: RUNNER_ONLINE_TIMEOUT=1 with RUNNER_ONLINE_POLL_SECONDS=1000
    # blocked for 1000 seconds before failing, i.e. the bound the caller asked
    # for was accepted and a different one was honoured (round-25 review of
    # hstack#1727). The remaining time is the cap, and it is at least 1 because
    # the loop only reaches here with ``waited`` strictly below the timeout --
    # which is also why the validated poll floor of 1 keeps this terminating.
    #
    # The QUERY's own duration is bounded by ``_gh_bounded``, not counted here.
    # Counting only these sleeps described the part of the wait this loop
    # controls and called it the whole bound (round-27 review of hstack#1727);
    # the request now cannot exceed GH_REQUEST_TIMEOUT, so both halves are
    # bounded and neither is inferred from the other.
    step="$RUNNER_ONLINE_POLL_SECONDS"
    [ "$step" -le "$remaining" ] || step="$remaining"
    sleep "$step"
  done
  _report_online_timeout "$name" "$state" "$status"
}

# Is this runner's launchd service installed? Asked, never inferred.
#
# ``svc.sh status`` prints ``not installed`` when the plist is absent and the
# plist path plus ``Started:``/``Stopped`` when it is there, so the tool answers
# this question itself. Output this function does not recognise is a refusal
# rather than a guess, the same rule ``service_start_reports_started`` follows
# one function away: a version whose wording changed is a version whose status
# this cannot read.
service_is_installed() {
  local dir="$1" name="$2" why="$3" out="" rc=0
  out="$(svc_sh_bounded "$dir" status 2>&1)" || rc=$?
  [ "$rc" -ne 124 ] || die "runner '${name}': ${out} Its install state is unknown; starting its service had failed (${why})."
  # BOTH shapes matched positively. Recognising only "not installed" and
  # returning 0 for everything else that exited 0 meant an unrecognised status
  # was read as "installed" -- so a service that is absent, reported in wording
  # this does not know, took the unload/reload path instead of being installed,
  # which is the guess the refusal below exists to prevent (round-22 review of
  # hstack#1727). ``svc.sh status`` prints the plist path followed by
  # ``Started:`` or ``Stopped`` when the service IS there, and ``not installed``
  # when it is not; anything else is a version this cannot read.
  case "$out" in
    *"not installed"*) return 1 ;;
    *"Started:"* | *"Stopped"*) [ "$rc" -eq 0 ] && return 0 ;;
  esac
  # The refusal carries BOTH failures. Naming only the unreadable status drops
  # the start failure that led here, which is the first thing an operator needs
  # -- and a svc.sh broken enough to fail its own status has usually failed
  # start for the same reason.
  die "runner '${name}' is registered on ${REPO} but OFFLINE; starting its service failed (${why}) and this run could not then establish whether its launchd service is installed: svc.sh status exited ${rc} saying: ${out}. Refusing to guess between installing a service that already exists and reloading one that does not -- svc.sh refuses each of those in the other's state."
}

# Repair the service a start attempt just failed on -- whichever way it is broken.
#
# The old fallback ran ``svc.sh install`` unconditionally, on the reading that a
# start which fails is a start with nothing to start. That is wrong for the one
# state this repair path exists for. ``svc.sh install`` ends in
# ``failed "error: exists ${PLIST_PATH}"``, and ``svc.sh start`` is
# ``launchctl load``, which refuses a job that is ALREADY LOADED. A runner whose
# launchd service outlived a ``config.sh remove --local`` is installed, loaded
# and not running, so it failed BOTH halves: start because the job was loaded,
# install because the plist existed -- and provisioning died on a runner that
# needed only a reload (round-19 review of hstack#1727).
#
# BOTH streams are captured. Redirecting stderr onto stdout and stdout to
# /dev/null keeps stderr and throws stdout away, and this tool prints its
# failures to stdout: the refusal then carried a return code and nothing else,
# for the one failure whose cause is not guessable (round-14 review of
# hstack#1727).
# Refuse to stop a listener the server says is serving a job.
#
# Its own function because two call sites now need the identical question and a
# second copy of a rule about somebody else's pull request is how the two answers
# drift. ``unknown`` refuses too: a state this run could not establish is not a
# state in which it may stop anything.
_refuse_to_stop_a_busy_runner() {
  local name="$1" why="$2" state=""
  state="$(runner_state "$name")"
  case "$state" in
    idle | offline | unregistered) return 0 ;;
    unknown)
      die "could not establish whether runner '${name}' is busy before stopping its service to repair it (${why}) -- the GitHub API call failed. gh said: $(runner_state_why). Nothing was stopped; fix gh authentication for ${REPO} and re-run."
      ;;
  esac
  die "runner '${name}' is ${state}: it came online and took a job between this run's checks, and stopping its service now would record that job as a failure on somebody's pull request head. Nothing was stopped. Re-run when it is idle; its service repair (${why}) is still owed."
}

_repair_service() {
  local name="$1" dir="$2" why="$3" err="" rc=0
  if service_is_installed "$dir" "$name" "$why"; then
    note "  starting the existing service failed (${why}); its launchd service IS installed, so it is being unloaded and reloaded rather than installed"
    # ASKED before stopping, like every other stop in this file. This path is
    # reached because a START failed, and the most ordinary reason for
    # ``svc.sh start`` to fail is that the service is ALREADY LOADED -- i.e. the
    # listener came up between the probe and here and may by now have accepted a
    # job. Stopping it then records that job as a failure on somebody's pull
    # request head, which is the one harm this whole script is organised around
    # (round-30 review of hstack#1727).
    #
    # ``restart_runner_service`` already asks this question before its stop; this
    # was the stop that did not, so the rule is applied at the site that was
    # missing it rather than a new rule being invented.
    _refuse_to_stop_a_busy_runner "$name" "$why"
    err="$(svc_sh_bounded "$dir" stop 2>&1)" || rc=$?
    [ "$rc" -eq 0 ] \
      || die "runner '${name}' is registered on ${REPO} but OFFLINE; starting its service failed (${why}) and its INSTALLED launchd service could not be unloaded to reload it (rc ${rc}${err:+: ${err}}). It will accept no job until that is fixed by hand."
    return 0
  fi
  note "  starting the existing service failed (${why}); its launchd service is NOT installed, so it is being installed"
  err="$(svc_sh_bounded "$dir" install 2>&1)" || rc=$?
  [ "$rc" -eq 0 ] \
    || die "runner '${name}' is registered on ${REPO} but OFFLINE; starting its service failed (${why}) and INSTALLING it failed too (rc ${rc}${err:+: ${err}}). It will accept no job until that is fixed by hand."
}

# Registered, not busy, and not online: ``config.sh`` succeeded and the service
# did not. There is nothing to reconfigure -- the registration is real -- so this
# starts the listener rather than re-registering it, and repairs the service
# first only if starting fails -- installing it when it is absent, reloading it
# when it is present, because those are different breakages with the same
# symptom and ``svc.sh`` refuses the wrong remedy for each.
ensure_service_running() {
  local name="$1" dir="$2" start_err
  # The first attempt's stderr is KEPT. Discarding it made the two outcomes
  # equally uninformative: if the fallback worked, nobody learns the service was
  # never installed; if it failed, the refusal names the fallback's error and
  # not the original one, which is usually the real cause.
  local start_rc=0
  service_start_reports_started "$dir" || start_rc=$?
  start_err="$SERVICE_START_ERR"
  local start_out="$SERVICE_START_OUT"
  # The STATUS decides, never the silence -- and for this tool the status is
  # what it PRINTS, not only what it returns. See
  # ``service_start_reports_started``: a launchd job that loads and then dies
  # prints ``Stopped`` and exits 0.
  if [ "$start_rc" -eq 0 ]; then
    confirm_online_to_github "$name"
    rm -f "${dir}/${RESTART_MARKER}"
    note "  started its existing service"
    return 0
  fi
  local why="rc ${start_rc}${start_err:+: ${start_err}}${start_out:+; it reported: ${start_out}}"
  _repair_service "$name" "$dir" "$why"
  local start2_err start2_rc=0
  service_start_reports_started "$dir" || start2_rc=$?
  start2_err="$SERVICE_START_ERR"
  local start2_out="$SERVICE_START_OUT"
  [ "$start2_rc" -eq 0 ] \
    || die "runner '${name}' is registered on ${REPO} but OFFLINE; its service was repaired cleanly and then failed to start (rc ${start2_rc}${start2_err:+: ${start2_err}}${start2_out:+; it reported: ${start2_out}}). It will accept no job until that is fixed by hand."
  confirm_online_to_github "$name"
  rm -f "${dir}/${RESTART_MARKER}"
  note "  repaired and started its service"
}
