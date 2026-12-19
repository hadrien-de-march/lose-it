# shellcheck shell=bash
# runner-self-heal.sh, part 4 of 5 (sweep). Sourced by runner-self-heal.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

while IFS= read -r -d '' runner_file; do
  dir="$(dirname "$runner_file")"         # the runner dir holding ``.runner``
  name="$(basename "$dir")"
  # ``.service`` holds the launchd PLIST PATH (not the bare label); absent =>
  # run.sh / unmanaged => skip. The launchd label is read from the plist's
  # INTERNAL ``Label`` key below (NOT the filename), because kickstart needs the
  # exact loaded label.
  [[ -f "$dir/.service" ]] || continue
  svc_err="$(mktemp)"
  # A configured runner whose ``.service`` cannot be READ is a runner-scoped
  # INTEGRITY error (wrong owner / corrupt file), not a silent skip: masking it
  # as empty would leave a crashed-but-unhealable runner offline unnoticed. Read
  # via ``cat`` (not ``<`` redirection) so the open error is captured into the
  # sink and surfaced as the CAUSE rather than lost to the shell's own stderr.
  if ! service_raw="$(cat "$dir/.service" 2>"$svc_err")"; then
    log "${name}: cannot read ${dir}/.service (integrity error): $(_clip_file_for_log "$svc_err" 200) — skipping"
    rm -f "$svc_err"
    integrity_failed=$((integrity_failed + 1))
    integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
    continue
  fi
  rm -f "$svc_err"
  # Strip ONLY trailing whitespace (a CRLF ``.service`` leaves a trailing ``\r``
  # after ``$(cat)`` has already dropped the ``\n``), NEVER embedded spaces: a
  # plist path like ``/tmp/Runner Backup.plist`` is perfectly valid, and
  # ``tr -d '[:space:]'`` would collapse it to ``/tmp/RunnerBackup.plist`` so
  # ``plutil`` fails on the mangled path and the dead runner is skipped, left
  # OFFLINE. The trailing-only ``sed`` keeps the internal space intact.
  service_path="$(printf '%s' "$service_raw" | sed 's/[[:space:]]*$//')"
  if [[ -z "$service_path" ]]; then
    log "${name}: ${dir}/.service is empty — skipping"
    continue
  fi
  # The launchd domain is addressed by the plist's INTERNAL ``Label`` key, NOT
  # the plist FILENAME. A renamed plist file whose internal Label is unchanged
  # would otherwise make ``launchctl print`` probe a nonexistent label, read the
  # runner as "unloaded", and leave a loaded-but-crashed runner OFFLINE. Read the
  # internal identity the same way the canonical runner-maintain.sh does, via
  # ``plutil -extract Label``. A plist that cannot be read / has no Label is a
  # runner-scoped integrity error (fail-safe skip + log), never a silent basename
  # guess.
  label_err="$(mktemp)"
  if ! label="$(plutil -extract Label raw "$service_path" 2>"$label_err")"; then
    log "${name}: cannot read internal Label from plist ${service_path} (integrity error): $(_clip_file_for_log "$label_err" 200) — skipping"
    rm -f "$label_err"
    integrity_failed=$((integrity_failed + 1))
    integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
    continue
  fi
  rm -f "$label_err"
  label="$(printf '%s' "$label" | tr -d '[:space:]')"
  if [[ -z "$label" ]]; then
    # A CONFIGURED, service-referencing runner whose plist has an empty internal
    # Label is a corrupt/malformed plist we cannot probe or kickstart — a
    # runner-scoped integrity error, NOT a benign skip. (Contrast an empty
    # ``.service`` FILE above: that means no service path was ever registered —
    # unmanaged/run.sh — and stays a benign exit-0 skip.)
    log "${name}: plist ${service_path} has an empty internal Label (integrity error) — skipping"
    integrity_failed=$((integrity_failed + 1))
    integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
    continue
  fi
  checked=$((checked + 1))

  esc="$(_ere_escape "$dir")"

  # ``cancel_loop`` selects the SECOND failure mode below: Listener alive but
  # spinning on an undeliverable cancellation. It changes which guards apply and
  # whether a process is terminated, so it is set once, here.
  cancel_loop=0
  # The ``<pid> <start>`` identity of the Worker(s) that path terminates,
  # captured the moment they are proved stuck and re-verified at the signal.
  stuck_worker_identity=""
  _proc_alive "^${esc}/bin[^/]*/Runner\.Listener( |\$)"
  case $? in
    0)
      # A live Listener is NOT proof of health. It can be looping on a
      # cancellation request for a job whose Worker will not die, in which case
      # the runner is OFFLINE to GitHub and holding its slot forever while the
      # tick keeps reporting healed=0 (see the header).
      _cancellation_loop_guid "$dir"
      loop_rc=$?
      if [[ "$loop_rc" -eq 2 ]]; then
        # UNOBSERVABLE is not healthy. Skip fail-safe (never terminate anything
        # on a state that could not be read), surface it in the log AND the exit
        # status — and CLEAR the recorded observation, because CONSECUTIVENESS
        # MUST BE OBSERVED. Leaving the record here let a later observation pair
        # up with one taken BEFORE an interval nobody could see, so a runner
        # could reach the termination without the two consecutive observations
        # this script promises (round-6 review DESIGN_CONFLICT). The cost is
        # stated rather than hidden: while the probe keeps failing this runner
        # heals more SLOWLY, needing two fresh observations once the state
        # becomes readable again.
        # The pre-termination re-confirmation further down is NOT the same case
        # and does NOT clear: that tick DID observe the loop — twice — and only
        # the final re-read went unreadable, so its record is evidence of
        # something that was actually seen, not an assumption across a gap.
        log "${name}: cancellation-loop state is UNOBSERVABLE: ${_CANCEL_LOOP_ERR:-<no reason>} — cannot classify this runner (integrity error), clearing the recorded observation and skipping"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        _forget_cancellation_record "$dir"
        continue
      fi
      if [[ "$loop_rc" -ne 0 ]]; then
        _forget_cancellation_record "$dir"
        continue   # Listener alive and not looping — healthy, leave it
      fi
      loop_guid="$_CANCEL_LOOP_GUID"
      _cancellation_loop_persisted "$dir" "$loop_guid"
      case $? in
        0)
          cancel_loop=1
          log "${name}: cancellation loop on job ${loop_guid} seen on two consecutive ticks — will terminate the stuck Worker"
          ;;
        1)
          log "${name}: cancellation request ${loop_guid} is repeating — recording, will act next tick if it persists"
          continue
          ;;
        *)
          log "${name}: cancellation request ${loop_guid} is repeating but the observation could NOT be recorded: ${_CANCEL_LOOP_ERR:-<no reason>} — a second consecutive observation can therefore never be reached and this runner will NEVER be healed until that is fixed (integrity error)"
          integrity_failed=$((integrity_failed + 1))
          integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
          continue
          ;;
      esac
      ;;
    2)
      log "${name}: Listener probe failed (pgrep rc>1): ${_PROC_ALIVE_ERR:-<no stderr>} — skipping (fail-safe)"
      integrity_failed=$((integrity_failed + 1))
      integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
      continue
      ;;
  esac

  # The Worker probe runs on BOTH paths, because the two paths need OPPOSITE
  # answers from it and neither may act without one. The dead-Listener path
  # refuses to relaunch a runner whose Worker is alive (a job in flight). The
  # cancellation-loop path REQUIRES a live Worker: "Listener alive AND Worker
  # alive" is the advertised signature of the state the termination is licensed
  # for, and skipping the probe there meant the destructive path never actually
  # proved the Worker was there — a live Listener with a repeating fresh log but
  # NO Worker would have been killed, outside the signature.
  # Capture WHICH Worker, not just that one exists: the termination below names
  # the process that is ignoring the cancellation, and nothing downstream could
  # tell it from a replacement that started in the meantime.
  _proc_pids "^${esc}/bin[^/]*/Runner\.Worker( |\$)"
  worker_rc=$?
  stuck_worker_pids="$_PROC_PIDS"
  if [[ "$cancel_loop" -eq 1 ]]; then
    case $worker_rc in
      1) log "${name}: cancellation loop on job ${loop_guid} but NO live Worker — outside the kill signature, skipping"; continue ;;
      2)
        log "${name}: Worker probe failed (pgrep rc>1): ${_PROC_ALIVE_ERR:-<no stderr>} — skipping (fail-safe, will not kill on an unproven signature)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
    # Stamp the identity NOW, while the Worker is being proved stuck. The pid on
    # its own is not the process: it is re-verified against this start instant
    # immediately before the signal, so a pid recycled anywhere in between is
    # refused rather than killed.
    _capture_proc_identity "$stuck_worker_pids"
    case $? in
      1)
        log "${name}: the Worker (pid(s) ${stuck_worker_pids:-<none>}) exited while its identity was being read — the runner recovered on its own, skipping"
        _forget_cancellation_record "$dir"
        continue
        ;;
      2)
        log "${name}: ${_IDENTITY_ERR} — the Worker cannot be identified, so nothing may be signalled for it later (fail-safe, integrity error)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
    stuck_worker_identity="$_PROC_IDENTITY"
  else
    case $worker_rc in
      0) log "${name}: live Worker but no Listener — leaving untouched for inspection"; continue ;;
      2)
        log "${name}: Worker probe failed (pgrep rc>1): ${_PROC_ALIVE_ERR:-<no stderr>} — skipping (fail-safe, will not risk a live job)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
  fi

  # launchd job state + snapshot. Distinguish a deliberately-stopped runner (a
  # known not-found answer -> skip) from a genuine launchctl/permission error
  # (-> skip AND log the cause). Capture the snapshot to prove ownership below.
  print_err="$(mktemp)"
  snapshot="$(launchctl print "gui/${UID_NUM}/${label}" 2>"$print_err")"
  prc=$?
  if [[ "$prc" -ne 0 ]]; then
    # ONLY a launchctl error that NAMES the service is proof the runner is
    # deliberately unloaded (operator stopped it — leave alone). A DOMAIN-scope /
    # permission / bootstrap error names only the domain, so the loaded state is
    # UNKNOWN — surface it (log) and skip fail-safe, never silently treat it as
    # absent (hstack#1471, MEDIUM).
    if _launchctl_stderr_says_absent "$print_err"; then
      rm -f "$print_err"
      continue                            # unloaded — operator stopped it — leave alone
    fi
    # An UNKNOWN loaded state is an ambiguity like every other, so it counts
    # like every other. Logging alone left the tick exiting 0 while a permission
    # or bootstrap fault skipped a possibly-unhealed runner, which is exactly
    # the claim the header makes and this branch broke (round-5 review MEDIUM).
    log "${name}: launchctl print ${label} failed (rc=${prc}): $(_clip_file_for_log "$print_err" 200) — skipping (fail-safe, the loaded state is unknown)"
    integrity_failed=$((integrity_failed + 1))
    integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
    rm -f "$print_err"
    continue
  fi
  rm -f "$print_err"

  # Ownership proof: the loaded job's working directory MUST be exactly this
  # runner AND its program MUST be this runner's ``runsvc.sh``. A matching
  # working directory ALONE is not proof of ownership — a stale ``.service`` (or
  # an operator's unrelated helper) could name a loaded NON-runner job whose
  # working directory happens to be this runner dir, and kickstarting it would
  # relaunch the wrong job. Mirror the canonical runner-maintain.sh check, which
  # verifies BOTH Program and WorkingDirectory before acting.
  wd="$(printf '%s\n' "$snapshot" | sed -n 's/^[[:space:]]*working directory = //p' | head -1)"
  if [[ "$wd" != "$dir" ]]; then
    log "${name}: loaded job ${label} working directory ${wd:-<none>} != ${dir} (stale .service?) — skipping"
    continue
  fi
  prog="$(printf '%s\n' "$snapshot" | sed -n 's/^[[:space:]]*program = //p' | head -1)"
  if [[ "$prog" != "$dir/runsvc.sh" ]]; then
    log "${name}: loaded job ${label} program ${prog:-<none>} != ${dir}/runsvc.sh — not this runner's executable (stale/foreign .service?) — skipping"
    continue
  fi

  # Re-confirm immediately before mutating that the state we decided on still
  # holds. WHICH state that is depends on the path, and the two are opposites —
  # running the dead-Listener re-probes on the cancellation-loop path made every
  # such runner skip itself at the very last step, so the loop was detected on
  # tick after tick and nothing was ever terminated.
  if [[ "$cancel_loop" -eq 0 ]]; then
    # Dead-Listener path: launchd may have restarted the Listener (which may have
    # accepted a job) between the checks above and now. If it is alive again — or
    # a Worker has appeared — do NOT relaunch. And use plain ``kickstart`` (NO
    # ``-k``) below: kickstart STARTS a stopped service but never kills a running
    # one, so even a residual probe-then-act race cannot cancel a live job.
    # (``-k`` would kill+restart, terminating a job that raced in.) An ambiguous
    # re-probe (rc>1 = probe error) is treated as fail-safe: skip.
    _proc_alive "^${esc}/bin[^/]*/Runner\.Listener( |\$)"
    case $? in
      0) log "${name}: Listener reappeared before relaunch — skipping (state changed)"; continue ;;
      2)
        log "${name}: Listener re-probe failed (pgrep rc>1): ${_PROC_ALIVE_ERR:-<no stderr>} — skipping (fail-safe)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
    _proc_alive "^${esc}/bin[^/]*/Runner\.Worker( |\$)"
    case $? in
      0) log "${name}: Worker appeared before relaunch — skipping (will not risk a live job)"; continue ;;
      2)
        log "${name}: Worker re-probe failed (pgrep rc>1): ${_PROC_ALIVE_ERR:-<no stderr>} — skipping (fail-safe)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
  else
    # Cancellation-loop path: a LIVE Listener and a LIVE Worker are this state's
    # SIGNATURE, so their liveness cannot also be its abort condition. The
    # equivalent "has anything changed since we decided" re-confirmation here is
    # re-reading the loop itself — and it must demand a FURTHER cancellation
    # message for the same job written AFTER THAT RE-READ BEGAN, not merely that
    # the log is still fresh, nor that it grew at some point since the decision.
    # "Unchanged and recent" is exactly the shape of a runner that RECOVERED: if
    # the cancellation completes during the ownership checks that ran between the
    # decision and here, the log is still inside the 120-second freshness window
    # and its tail is still the old repeating text. Bytes written since the
    # DECISION are no better an answer — they include the decision's own last
    # observed line and the runner's final message on its way to recovering.
    # Only a message written during the re-confirmation itself proves the loop is
    # still spinning NOW. An UNOBSERVABLE re-read is fail-safe and never licenses
    # the kill.
    _cancellation_loop_advanced "$dir" "$loop_guid"
    recheck_rc=$?
    if [[ "$recheck_rc" -eq 2 ]]; then
      log "${name}: cancellation-loop state became UNOBSERVABLE before the termination: ${_CANCEL_LOOP_ERR:-<no reason>} — skipping (fail-safe, will not terminate a job on an unread state)"
      integrity_failed=$((integrity_failed + 1))
      integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
      continue
    fi
    if [[ "$recheck_rc" -ne 0 ]]; then
      log "${name}: cancellation loop stopped advancing before the termination (the runner recovered on its own) — skipping"
      _forget_cancellation_record "$dir"
      continue
    fi
  fi

  if [[ "$cancel_loop" -eq 1 ]]; then
    # THE MUTATION NAMES THE OBJECT THE PROOF ESTABLISHED. The Worker this
    # terminates is running a job whose result can never reach GitHub -- the
    # cancellation it is ignoring is GitHub asking it to stop -- so nothing is
    # preserved by leaving it while the runner slot and the CPU stay held. The
    # Listener is NOT touched: a Worker exiting is an ordinary event it already
    # handles, so it finishes the cancellation and goes back to taking jobs.
    #
    # Everything between the decision and here -- the ownership proof and the
    # up-to-five-second re-confirmation -- is time in which the stuck Worker can
    # exit and the Listener can accept a queued job. That window used to matter
    # enormously, because ``kickstart -k`` named the SERVICE and would have
    # killed whatever it then contained; it does not matter now, because the pid
    # named here is not the pid a replacement Worker would have. What DOES still
    # matter is pid REUSE, and that is what the re-verification below answers:
    # the start instant captured when the Worker was proved stuck must still be
    # the start instant of that pid, or nothing is signalled at all.
    #
    # The two refusals treat the recorded observation DIFFERENTLY on purpose. A
    # RECYCLED pid PROVES the process the evidence was about is gone, so that
    # evidence is stale and is cleared. An UNREADABLE start proves nothing either
    # way, so it is kept -- the loop itself WAS observed twice this tick, and the
    # next tick re-derives the pid, the loop and the identity before it can
    # signal anything.
    _verify_proc_identity "$stuck_worker_identity"
    case $? in
      1)
        log "${name}: ${_IDENTITY_ERR} — NOT signalling it; this tick healed nothing here and cannot confirm what became of the stuck Worker (integrity error)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        _forget_cancellation_record "$dir"
        continue
        ;;
      2)
        log "${name}: ${_IDENTITY_ERR} — cannot confirm the pid still names the Worker this tick proved stuck, so nothing is signalled (fail-safe, integrity error)"
        integrity_failed=$((integrity_failed + 1))
        integrity_runners="${integrity_runners}${integrity_runners:+ }${name}"
        continue
        ;;
    esac
    if [[ -z "$_IDENTITY_LIVE_PIDS" ]]; then
      log "${name}: the Worker that was stuck (pid(s) ${stuck_worker_pids:-<none>}) has exited — the runner recovered on its own, nothing to terminate"
      _forget_cancellation_record "$dir"
      continue
    fi
    log "${name}: Worker pid(s) ${_IDENTITY_LIVE_PIDS} are still the process(es) stuck on cancellation of job ${loop_guid} — terminating them (SIGTERM, then SIGKILL) and leaving the Listener running"
    if _terminate_stuck_worker "$_IDENTITY_LIVE"; then
      _forget_cancellation_record "$dir"
      healed=$((healed + 1))
      log "${name}: the stuck Worker is gone; the Listener was never signalled and takes the next job itself"
    else
      log "${name}: could NOT terminate the stuck Worker: ${_KILL_ERR:-a signalled process is still running}${_KILL_SURVIVORS:+ (survivor pid(s): ${_KILL_SURVIVORS})} — that runner is still holding its slot, manual attention required"
      kill_failed=$((kill_failed + 1))
      kill_failed_runners="${kill_failed_runners}${kill_failed_runners:+ }${name}"
    fi
    continue
  fi

  log "${name}: launchd job ${label} is loaded but its Listener is dead — relaunching (kickstart)"
  kick_err="$(mktemp)"
  if launchctl kickstart "gui/${UID_NUM}/${label}" >/dev/null 2>"$kick_err"; then
    _forget_cancellation_record "$dir"
    healed=$((healed + 1))
    log "${name}: kickstart issued"
  else
    krc=$?
    log "${name}: kickstart ${label} FAILED (rc=${krc}): $(_clip_file_for_log "$kick_err" 200) — needs manual attention"
    kick_failed=$((kick_failed + 1))
    failed_labels="${failed_labels}${failed_labels:+ }${label}"
  fi
  rm -f "$kick_err"
done <"$scan_out"
rm -f "$scan_out"

log "tick complete: checked=${checked} healed=${healed} kickstart_failed=${kick_failed} terminate_failed=${kill_failed} integrity_failed=${integrity_failed}"
# THREE INDEPENDENT "runner still OFFLINE" verdicts, each surfaced in the exit
# status so exit-status monitoring never reads a masked failure as success. Every
# runner was still processed above — these are post-run verdicts, not early exits
# — so one failure never blocks healing the rest. Every summary is logged; the
# exit code reports a REFUSED MUTATION (exit 3 — a kickstart launchd refused, or
# a stuck Worker that could not be terminated) first, then runner-scoped
# INTEGRITY errors (exit 4), distinct codes so the watchdog can tell a mutation
# that was attempted and failed from a runner it could not evaluate at all.
if [[ "$kick_failed" -gt 0 ]]; then
  log "kickstart FAILED for ${kick_failed} runner(s): ${failed_labels} — still OFFLINE, manual attention required"
fi
if [[ "$kill_failed" -gt 0 ]]; then
  log "the stuck Worker could NOT be terminated on ${kill_failed} runner(s): ${kill_failed_runners} — each is still holding its slot with a job that cannot report, manual attention required"
fi
