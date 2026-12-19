# shellcheck shell=bash
# claude-own-pr-daemon.sh, part 9 of 25 (keepalive). Sourced by claude-own-pr-daemon.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

# Wait for the forked keep-alive $1 to say it is running, then clean up the
# readiness path either way. rc=1 when it never did -- and the caller must then
# report that the lease is NOT being kept, not that it is.
# rc=0 the keep-alive is running and vouches for what it holds; rc=2 it is
# running and holding an artifact it CANNOT vouch for -- kept alive, and the
# caller reports the session failed; rc=1 it never reported itself running, and
# is ended here so it cannot run untracked beside a fallback.
_own_pr_keepalive_confirm() {
  local child="$1" pr="$2" rc=0 state="" read_rc=0
  _own_pr_wait_for_ready "$_KEEPALIVE_READY" "$child" "drive_pr: PR #${pr} lease keep-alive" || rc=$?
  # READ before the removal, and only when the wait succeeded: on the failure
  # path the file is what did not appear.
  #
  # The read itself is the test. Guarding it with ``[ -f ]`` left one state
  # answering HEALTHY: the wait answers on the file existing, and round 40's own
  # cleanup then REMOVES it when the write failed -- so between those two
  # instants the file can vanish, the content test was skipped, and rc stayed 0
  # for a child that had already exited (agent-review HIGH on hstack#1633
  # round 41). That is the third round in a row where a state was encoded as the
  # absence of another one, so every outcome is now mapped from a single read:
  # unreadable or gone is rc=1 (ended, no live guard claimed), and only the
  # named word is success.
  if [ "$rc" -eq 0 ]; then
    state="$(cat "$_KEEPALIVE_READY" 2>/dev/null)" || read_rc=$?
    state="${state%%$'\n'*}"
    if (( read_rc != 0 )); then
      log_err "drive_pr: PR #${pr} lease keep-alive readiness file ${_KEEPALIVE_READY} could not be read back (it is gone, or unreadable) although the wait saw it; the keep-alive is ended and NO live guard is claimed -- a child that removed its own readiness file failed to write it"
      rc=1
    fi
  fi
  _keepalive_state_to_rc
  return "$rc"
}

# Map the keep-alive's readiness state to a status: holding 0, lease-lost 3, anything else 2
# Split out of _own_pr_keepalive_confirm for the size cap (#1489) and called in place, so it runs in
# _own_pr_keepalive_confirm's scope.
_keepalive_state_to_rc() {
  if [ "$rc" -eq 0 ]; then
    # HEALTHY IS THE NAMED WORD, not "anything that is not the other word".
    # Testing only for ``unaccounted`` made every other content -- an empty file
    # above all -- read as a confirmed running guard, and an empty file is
    # exactly what a failed write leaves behind: the redirection truncates
    # before ``printf`` reports failure, ``_own_pr_wait_for_ready`` answers on
    # ``-f`` alone, and the child then exits. The launcher logged the lease as
    # kept, returned success, and the lease expired by TTL over a checkout
    # 144-session descendants may still occupy (agent-review HIGH on
    # hstack#1633 round 40).
    #
    # Unknown content is NOT killed -- that is what round 39 fixed -- it is
    # reported, with the bytes named, and the caller fails the drive.
    if [ "$state" = "lease-lost" ]; then
      rc=3
    elif [ "$state" != "holding" ]; then
      rc=2
      if [ "$state" != "unaccounted" ]; then
        log_err "drive_pr: PR #${pr} lease keep-alive readiness file ${_KEEPALIVE_READY} carries '${state}', which is neither 'holding' nor 'unaccounted'; the keep-alive is NOT ended (it may be beating) but nothing here establishes that it is, so this drive is reported INCOMPLETE"
      fi
    fi
  fi
  rm -f "$_KEEPALIVE_READY"
  # Every status that leaves a child RUNNING is excluded; the rest end it. The
  # dangerous direction here is leaving an unconfirmed keeper running untracked,
  # so a status not listed below is ended.
  if [ "$rc" -ne 0 ] && [ "$rc" -ne 2 ] && [ "$rc" -ne 3 ]; then
    # A keep-alive that never SAID it was running is not therefore gone: a slow
    # or wedged first heartbeat leaves it alive, detached, still holding the
    # lease and still beating. Returning the refusal while leaving it running
    # let the caller start a fallback guard beside an untracked one -- two
    # keep-alives for one lease, and only one of them known to anything
    # (agent-review MEDIUM on hstack#1633 round 47).
    #
    # Ended AND reaped: without the `wait` the child becomes a zombie of this
    # shell, and the daemon is long-lived.
    kill -TERM "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
  fi
  return 0
}


