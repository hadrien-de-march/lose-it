# shellcheck shell=bash
# ci-heartbeat.sh, part 8 of 10: sections 10c and 10d: the base-pool dispatch throttle and its export.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

if [[ "$base_should_pause" -eq 0 ]]; then
  # RESUME-first fail-safe: not throttling → restore paused runners. Each
  # maintenance outcome is tracked per-label: a runner is dropped from the
  # ledger ONLY when runner-maintain proves launchd, Listener, and the GitHub
  # session healthy. A TRANSIENT restart or verification failure
  # keeps the label in the ledger so the next 60s tick retries — never falsely
  # report a still-offline runner as resumed (#4659). A vanished plist can never
  # be relaunched, so it is dropped but surfaced LOUD.
  #
  # This branch also runs over the load limit: after the futility release, and when
  # ticks come so far apart that the thrash streak restarts. There, a start that
  # failed is tried again after 10 min. Each start proves that no other launchd job
  # owns the runner, one launchctl per loaded job (about 700 on the donor host), and
  # on a thrashing host its 30 s bound mostly cuts it before the proof ends: retried
  # at every tick it failed 189 times in twelve hours (2026-12-24) and fed the load
  # it was waiting out. Under the limit every tick tries, as before.
  base_resume_wait=0
  if [[ -s "$BASE_THROTTLE_PAUSED" && -s "$HB_DIR/.base-throttle-resume-failed-at" \
        && "${load1:-}" =~ ^[0-9]+(\.[0-9]+)?$ && "${load_limit:-0}" -gt 0 ]] \
     && (( 10#${load1%%.*} >= load_limit )); then
    # An unreadable, malformed or future stamp waits for nothing, and is said: the start is tried now.
    _bstamp_bad=""
    if ! _bfailed_at="$(cat "$HB_DIR/.base-throttle-resume-failed-at" 2>&1)"; then
      _bstamp_bad="cannot be read (${_bfailed_at})"
    elif [[ ! "$_bfailed_at" =~ ^[0-9]{1,11}$ ]]; then
      _bstamp_bad="holds '${_bfailed_at:0:40}', not a time in seconds"
    else
      _bfailed_for=$(( $(date +%s) - 10#$_bfailed_at ))
      (( _bfailed_for >= 0 )) || _bstamp_bad="is $(( -_bfailed_for ))s in the future"
      (( _bfailed_for < 0 || _bfailed_for >= 600 )) || base_resume_wait=$(( 600 - _bfailed_for ))
    fi
    [[ -z "$_bstamp_bad" ]] || problems+=("base-pool throttle: the time of the last failed start in ${HB_DIR}/.base-throttle-resume-failed-at ${_bstamp_bad} — the start is tried now, over the load limit, instead of 10 min after that failure")
  fi
  if [[ -e "$BASE_THROTTLE_PAUSED" && ! -f "$BASE_THROTTLE_PAUSED" ]]; then
    # Present but NOT a regular file (e.g. a directory left by a botched run). The
    # `-s`/`-r` guards below cannot catch this: a directory reports nonzero size
    # (`-s` true) and is readable (`-r` true), so it would fall through to the read
    # loop — where `while read < dir` opens the directory but reads ZERO labels
    # (EISDIR), and the empty-ledger `mv tmp dir/` then nests the temp file INSIDE
    # it with rc 0, silently leaving every paused runner offline with no failure
    # recorded. Refuse loudly before any read/rewrite.
    problems+=("base-pool throttle: paused-runner ledger ${BASE_THROTTLE_PAUSED} exists but is NOT a regular file (a directory or special file) — cannot read paused-runner labels, and the ledger rewrite would nest its temp INSIDE it; paused runners cannot be resumed. Remove/fix ${BASE_THROTTLE_PAUSED}")
  elif [[ -s "$BASE_THROTTLE_PAUSED" && ! -r "$BASE_THROTTLE_PAUSED" ]]; then
    # Present + non-empty but UNREADABLE (a permission fault while HB_DIR itself
    # stays writable). The `while read < ledger` below would OPEN-FAIL, read ZERO
    # labels, and the empty-ledger rewrite would then ERASE every paused-runner
    # retry record — stranding those runners offline with nothing left to resume
    # them. Distinguish this from a genuinely empty ledger (-s already proved it
    # non-empty): surface a loud problem and leave the ledger byte-for-byte
    # intact rather than blindly rewriting it.
    problems+=("base-pool throttle: paused-runner ledger ${BASE_THROTTLE_PAUSED} is present but UNREADABLE — cannot resume its runners or safely rewrite it; preserving the retry records (a blind rewrite of an unreadable ledger would erase every paused runner). Fix its permissions")
  elif [[ "${base_resume_wait:-0}" -gt 0 ]]; then
    problems+=("base-pool throttle: paused runner(s) still down: their last start failed and load ${load1} is over ${load_limit}, so the next try is in ${base_resume_wait}s, or at the first tick under the limit")
  elif [[ -s "$BASE_THROTTLE_PAUSED" ]]; then
    # Explicitly CHECK the read redirection opened (round-13 finding 4): a bare
    # `done < "$file"` never inspects whether the open succeeded, so a transient
    # open failure would read as an empty ledger and blindly rewrite it. Open on a
    # dedicated fd and fail loud if it does not; the `! -f`/`! -r` guards above
    # already reject the directory + unreadable cases, so this catches the residual
    # (e.g. a TOCTOU unlink between the guards and the open).
    if exec 9< "$BASE_THROTTLE_PAUSED"; then
    base_resumed=()
    base_still_down=()
    base_down_errs=()
    while IFS= read -r _blabel <&9; do
      [[ -n "$_blabel" ]] || continue
      _bplist="$LAUNCH_AGENTS/${_blabel}.plist"
      if [[ ! -e "$_bplist" ]]; then
        # `! -e` is TRUE both when the plist genuinely vanished AND when
        # LAUNCH_AGENTS is unsearchable/unreadable (an EACCES on the directory
        # makes stat report the named file as absent). Only a PROVEN-absent plist
        # — one whose parent directory we can actually search AND read — may drop
        # the label from base_still_down (its runner really is gone). An
        # INDETERMINATE stat must FAIL SAFE: KEEP the label so the next tick
        # retries and the atomic ledger rewrite cannot ERASE its only retry
        # record — otherwise a transient directory EACCES strands a paused runner
        # offline until manual intervention / reboot. Surface the ambiguity loudly.
        if [[ -d "$LAUNCH_AGENTS" && -x "$LAUNCH_AGENTS" && -r "$LAUNCH_AGENTS" ]]; then
          problems+=("base-pool throttle: paused runner ${_blabel} has NO plist at ${_bplist} (LAUNCH_AGENTS is searchable+readable, so the absence is PROVEN) — cannot auto-resume; re-install its LaunchAgent to restore capacity")
        else
          base_still_down+=("$_blabel")  # KEEP: absence UNPROVEN, do not erase its retry record
          base_down_errs+=("${_blabel}: plist stat INDETERMINATE — ${_bplist} reads as absent but ${LAUNCH_AGENTS} is not searchable+readable (dir -d/-x/-r probe failed); refusing to drop the label from the ledger on an unprovable absence")
        fi
        continue
      fi
      _bprog="$(_read_plist_program "$_bplist" 2>&1)"
      _bprog_rc=$?
      if [[ "$_bprog_rc" -ne 0 ]]; then
        # KEEP for the next tick. A bad plist cannot safely yield a runner
        # root/name, so never call maintenance with a guessed basename.
        base_still_down+=("$_blabel")
        base_down_errs+=("${_blabel}: $(printf '%s' "$_bprog" | tr '\n' ' ')")
        continue
      fi
      _broot="${_bprog%/bin/*}"; _broot="${_broot%/runsvc.sh}"
      _brunner_name="$(basename "$_broot")"
      if _berr="$(with_timeout 30 "$RUNNER_MAINTAIN" "$_brunner_name" start --timeout 0 --verify-timeout 20 2>&1)"; then
        base_resumed+=("$_blabel")
      else
        base_still_down+=("$_blabel")  # KEEP for next tick (may be transient)
        # Surface the ACTUAL drain-first maintenance error, not a bare
        # "transient" label. runner-maintain owns install, persistence,
        # launchd, Listener, and GitHub-session verification, so a failure here
        # names the postcondition that kept the runner offline — #4660/#4810.
        base_down_errs+=("${_blabel}: $(printf '%s' "${_berr:-<no stderr>}" | tr '\n' ' ')")
      fi
    done
    exec 9<&-
    # Rewrite the ledger with ONLY the runners still down (retry next tick), or
    # install an empty ledger when all resumed.  Build it beside the target and
    # atomically rename only after a checked complete write: a truncating or
    # partial I/O failure must leave the old retry ledger intact.
    base_ledger_tmp=""
    base_ledger_ready=0
    if base_ledger_tmp="$(mktemp "${HB_DIR}/.base-throttle-paused.tmp.XXXXXX" 2>/dev/null)"; then
      if [[ "${#base_still_down[@]}" -gt 0 ]]; then
        if base_ledger_err="$( { printf '%s\n' "${base_still_down[@]}" > "$base_ledger_tmp"; } 2>&1 )"; then
          base_ledger_ready=1
        fi
      elif base_ledger_err="$( { : > "$base_ledger_tmp"; } 2>&1 )"; then
        base_ledger_ready=1
      fi
      if [[ "$base_ledger_ready" -eq 1 ]]; then
        if ! base_ledger_err="$(mv "$base_ledger_tmp" "$BASE_THROTTLE_PAUSED" 2>&1)"; then
          base_ledger_ready=0
        fi
      fi
    else
      base_ledger_err="mktemp failed beside ${BASE_THROTTLE_PAUSED}"
    fi
    if [[ "$base_ledger_ready" -ne 1 ]]; then
      [[ -z "$base_ledger_tmp" ]] || rm -f "$base_ledger_tmp"
      problems+=("base-pool throttle: retry-ledger atomic rewrite FAILED: ${base_ledger_err:-<no stderr>} — preserved the previous ledger; resumed entries may be retried harmlessly next tick")
    fi
    if [[ "${#base_resumed[@]}" -gt 0 ]]; then
      remediations+=("base-pool throttle RESUMED ${#base_resumed[@]} ${HOST_CI_SLUG} base runner(s) [${base_resumed[*]}] — host load recovered to ${load1} (limit ${load_limit})")
    fi
    if [[ "${#base_still_down[@]}" -gt 0 ]]; then
      problems+=("base-pool throttle: ${#base_still_down[@]} paused runner(s) FAILED drain-safe restart — kept in ledger for the next retry; pool below full capacity. maintenance errors: ${base_down_errs[*]}")
      if ! _bstamp_err="$( { date +%s > "$HB_DIR/.base-throttle-resume-failed-at"; } 2>&1 )"; then
        problems+=("base-pool throttle: could not write ${HB_DIR}/.base-throttle-resume-failed-at (${_bstamp_err:-<no stderr>}) — the failed start is tried again at every tick instead of after 10 min")
      fi
    # No runner is down any more: the stamp of an earlier failure must not make the next pause wait.
    elif ! _bstamp_err="$(rm -f "$HB_DIR/.base-throttle-resume-failed-at" 2>&1)"; then
      problems+=("base-pool throttle: could not remove ${HB_DIR}/.base-throttle-resume-failed-at (${_bstamp_err:-<no stderr>}) — the first start after the next pause may wait up to 10 min for a failure that is over")
    fi
    else
      problems+=("base-pool throttle: cannot OPEN paused-runner ledger ${BASE_THROTTLE_PAUSED} for reading (the redirection failed after the regular-file + readable guards) — its runners cannot be resumed or the ledger safely rewritten this tick; leaving it intact")
    fi
  fi
else
  # PAUSE at most ONE idle consumer base runner, never below the floor. base_running
  # counts LIVE listeners only (a paused runner is booted out, so it drops out
  # of the count and the floor is measured against real remaining capacity).
  base_running=0
  base_pause_label=""
  base_pause_runner=""
  # UNIQUE runner ROOTS counted so far this tick (round-18 HIGH). Several own-repo
  # plists can resolve to the SAME runner root — hence the SAME live Listener PID —
  # so counting per-PLIST inflates base_running: three duplicate plists over ONE idle
  # runner read as 3, the floor check passes on a phantom surplus, and §10c stops the
  # ONLY live runner, stalling the pool. bash 3.2 has no associative arrays, so the
  # roots are deduped with an explicit membership scan below.
  base_seen_roots=()
  for _bp in "$LAUNCH_AGENTS"/actions.runner.${HOST_CI_REPO//\//-}.*.plist; do
    [[ -e "$_bp" ]] || continue
    # Exclude burst plists by matching the burst-plist LABEL shape against the
    # plist BASENAME — NOT the full absolute path (round-14 MEDIUM 2). A bare
    # `case "$_bp" in *"${BURST_PREFIX}"*)` tested the burst prefix against the
    # whole path, so a directory component that merely contained the slug (e.g.
    # a `/Users/<slug>-temp-admin` home) silently skipped EVERY base plist,
    # blinding this throttle. `${_bp##*/}` is the basename; the pattern mirrors
    # §10's own burst-plist enumeration glob so the exclusion can never drift.
    case "${_bp##*/}" in actions.runner."${HOST_CI_REPO//\//-}"."${BURST_PREFIX}"*) continue ;; esac
    _blabel="$(basename "$_bp" .plist)"
    if ! _bprog="$(_read_plist_program "$_bp" 2>&1)"; then
      problems+=("base-pool throttle: ${_bprog} — cannot count or select ${_blabel}")
      continue
    fi
    _broot="${_bprog%/bin/*}"; _broot="${_broot%/runsvc.sh}"
    # A base runner counts toward capacity only if its Listener is proven LIVE.
    # capture_cmd separates pgrep rc=1 (no match — a genuinely absent listener,
    # skip as before) from rc>1 (fatal: bad pattern, resource exhaustion). The
    # old `|| continue` treated a fatal error as an absent listener, silently
    # under-counting the pool and mis-driving the pause/floor logic below. The
    # trailing boundary (end-of-arg or whitespace) stops a `Runner.Listener.log`
    # tail from counting as a live listener and inflating the running-pool count.
    capture_cmd pgrep -f "$(ere_escape "$_broot")/bin/Runner\.Listener($|[[:space:]])"
    if [[ "$CAP_RC" -eq 1 ]]; then
      continue  # no live Listener — skip (existing behavior)
    elif [[ "$CAP_RC" -ne 0 ]]; then
      problems+=("base-pool throttle: Listener liveness probe FAILED for ${_blabel} (pgrep rc=${CAP_RC}: ${CAP_ERR:-<no stderr>}) — cannot verify the pool; skipping without counting or pausing it")
      continue
    fi
    # DEDUP by runner ROOT (round-18 HIGH): a runner backed by several plists shares
    # ONE Listener PID, so count — and consider for pause — each unique root EXACTLY
    # once. A root already counted this tick is skipped entirely: never re-counted
    # into base_running (which would defeat the floor and let this throttle stop the
    # last live runner), never re-selected for pause.
    _bseen=0
    for _bsr in ${base_seen_roots[@]+"${base_seen_roots[@]}"}; do
      if [[ "$_bsr" == "$_broot" ]]; then _bseen=1; break; fi
    done
    if [[ "$_bseen" -eq 1 ]]; then
      continue
    fi
    base_seen_roots+=("$_broot")
    base_running=$(( base_running + 1 ))
    # Already-paused check: capture_cmd branches on grep's rc so an
    # existing-but-UNREADABLE ledger cannot masquerade as "label not present".
    # rc=0 = already paused (skip); rc=1 = not present (proceed to idle gate);
    # rc>1 = a read/IO error — we can no longer prove this runner is not already
    # paused, so surface a loud problem and skip SELECTION (a blind re-select
    # would double-pause / over-drain). The runner still counts as running above.
    if [[ -f "$BASE_THROTTLE_PAUSED" ]]; then
      capture_cmd grep -qxF "$_blabel" "$BASE_THROTTLE_PAUSED"
      if [[ "$CAP_RC" -eq 0 ]]; then
        continue  # already paused (listener somehow alive) — never re-select
      elif [[ "$CAP_RC" -gt 1 ]]; then
        problems+=("base-pool throttle: cannot read paused-runner ledger ${BASE_THROTTLE_PAUSED} (grep rc=${CAP_RC}: ${CAP_ERR:-<no stderr>}) — cannot confirm ${_blabel} is not already paused; skipping pause selection this tick")
        continue
      fi
    fi
    # idle = NO live Runner.Worker under this runner root. Pick the first idle.
    # The Listener lives in ``bin/`` but a self-updated runner spawns its Worker
    # from a VERSIONED sibling dir (``bin.2.335.1/Runner.Worker``, not
    # ``bin/Runner.Worker``). Match ``bin`` + any non-slash suffix or a busy
    # runner reads as idle and gets stopped MID-JOB — killing the in-flight
    # job with a "lost communication" failure and violating the "NEVER pauses a
    # BUSY runner" invariant this block promises (2026-07-13: #4699 pytest-targeted
    # + agent-review died this way; the throttle churned mac-2..5 for hours).
    if [[ -z "$base_pause_label" ]]; then
      # idle-gate probe: capture_cmd distinguishes pgrep rc=1 (no live Worker —
      # genuinely idle, selectable) from rc>1 (fatal). The old `! pgrep` form read
      # a fatal error as idle, which could pause a BUSY runner MID-JOB on its
      # UNKNOWN Worker state. rc=0 (a live Worker) means BUSY — never selectable.
      # The trailing boundary (end-of-arg or whitespace, the real argv is
      # `.../Runner.Worker spawnclient ...`) stops a `Runner.Worker.log` tail from
      # reading as a live Worker.
      capture_cmd pgrep -f "$(ere_escape "$_broot")/bin[^/]*/Runner\.Worker($|[[:space:]])"
      if [[ "$CAP_RC" -eq 1 ]]; then
        base_pause_label="$_blabel"
        base_pause_runner="$(basename "$_broot")"
      elif [[ "$CAP_RC" -ne 0 ]]; then
        problems+=("base-pool throttle: Worker idle probe FAILED for ${_blabel} (pgrep rc=${CAP_RC}: ${CAP_ERR:-<no stderr>}) — cannot prove the runner idle; refusing to select it for pause")
      fi
    fi
  done
  if [[ -n "$base_pause_label" && "$base_running" -gt "$BASE_THROTTLE_FLOOR" ]]; then
    # The pgrep above is only candidate selection. runner-maintain is the
    # authoritative race-free gate: it freezes the Listener, probes the Worker
    # again while no new job can be accepted, and refuses the stop if a Worker
    # appeared. This prevents the 2026-07-15 race where raw launchctl bootout
    # canceled select-lanes after GitHub assigned it between the idle probe and
    # service mutation. --timeout 0 means never wait on or signal a live job.
    # Write-ahead ledger: runner-maintain can return non-zero when its stop
    # verification expires just before launchd finishes unloading the service.
    # Recording the target before mutation guarantees that the recovery branch
    # retries a verified start even when the stop outcome is uncertain. Refuse
    # the mutation entirely if persistence fails; an untracked stop could strand
    # pool capacity indefinitely (#4810).
    base_clock_failed=0
    # Stamp when the FIRST runner of this throttle episode was paused, so the
    # futility bound above measures the episode rather than the newest pause —
    # re-stamping on every one-per-tick pause would let a slow drip reset the
    # bound forever.
    if [[ ! -s "$BASE_THROTTLE_PAUSED" ]]; then
      # REFUSE the pause if the clock cannot be started: a runner stopped without
      # a stamp can never be released by the futility bound. The refusal skips
      # the ledger append AND the stop below via base_clock_failed.
      #
      # Clear any stale stamp FIRST, then VERIFY the removal: a timestamp left
      # from a previous episode would make a FAILED write below look successful,
      # and the release would then be timed from the OLD epoch. Absence is
      # PROVEN by the -e probe, not assumed from a suppressed rm, and the rm's
      # own stderr is kept so the refusal names the OS cause.
      _stamp_rm_err="$( { rm -f "$BASE_THROTTLE_PAUSED_AT"; } 2>&1 | tr '\n' ' ' )"
      if [[ -e "$BASE_THROTTLE_PAUSED_AT" ]]; then
        problems+=("base-pool throttle: REFUSED to pause ${base_pause_label} — the previous futility stamp at ${BASE_THROTTLE_PAUSED_AT} could not be removed, so a fresh clock cannot be proven and a stale epoch could silently time the release. rm error: ${_stamp_rm_err:-<none reported>}. Remove it by hand and check permissions on ${HB_DIR}")
        base_clock_failed=1
      else
        # Check the WRITE's own status AND the result: a zero rc that produced
        # no file is still a failure.
        _clock_write_err=""
        _clock_write_ok=1
        if ! _clock_write_err="$( { date +%s > "$BASE_THROTTLE_PAUSED_AT"; } 2>&1 | tr '\n' ' ' )"; then
          _clock_write_ok=0
        fi
        if [[ "$_clock_write_ok" -eq 0 || ! -s "$BASE_THROTTLE_PAUSED_AT" ]]; then
          problems+=("base-pool throttle: REFUSED to pause ${base_pause_label} because its futility clock could not be written at ${BASE_THROTTLE_PAUSED_AT} — without it the release can never be timed and the runner would stay stopped indefinitely. Write error: ${_clock_write_err:-<none; the write produced no stderr>}")
          base_clock_failed=1
        fi
      fi
    fi
    if [[ "$base_clock_failed" -eq 1 ]]; then
      : # refusal already reported; do NOT append to the ledger or stop anything
    elif ! printf '%s\n' "$base_pause_label" >> "$BASE_THROTTLE_PAUSED"; then
      problems+=("base-pool throttle: REFUSED to pause ${base_pause_label} because its auto-resume ledger could not be persisted at ${BASE_THROTTLE_PAUSED}")
    elif _pause_err="$(with_timeout 20 "$RUNNER_MAINTAIN" "$base_pause_runner" stop --timeout 0 --verify-timeout 10 2>&1)"; then
      remediations+=("host THRASHING (load ${load1} > ${load_limit}) for ${thrash_ticks} ticks, no burst runners left — paused IDLE ${HOST_CI_SLUG} base runner ${base_pause_label} so GitHub queues the excess (base-pool dispatch throttle; ${base_running} live > floor ${BASE_THROTTLE_FLOOR}). Auto-resumes on recovery; kill-switch ${GOVERNOR_DISABLED_FLAG}.")
    else
      problems+=("base-pool throttle: drain-safe pause did not verify for ${base_pause_label}; stop outcome is uncertain, so the runner is kept in the auto-resume ledger for a verified next-tick recovery. maintenance error: $(printf '%s' "${_pause_err:-<no stderr>}" | tr '\n' ' ')")
    fi
  fi
fi

# ── 10d. Durable export of the base-pool throttle state ─────────────
# §10c deliberately drains the base pool under sustained thrash, and lanes on a
# paused runner die as `cancelled` with ZERO failed jobs — exactly the CI
# janitor's rerun trigger. Rerunning then adds the very load that caused the
# pause (a feedback loop measured on the donor: three attempts in eight minutes).
# This publishes "the pool is drained ON PURPOSE right now" under a stable
# contract, so the janitor can DEFER a rerun instead of feeding it.
#
# CONTRACT (scripts/ci-janitor-sweeps.sh parses it; do not reformat), one line:
#     v1|<state>|<paused_count>|<written_epoch>|<load1>|<load_limit>
#   state is `paused` (>=1 runner held offline by §10c) or `clear`.
# WRITTEN EVERY TICK, on both branches, so the file's AGE means something: a
# reader treats a stale file as NO information, never as a live pause, so a
# dead heartbeat can never strand every head behind a pause it no longer owns.
# NEVER fails the tick: a write failure is a loud problem, not an abort.
BASE_THROTTLE_STATE_FILE="$HB_DIR/base-throttle-state"
_bt_state="clear"
_bt_paused_count=0
if [[ -s "$BASE_THROTTLE_PAUSED" ]]; then
  _bt_state="paused"
  # `awk NF`, not `wc -l`: the ledger's last line may lack a newline. Stderr is
  # captured so an unreadable ledger is named rather than published as 0.
  if ! _bt_paused_count="$(awk 'NF{c++} END{print c+0}' "$BASE_THROTTLE_PAUSED" 2>&1)"; then
    problems+=("base-pool throttle: could not COUNT the paused-runner ledger at ${BASE_THROTTLE_PAUSED} ($(printf '%s' "$_bt_paused_count" | tr '\n' ' ')) — the exported throttle state says 'paused' with a count of 0; the pause itself is unaffected")
    _bt_paused_count=0
  fi
fi
# A temp file BESIDE the target plus an atomic rename, so a concurrent janitor
# read never sees a half-written line (and never concludes `clear` from one).
_bt_tmp="${BASE_THROTTLE_STATE_FILE}.$$.tmp"
if ! _bt_err="$( { printf 'v1|%s|%s|%s|%s|%s\n' \
      "$_bt_state" "$_bt_paused_count" "$(date +%s)" "${load1}" "${load_limit}" > "$_bt_tmp"; } 2>&1 )"; then
  problems+=("base-pool throttle: could not WRITE the throttle-state export ${_bt_tmp} ($(printf '%s' "$_bt_err" | tr '\n' ' ')) — the CI janitor cannot see that this pool is deliberately drained and will keep rerunning into it. Check permissions and free space on ${HB_DIR}")
  rm -f "$_bt_tmp"
elif ! _bt_err="$(mv -f "$_bt_tmp" "$BASE_THROTTLE_STATE_FILE" 2>&1)"; then
  problems+=("base-pool throttle: wrote ${_bt_tmp} but could not RENAME it onto ${BASE_THROTTLE_STATE_FILE} ($(printf '%s' "$_bt_err" | tr '\n' ' ')) — the CI janitor will read a STALE state (or none). Check permissions on ${HB_DIR}")
  rm -f "$_bt_tmp"
fi

# ── 11. Phantom-busy runner reconciler (frees dead-runner-held slots) ─
# The run-level self-heal surface (sweeps 1-4, host fallback, supersede-cancel,
# #4967) all act on RUNS. None frees a RUNNER: when a base runner's Listener
# dies mid-job — or its Worker crashes and the Listener cannot recover the
# session — GitHub keeps the runner marked .busy=true with a job leased to a
# process that no longer exists. The janitor force-cancels the stuck RUN after
# job_stale (75m PR / 150m Main), but GitHub still shows the RUNNER busy, so its
# dispatch SLOT stays dead capacity until a human kickstarts it. §1 only DETECTS
# a down listener (detect-only); §10c only pauses IDLE runners under thrash.
# This pass reconciles GitHub's per-runner .busy against the local Runner.Worker
# reality and kickstarts the offending runner to release the slot.
#
# Signal — must hold for >=PHANTOM_THRESHOLD consecutive 60s ticks. A healthy
# runner spawns its Worker within seconds of accepting a job lease and holds it
# for the whole job, so a multi-minute "busy with no Worker" window is only ever
# a dead session, never the accept->spawn or finish->clear transition:
#   GitHub .busy==true for a consumer base runner AND no live Runner.Worker under
#   its runner root (VERSIONED bin dir: bin.<ver>/Runner.Worker, not literal
#   bin/ — a self-updated runner spawns its Worker from bin.<ver>/, so a literal
#   bin/ match would read a busy runner as idle and false-kick it: the 2026-07-13
#   #4699 job-kill class).
# Remediation: runner-maintain <dir> kickstart --timeout 0 — drain-first; if a
# Worker raced in between the probe and the kick, --timeout 0 REFUSES rather than
# wait on or signal it, so an in-flight job is never touched. The freed job
# re-queues and the §9-guaranteed janitor retriggers any runless head. The
# per-runner tick counter resets after every attempt (backoff — never
# kickstart-spams a runner GitHub still reports busy).
#
# SAFETY (pinned by test_ci_heartbeat_governor.py §11 block):
#  * THIS repo's base runners ONLY — enumerated from its own plists with
#    the burst prefix excluded (§10/§10b own burst; sibling pools are
#    different owners and never globbed here).
#  * NEVER kickstarts a runner with a live Runner.Worker (pre-gate + --timeout 0).
#  * A runners-API fetch failure, an unreadable runner root/.runner, or a
#    Worker-probe enumeration error is a LOUD problem — never a silent skip that
#    could hide a phantom slot, and never a false kick on a runner whose Worker
#    state we could not read.
PHANTOM_DIR="$HB_DIR/.phantom-busy-ticks"