# The lease heartbeat interval, VALIDATED. A keep-alive runs under ``set -e``,
# so an override that is not a positive integer made the very first ``sleep``
# fail and ended the guard -- after its caller had already reported the lease
# kept alive, which is precisely when a peer writer gets onto an occupied
# checkout (agent-review HIGH on hstack#1633 round 34).
#
# A bad value is REFUSED here rather than silently replaced by the default: the
# operator asked for a cadence this daemon cannot honour, and quietly beating at
# 60s would hide that the setting does nothing. The one caller that cannot fail
# (the in-line supervisor loop) reports and falls back, and says so.
#
# Echoes the interval on stdout; rc=1 and a named diagnostic when the override
# is unusable.
_own_pr_lease_heartbeat_interval() {
  local raw="${HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS:-60}"
  # The bar is exactly "``sleep`` can run on it": a non-negative number, whole
  # or fractional. Deliberately NOT stricter. ``0`` is a value the test harness
  # already passes to make the loops run without waiting, and a guard that
  # refuses a value real callers use is a worse bug than the one it closes.
  if [[ ! "$raw" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
    log_err "drive_pr: HSTACK_PR_WRITER_LEASE_HEARTBEAT_SECONDS='${raw}' is not a number of seconds; a lease keep-alive runs under 'set -e', so its first sleep would fail and end the guard after the caller was told the lease was being kept alive"
    return 1
  fi
  printf '%s\n' "$raw"
  return 0
}

_own_pr_keep_lease_while_child_lives() {
  local pr="$1" token="$2" pid="$3" start_token="${4:-}" argv="${5:-}" rc=0
  [[ -n "$token" ]] || return 0
  if [[ ! -f "$LEASE_SCRIPT" ]]; then
    # A held lease and no helper to beat it is a failure, not a no-op: the
    # lease WILL expire while the child lives (round-16 review MEDIUM).
    log_err "drive_pr: PR #${pr} holds writer lease token but ${LEASE_SCRIPT} is missing; the lease is NOT being kept alive and will expire while stranded claude session ${pid} lives"
    return 1
  fi
  _own_pr_keepalive_prepare "$pr" "while stranded claude session ${pid} lives" || return 1
  (
    # The identity this loop holds the pid against, in THIS subshell: the loop
    # outlives the supervisor that knew it.
    _CHILD_RECORD_PID="$pid"
    _CHILD_RECORD_TOKEN="$start_token"
    _CHILD_RECORD_MARKER="$argv"
    _own_pr_lease_keepalive_child "$_KEEPALIVE_READY" "$pr" "$token" \
      _own_pr_stranded_lease_loop "$pr" "$token" "$pid" "$_KEEPALIVE_INTERVAL"
  ) >/dev/null 2>>"${LOGFILE:-/dev/stderr}" &
  local keepalive_pid=$! confirm_rc=0
  _own_pr_keepalive_confirm "$keepalive_pid" "$pr" || confirm_rc=$?
  # 3 = the lease is not ours. Carried out to the dispatcher so it does not try
  # the artifact keep-alive next: that path holds a lease, and there is no
  # lease here to hold.
  (( confirm_rc == 3 )) && return 3
  (( confirm_rc != 0 )) && return 1
  log_err "drive_pr: PR #${pr} writer lease is being kept alive (PID ${keepalive_pid}, confirmed running) while stranded claude session ${pid} lives; it is NOT released"
  return 0
}

# Renew PR $1's writer lease (token $2) for as long as record $3 is marked
# UNACCOUNTED.
#
# On the exit-144 path there is NO live pid to key a keep-alive to -- "I could
# not account for claude's process group" is precisely the statement that the
# wrapper died without knowing what it left behind. Keying the keep-alive to
# that wrapper's pid, as this used to, made the liveness reader answer "gone" on
# the very first pass: the lease then expired and a PEER daemon could acquire
# the PR and start a second writer against a checkout that may still be occupied
# (agent-review HIGH on hstack#1633 round 32). The writer lease is the ONLY
# cross-process exclusion this fleet has, so it must be held for as long as the
# checkout may still be occupied -- and the honest condition for that is the
# ARTIFACT, not a process.
#
# UNBOUNDED on purpose. The artifact goes when the question is ANSWERED: a stop
# that proves the session over retires the record and drops the mark with it, or
# an operator who has looked removes it. Bounding it by time would end the hold
# while the condition it stands for was still true, which is the failure it
# exists to prevent; the cost of not bounding it is that a PR stays unwritable
# until somebody looks, which is what "unaccounted" means.
# $4 = "fallback" when the caller reached this because the mark was ABSENT.
_own_pr_keep_lease_while_unaccounted() {
  local pr="$1" token="$2" record="$3" why="${4:-marked}"
  [[ -n "$token" ]] || return 0
  if [[ ! -f "$LEASE_SCRIPT" ]]; then
    log_err "drive_pr: PR #${pr} holds a writer lease token but ${LEASE_SCRIPT} is missing; the lease is NOT being kept alive and will expire while record ${record} is still marked UNACCOUNTED"
    return 1
  fi
  _own_pr_keepalive_prepare "$pr" "while record ${record} is still marked UNACCOUNTED" || return 1
  (
    _own_pr_lease_keepalive_child "$_KEEPALIVE_READY" "$pr" "$token" \
      _own_pr_unaccounted_lease_loop "$pr" "$token" "$record" "$_KEEPALIVE_INTERVAL" "$why"
  ) >/dev/null 2>>"${LOGFILE:-/dev/stderr}" &
  local keepalive_pid=$! confirm_rc=0
  _own_pr_keepalive_confirm "$keepalive_pid" "$pr" || confirm_rc=$?
  if (( confirm_rc == 2 )); then
    # RUNNING, and holding something it cannot vouch for. The exclusion is real
    # -- the lease is being beaten -- so the keeper is left alone; the session
    # is still reported failed, because nothing here established that the
    # checkout is free.
    log_err "drive_pr: PR #${pr} writer lease IS being kept alive (PID ${keepalive_pid}, confirmed beating) but record ${record} carries no UNACCOUNTED mark, and this keep-alive was started because that absence is not proof the session was ordinary; the lease is HELD so no peer daemon can take this PR, and this drive is reported INCOMPLETE. Inspect ${record}"
    return 1
  fi
  (( confirm_rc != 0 )) && return 1
  log_err "drive_pr: PR #${pr} writer lease is being kept alive (PID ${keepalive_pid}, confirmed running) while record ${record} is marked UNACCOUNTED; it is NOT released, so no peer daemon can take this PR"
  return 0
}

# The detached loop behind it. Beats while the mark is there; an UNREADABLE
# answer also keeps beating, because "I could not look" is not proof that the
# checkout is free; it ends only when the mark is PROVEN gone, or when the lease
# is authoritatively not ours any more.
# $5 = "fallback" when the caller came here because the mark was ABSENT and
# absence is not proof the session was ordinary. On that path a missing mark
# cannot mean "nothing to keep".
_own_pr_unaccounted_lease_loop() {
  local pr="$1" token="$2" record="$3" interval="$4" why="${5:-marked}" mark_rc=0 rc=0
  local fallback_announced=0 ready_state="holding"
  while true; do
    mark_rc=0
    _own_pr_record_is_unaccounted "$record" || mark_rc=$?
    if (( mark_rc == 1 )); then
      if [[ "$why" == "fallback" ]]; then
        # This keep-alive exists BECAUSE the mark was absent and absence is not
        # proof the session was ordinary. Seeing the same absence here proves
        # nothing new, so it must NOT be reported as a guard that ran: no
        # readiness signal, and the launcher refuses (hstack#1633 round 36).
        #
        # But refusing to REPORT a guard is a different question from whether
        # to HOLD the lease, and returning here answered both at once. The
        # lease then expired by its TTL and a peer writer could take a checkout
        # that unaccounted descendants may still occupy -- the exact outcome
        # this keep-alive was started to prevent (agent-review HIGH on
        # hstack#1633 round 38). So it falls through to the beat below and
        # keeps holding until an operator resolves the record.
        #
        # It says so in the READINESS FILE rather than by staying silent.
        # Silence is what the launcher's wait reads as "this child never
        # started", and its answer to that is to KILL it -- so the round-38
        # fix released the lease by the very mechanism it added (agent-review
        # HIGH on hstack#1633 round 39). ``unaccounted`` keeps the keeper AND
        # fails the drive.
        ready_state="unaccounted"
        if (( fallback_announced == 0 )); then
          log_err "drive_pr: PR #${pr} record ${record} still carries no UNACCOUNTED mark, and this keep-alive was started because that absence is NOT proof the session was ordinary -- refusing to report a guard that is holding nothing, while KEEPING the lease alive so no peer writer takes this checkout. Inspect ${record} before another writer takes this PR"
          fallback_announced=1
        fi
      else
        # On the ordinary path the mark WAS observed before this loop started,
        # so its disappearance is the artifact being retired: nothing left to
        # keep, which is a legitimate answer for the caller and not a failure to
        # start. The ONE exit that signals without a beat, because it is the one
        # needing no lease.
        _own_pr_keepalive_signal_ready "${_OWN_PR_KEEPALIVE_READY:-}" || return 1
        log_err "drive_pr: PR #${pr} record ${record} is no longer marked UNACCOUNTED; the lease keep-alive ends and the lease expires by its TTL"
        return 0
      fi
    fi
    if (( mark_rc == 2 )); then
      log_err "drive_pr: PR #${pr} could not read whether record ${record} is still marked UNACCOUNTED; KEEPING the lease alive, because an unreadable answer is not proof that the checkout is free"
    fi
    rc=0
    _own_pr_stranded_heartbeat_once "$pr" "$token" || rc=$?
    (( rc == 2 )) && return 0
    # AFTER the beat, for the same reason as the sibling loop above: a
    # keep-alive that reports itself running before it has beaten once has
    # reported nothing. WHICH state it reports is the fallback question above.
    _own_pr_keepalive_signal_ready "${_OWN_PR_KEEPALIVE_READY:-}" "$ready_state" || return 1
    sleep "$interval"
  done
}

# Which keep-alive a stranded session needs (PR $1, lease $2, session pid $3,
# record $4, start instant $5, launch argv $6). The record ITSELF answers it:
# marked UNACCOUNTED means there is no live pid to watch, so the lease is held
# on the artifact; unmarked means the session's pid is the thing to watch. An
# UNREADABLE mark takes the artifact path too -- it is the one that does not
# depend on a pid being alive. rc=1 when no keep-alive could be started, with
# the consequence named.
#
# "Unmarked" is a claim about the MARK, and the mark is only as good as the
# write that produced it. In a mark directory that is readable but NOT
# writable, ``_own_pr_mark_record_unaccounted`` fails, the reader then looks,
# can look, and truthfully reports no mark -- so an UNACCOUNTED session reads
# as an ordinary one, the pid keep-alive is chosen, and it stops on its first
# pass because the exit-144 wrapper has already gone. The lease then expires
# and a peer daemon acquires a PR whose checkout may still be occupied
# (agent-review HIGH on hstack#1633).
#
# The dispatcher therefore does not take "unmarked" as sufficient. It asks the
# question the pid path actually depends on -- is that pid alive? -- because
# that is observable here and does not depend on any write having succeeded.
# A pid that is gone cannot be watched, whatever the mark says.
_own_pr_start_stranded_lease_keep_alive() {
  local pr="$1" lease="$2" claude_pid="$3" record="$4" token="$5" argv="$6" mark_rc=0
  # $7: the supervisor OBSERVED exit 144. A fact held in memory does not depend
  # on a write having succeeded, so it outranks the file-derived answer. Without
  # it, a mark AND a stranded record that both failed to write left this
  # chooser reading "no mark", taking the dead-wrapper pid path, and then the
  # fallback refusing too -- so the lease expired under a peer writer against a
  # still-occupied checkout (agent-review HIGH on hstack#1633 round 40).
  local known_unaccounted="${7:-0}"
  _own_pr_record_is_unaccounted "$record" || mark_rc=$?
  # WHICH answer got us here, because the keep-alive's contract turns on it.
  # ``marked`` promises the artifact was SEEN, so the loop reads its later
  # absence as the artifact being retired: nothing left to keep, signal ready,
  # exit. Overwriting the file answer with a fact held in MEMORY made that
  # promise on the one path where the artifact may never have existed -- both
  # writes having failed is exactly why the memory is being used -- so the
  # first pass found clean absence, ended without a single heartbeat, and the
  # lease expired under a peer writer against an occupied checkout: the
  # outcome the memory exists to prevent (agent-review HIGH on hstack#1633
  # round 45). ``fallback`` is the contract for "absence proves nothing", and
  # it is what every answer other than a READ mark is entitled to.
  local why="marked"
  if (( mark_rc != 0 )); then
    why="fallback"
  fi
  # 0 is "marked UNACCOUNTED"; the branch below wants anything but 1.
  (( known_unaccounted == 1 )) && mark_rc=0
  if (( mark_rc != 1 )); then
    _own_pr_keep_lease_while_unaccounted "$pr" "$lease" "$record" "$why" && return 0
    log_err "drive_pr: PR #${pr}: the writer lease is NOT kept alive for an UNACCOUNTED session; a PEER daemon may acquire this PR and start a second writer against a checkout that may still be occupied -- end whatever is running and inspect record ${record}"
    return 1
  fi
  # "No mark" does not distinguish an ordinary session from an UNACCOUNTED one
  # whose mark could not be WRITTEN, and the pid keep-alive chosen for the
  # second kind stops on its first pass -- the exited wrapper is already gone --
  # so the lease expires under a peer writer (agent-review HIGH on hstack#1633
  # round 34).
  #
  # The question that settles it is "is this child still ours?", and it is asked
  # exactly once, by the loop that acts on the answer. A keep-alive that will
  # not keep anything alive never reports itself running, so this fails and the
  # lease is held on the RECORD instead. Asking here as well would be a second
  # opinion on a decision already being made, one probe out of step with the
  # code that uses it.
  local pid_path_rc=0
  _own_pr_keep_lease_while_child_lives "$pr" "$lease" "$claude_pid" "$token" "$argv" || pid_path_rc=$?
  (( pid_path_rc == 0 )) && return 0
  if (( pid_path_rc == 3 )); then
    log_err "drive_pr: PR #${pr}: the writer lease is no longer ours, so NO keep-alive is started for claude session ${claude_pid} -- there is nothing here to hold. A peer already holds this PR while the stranded group may still live: end that group and inspect record ${record}"
    return 1
  fi
  log_err "drive_pr: PR #${pr}: no pid keep-alive is running for claude session ${claude_pid}, and record ${record} carries no UNACCOUNTED mark -- which is not proof the session was ordinary, since a mark can fail to be WRITTEN. Holding the lease on the RECORD instead"
  _own_pr_keep_lease_while_unaccounted "$pr" "$lease" "$record" fallback && return 0
  log_err "drive_pr: PR #${pr}: the writer lease is NOT kept alive on either path for claude session ${claude_pid}; a PEER daemon may acquire this PR and start a second writer against a checkout that may still be occupied -- inspect record ${record}"
  return 1
}

# The detached keep-alive itself (PR $1, lease token $2, session pid $3): beat
# while the stranded child is PROVEN ours, keep beating while the answer is only
# unreadable (bounded by _own_pr_stranded_unknown_pass_ok), stop once it is
# proven not ours or the lease is authoritatively not ours. Returns when the
# beating is over; the subshell around it then exits.
_own_pr_stranded_lease_loop() {
  local pr="$1" token="$2" pid="$3" interval="$4" ours_rc=0 rc=0
  _OWN_PR_STRANDED_UNKNOWN_PASSES=0
  while true; do
    ours_rc=0
    _own_pr_stranded_child_is_still_ours "$pid" "$pr" || ours_rc=$?
    if (( ours_rc == 1 )); then
      log_err "drive_pr: PR #${pr} stranded claude session ${pid} is gone or is no longer the child this lease was held for; keep-alive ends, the lease now expires by its TTL"
      # No readiness signal on the FIRST pass: a keep-alive that ends here never
      # kept anything alive, and the launcher must report that rather than claim
      # a live guard. On a later pass this is ordinary termination and readiness
      # was signalled long ago (hstack#1633 round 34).
      return 0
    fi
    if (( ours_rc == 2 )); then
      _own_pr_stranded_unknown_pass_ok "$pr" "$pid" || return 0
    else
      _OWN_PR_STRANDED_UNKNOWN_PASSES=0
    fi
    rc=0
    _own_pr_stranded_heartbeat_once "$pr" "$token" || rc=$?
    if (( rc == 2 )); then
      # The lease is NOT OURS. Ending silently made the launcher's wait time
      # out, and the dispatcher reads a launcher failure as "the pid path could
      # not keep anything alive" -- so it started the ARTIFACT keep-alive next,
      # to beat a lease another holder owns. Nothing can hold a lease we do not
      # have, so the state is REPORTED and that second attempt is not made
      # (agent-review HIGH on hstack#1633; the full-suite guard
      # ``test_the_stranded_lease_keep_alive_stops_when_the_lease_is_not_ours``
      # is what surfaced it once the fallback loop stopped returning early).
      _own_pr_keepalive_signal_ready "${_OWN_PR_KEEPALIVE_READY:-}" "lease-lost" || return 1
      return 0
    fi
    # AFTER the beat, never before. The launcher's claim is "the lease is being
    # kept alive", and only a heartbeat that did not come back "not ours" is
    # evidence of that. Signalling on the probe alone let a token-mismatch beat
    # end the child while the parent reported a live guard (agent-review HIGH on
    # hstack#1633 round 35).
    #
    # A TRANSIENT failure (rc=1) still signals: the loop is built to retry those
    # under its own bound, and refusing here would turn one slow call into a
    # released lease.
    _own_pr_keepalive_signal_ready "${_OWN_PR_KEEPALIVE_READY:-}" || return 1
    sleep "$interval"
  done
}

# Consecutive passes on which the stranded child's identity could not be read
# at all. Its own global so the bookkeeping and the bound live in one place.
_OWN_PR_STRANDED_UNKNOWN_PASSES=0
