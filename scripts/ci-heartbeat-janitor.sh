# shellcheck shell=bash
# ci-heartbeat.sh, part 6 of 10: sections 9 to 10: off-pool janitor, gh cache daemon, burst-runner governor.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

if [[ "$ports_used_ok" -eq 1 && "$port_range_ok" -eq 1 && "$tw_local_ok" -eq 1 && "$headroom" -lt 6000 && "$tw_local" -gt 3000 ]]; then
  if [[ ! -f "$ASSASSIN" ]]; then
    problems+=("IPv4 loopback-reclaim helper MISSING at ${ASSASSIN} — cannot auto-reclaim TIME_WAIT corpses (headroom ${headroom} <6000, ${tw_local} loopback TIME_WAIT); the scripts template group must ship reclaim-loopback-timewait.py next to ci-heartbeat.sh")
  else
    if ! now_epoch="$(_now_epoch_checked)"; then
      problems+=("loopback-reclaim cooldown SKIPPED: ${now_epoch} — cannot time-anchor the cooldown this tick, so the background TIME_WAIT reclaim is deferred")
    elif ! last_epoch="$(read_cooldown_stamp "$assassin_stamp" 2>&1)"; then
      problems+=("loopback-reclaim cooldown probe FAILED: ${last_epoch} — refusing background reclaim this tick")
    else
      if [[ "$last_epoch" -gt "$now_epoch" ]]; then
        problems+=("loopback-reclaim cooldown stamp ${assassin_stamp} is in the FUTURE (${last_epoch} > now ${now_epoch}: clock rollback or corruption) — treating as expired and re-running the self-heal to re-stamp")
        last_epoch=0
      fi
      if (( now_epoch - last_epoch > 600 )); then
        # Launch the reclaim helper and CONFIRM it actually started (round-11
        # finding 1) BEFORE stamping the cooldown + recording the remediation. The
        # bare fire-and-forget `( nohup python3 ... & )` returns 0 even when the exec
        # or the log redirect fails immediately, so an unconfirmed launch would
        # record a FALSE repair and stamp a 10-min cooldown that SUPPRESSES the next
        # reclaim attempt during low port headroom. Verify (a) the log opens for
        # append, (b) any marker left by an earlier reclaim can be cleared, and
        # (c) the reclaim RECORDS ITS OWN START in that marker — an event the
        # reclaim emits, not a `ps` sample taken at a wall-clock instant a loaded
        # host can miss (hstack#1520). The reclaim itself stays ASYNCHRONOUS; only
        # the bookkeeping is gated on a confirmed start. On a launch failure:
        # surface loud and do NOT stamp the cooldown, so the next tick retries.
        _tw_log="$HB_DIR/.tw-assassin.log"
        _tw_started="$HB_DIR/.tw-assassin.started"
        _tw_launched=0
        if ! _tw_open_err="$( { : >> "$_tw_log"; } 2>&1 )"; then
          problems+=("loopback-reclaim: cannot open ${_tw_log} for append: ${_tw_open_err:-<no stderr>} — refusing to launch; cooldown NOT stamped so the next tick retries")
        elif ! _tw_clear_err="$( { rm -f "$_tw_started"; } 2>&1 )" || [[ -e "$_tw_started" ]]; then
          problems+=("loopback-reclaim: cannot clear the previous start marker ${_tw_started}: ${_tw_clear_err:-it is still present after rm -f} — a stale marker would acknowledge a launch that never ran; refusing to launch; cooldown NOT stamped so the next tick retries")
        else
          # Capture the launched pid DIRECTLY from $! (round-14 MEDIUM 1): a failed
          # pid-file write is no longer possible, and a stale read-only pidf can no
          # longer make an unrelated live process read as a running reclaim. nohup
          # execs in place, so $! is also the pid the reclaim records for itself.
          nohup python3 "$ASSASSIN" 45 --started-marker "$_tw_started" >> "$_tw_log" 2>&1 &
          _tw_pid=$!
          _tw_start_rc=1
          TW_START_REASON="\$! captured no pid ('${_tw_pid:-<none>}')"
          if [[ "$_tw_pid" =~ ^[0-9]+$ ]]; then
            _await_tw_reclaim_start "$_tw_pid" "$_tw_started"
            _tw_start_rc=$?
          fi
          case "$_tw_start_rc" in
            0) _tw_launched=1 ;;
            1) problems+=("loopback-reclaim: background reclaim never started — ${TW_START_REASON} (immediate launch/redirect/interpreter failure; see ${_tw_log}) — cooldown NOT stamped so the next tick retries") ;;
            *) problems+=("loopback-reclaim: background reclaim start INDETERMINATE — ${TW_START_REASON} — cannot confirm the reclaim started OR failed; cooldown NOT stamped so the next tick retries") ;;
          esac
        fi
        if [[ "$_tw_launched" -eq 1 ]]; then
          if ! _cd_err="$(write_cooldown_stamp "$assassin_stamp" "$now_epoch" 2>&1)"; then
            problems+=("loopback-reclaim cooldown: ${_cd_err} — a reclaim was launched and its start confirmed but its cooldown could not be recorded; it may relaunch next tick")
          else
            remediations+=("port headroom ${headroom} <6000 with ${tw_local} loopback TIME_WAIT corpses — launched loopback-TIME_WAIT reclaim (root-free, start confirmed by the reclaim itself); result in .tw-assassin.log")
          fi
        fi
      fi
    fi
  fi
fi

if [[ "$ports_used_ok" -eq 1 && "$netstat_ok" -eq 1 && "$port_range_ok" -eq 1 && "$headroom" -lt 4000 ]]; then
  top_remote="$(awk '$NF=="TIME_WAIT"{print $5}' <<<"$netstat_out" | sed 's/\.[0-9]*$//' | sort | uniq -c | sort -rn | head -1 | awk '{print $2" x"$1}')"
  problems+=("IPv4 ephemeral-port EXHAUSTION imminent: ${ports_used}/${port_ceiling} local ports used (headroom ${headroom} <4000); ${tw_total} TIME_WAIT, top remote ${top_remote}. tw-assassin auto-reclaims loopback; if headroom keeps falling the corpses are external-endpoint (wedged reaper) — reboot is the only full clear, see memory ipv4-port-exhaustion-masked-by-ipv6")
fi

# ── 9. Off-pool CI janitor loaded? (self-heal) ──────────────────────
# The off-pool CI janitor (<label-prefix>ci-janitor-fallback) reaps superseded/queued
# runs DIRECTLY on the host so pool saturation can't starve the reaper (the
# on-runner ci-janitor.yml queues 15-30min behind the very waste it removes).
# It went SILENTLY DEAD across the 2026-07-07 reboot — unloaded, not
# rescheduled — and left 4 days of unreaped waste that fed the 2026-07-11
# load-167 thrash. This tick GUARANTEES it is loaded again within 60s of any
# silent death: if the launchd domain has no such label, re-bootstrap it.
JANITOR_LABEL="${HOST_CI_LABEL_PREFIX}ci-janitor-fallback"
JANITOR_PLIST="$LAUNCH_AGENTS/${JANITOR_LABEL}.plist"
JANITOR_INSTALLER="$SCRIPT_DIR/install-host-janitor.sh"
# Distinguish "janitor CONFIRMED not loaded" (bootstrap it) from ANY other
# launchctl-print failure (permission/domain error). Treating every probe
# failure as "absent" would bootstrap/install over an unknown launchd state.
# Mirror the installer bootout fix: the not-loaded case is ESRCH (rc 3) and/or
# a "No such process"/"Could not find service" message; everything else is a
# loud problem that names the stderr and mutates NOTHING.
janitor_print_err="$(launchctl print "gui/$(id -u)/${JANITOR_LABEL}" 2>&1)" && janitor_print_rc=0 || janitor_print_rc=$?
janitor_absent=0
if [[ "$janitor_print_rc" -ne 0 ]]; then
  case "${janitor_print_rc}:${janitor_print_err}" in
    3:*|*"No such process"*|*"no such process"*|*"Could not find service"*|*"could not find service"*)
      janitor_absent=1
      ;;
    *)
      problems+=("${JANITOR_LABEL} launchctl print probe FAILED (rc=${janitor_print_rc}: $(printf '%s' "${janitor_print_err:-<no stderr>}" | tr '\n' ' ')) — NOT the confirmed not-loaded case (permission/domain error?); refusing to bootstrap/install over an unknown launchd state")
      ;;
  esac
fi
if [[ "$janitor_absent" -eq 1 ]]; then
  if [[ -f "$JANITOR_PLIST" ]]; then
    if _jb_err="$(launchctl bootstrap "gui/$(id -u)" "$JANITOR_PLIST" 2>&1)"; then
      remediations+=("re-bootstrapped ${JANITOR_LABEL} — off-pool CI janitor was NOT loaded (silent death stops superseded-run reaping; see 2026-07-07 4-day outage)")
    else
      problems+=("${JANITOR_LABEL} not loaded and bootstrap FAILED ($(printf '%s' "${_jb_err:-<no stderr>}" | tr '\n' ' ')) — CI janitor is off-pool-dead; run ${JANITOR_INSTALLER}")
    fi
  elif [[ -x "$JANITOR_INSTALLER" ]]; then
    # Keep the installer's own output: resolver, permission, plist, and
    # launchctl failures are indistinguishable from a bare "installer FAILED".
    if _ji_out="$(bash "$JANITOR_INSTALLER" 2>&1)"; then
      remediations+=("ran install-host-janitor.sh — ${JANITOR_LABEL} plist was missing and the janitor was not loaded")
    else
      problems+=("${JANITOR_LABEL} not loaded, plist missing, and installer FAILED: $(printf '%s' "${_ji_out:-<no output>}" | tail -1 | tr '\n' ' ') — inspect ${JANITOR_INSTALLER}")
    fi
  else
    problems+=("${JANITOR_LABEL} not loaded and neither plist (${JANITOR_PLIST}) nor installer (${JANITOR_INSTALLER}) present — CI janitor cannot be auto-revived")
  fi
fi

# ── 9b. gh API cache daemon running? (self-heal) ────────────────────
# `scripts/gh-cached` fronts every automated `gh` call (agent-review, the own-PR
# daemons, the codex_own_pr modules) with a local cache + shared-budget guard.
# Unlike §9's janitor it is NOT a launchd job — gh-cache-daemon.sh starts it as a
# plain background process — so nothing reschedules it after a crash or reboot,
# and nothing notices: callers fall through to bare `gh` and the shared GitHub
# token bucket drains at full rate. Measured on a consumer host 2026-07-29: the
# daemon ran for one repo and had NEVER been started for another, whose agents
# had been calling the API uncached for an unknown period. `gh-cached` also
# starts the daemon on demand; this tick revives it within 60s even when nothing
# issues a `gh` call, and REPORTS each revival, so a daemon that keeps dying
# shows up as a pattern in the heartbeat log (as the one-tick lifetime of
# hstack#2203 did) rather than as silent, permanent cache loss.
#
# `--repo` is mandatory: with no override the manager keys its socket/pid on the
# repo it resolves from $PWD, and this LaunchAgent's working directory is not
# the checkout, so an unqualified call would supervise a DIFFERENT key than the
# one this repo's `gh` calls use — a green tick over a dead daemon. The repo is
# HOST_CI_REPO_ROOT, the same checkout the manager path is derived from.
# Cheap by construction: `status` is a pid-file liveness check, no API call.
#
# Only the manager's documented absence — rc=1 AND its own `NOT RUNNING` line —
# confirms the daemon is gone. Any other failure (rc=1 from an unresolvable repo,
# a missing gh_cache_proxy.py or no Python 3.12+; any other rc) is a BROKEN
# PROBE, not a verdict: it is reported with its rc and output even when the
# follow-up start succeeds (hstack#2239), or the log would claim a revival while
# hiding why the probe failed. The start still runs: it is idempotent (an
# already-running daemon answers `already running`, rc=0).
GH_CACHE_MANAGER="$SCRIPT_DIR/gh-cache-daemon.sh"
GH_CACHE_REPO="$HOST_CI_REPO_ROOT"
if [[ -x "$GH_CACHE_MANAGER" ]]; then
  gh_cache_status_out="$(bash "$GH_CACHE_MANAGER" status --repo "$GH_CACHE_REPO" 2>&1)"
  gh_cache_status_rc=$?
  gh_cache_probe_broken=0
  if [[ "$gh_cache_status_rc" -ne 0 ]]; then
    if [[ "$gh_cache_status_rc" -ne 1 || "$gh_cache_status_out" != *"gh-cache-daemon: NOT RUNNING"* ]]; then
      gh_cache_probe_broken=1
      problems+=("gh API cache status probe FAILED UNEXPECTEDLY for ${GH_CACHE_REPO}: '${GH_CACHE_MANAGER} status --repo ${GH_CACHE_REPO}' exited rc=${gh_cache_status_rc} (expected rc=0 RUNNING or rc=1 NOT RUNNING): $(printf '%s' "${gh_cache_status_out:-<no output>}" | tr '\n' ' ' | cut -c1-400) — daemon liveness is UNCONFIRMED; a start was attempted anyway (see the start outcome reported alongside)")
    fi
    # CAPTURE the manager's own diagnostic: a start that fails BEFORE the daemon
    # launches (no Python 3.12+ on PATH, say) leaves no daemon log behind, so its
    # message is the only record of the cause.
    gh_cache_start_err="$(bash "$GH_CACHE_MANAGER" start --repo "$GH_CACHE_REPO" 2>&1)"
    gh_cache_start_rc=$?
    if [[ "$gh_cache_start_rc" -eq 0 && "$gh_cache_probe_broken" -eq 1 ]]; then
      remediations+=("ran 'start' for the gh API cache daemon for ${GH_CACHE_REPO} after its status probe failed unexpectedly (reported as a problem); the manager answered: $(printf '%s' "${gh_cache_start_err:-<no output>}" | tr '\n' ' ' | cut -c1-400)")
    elif [[ "$gh_cache_start_rc" -eq 0 ]]; then
      remediations+=("started the gh API cache daemon for ${GH_CACHE_REPO} — it was NOT running, so every automated gh call in this repo was hitting the GitHub API uncached and uncounted against the shared budget")
    else
      problems+=("gh API cache daemon is NOT running for ${GH_CACHE_REPO} and '${GH_CACHE_MANAGER} start --repo ${GH_CACHE_REPO}' FAILED (rc=${gh_cache_start_rc}): $(printf '%s' "${gh_cache_start_err:-<no output>}" | tr '\n' ' ') — automated gh calls are burning the shared API budget uncached")
    fi
  fi
else
  problems+=("gh cache manager missing or not executable at ${GH_CACHE_MANAGER} — the gh API cache cannot be supervised; re-run hstack sync so scripts/gh-cache-daemon.sh is present")
fi

# ── 10. Burst-runner over-subscription governor ─────────────────────
# Root cause of the 2026-07-11 load-167 thrash: ephemeral burst runners
# (<slug>-temp-*, spun up by the bulk-ci skill) were never torn down and a reboot
# resurrected shelved ones — ~10 runners on a 16-core host melted it, jobs
# blew their timeout budgets, 15+ runs queued >10min. Burst runners are a NET
# LOSS on a thrashing host (this heartbeat's own §6 logic: jobs balloon past
# their timeouts). Policy: when the host is confirmed THRASHING for >=2
# consecutive ticks (2min — long past any transient spike), drain EVERY
# burst runner (tree-kill the listener so its worker+pytest children
# die now; bootout the launchd label; SHELF its plist so a reboot can't
# resurrect it). NEVER touches the sanctioned base pool (actions-runner*/mac-*).
# Killed jobs re-queue; the §9-guaranteed janitor retriggers the runless heads.
BURST_SHELF="$LAUNCH_AGENTS/.${HOST_CI_SLUG}-throttle-disabled"
THRASH_TICKS_FILE="$HB_DIR/.thrash-ticks"
# Time-anchor for the thrash streak. A bare consecutive-tick COUNT cannot tell a
# genuine 2-in-a-row streak (two 60s ticks) from a STALE pre-reboot/pre-freeze
# count that a single transiently-high post-gap tick would chain straight into
# the >=2 drain gate. Persist the epoch of the last high-load observation in a
# sidecar and, if that observation is older than THRASH_STALE_SECS (3x the 60s
# tick — long past any legitimate consecutive spacing), break the streak and
# start the count over so a stale count can never survive a gap or reboot.
THRASH_TS_FILE="$HB_DIR/.thrash-ticks-ts"
THRASH_STALE_SECS=180
# Neutralize a persisted thrash streak whose ZEROING update just failed to land
# (round-10 finding 4). A failed `echo 0 > THRASH_TICKS_FILE` leaves the PRIOR
# non-zero count + its still-fresh sidecar timestamp intact, so a later
# within-window thrashing tick would read that stale count, chain it to >=2, and
# enter the destructive burst-drain gate DESPITE the intervening non-thrashing
# observation. Drop BOTH the count file and its time-anchor sidecar so a stale
# count can neither survive nor read fresh next tick; each removal is loud on
# failure (a surviving count is the forbidden premature-drain direction).
_thrash_neutralize_stale_count() {
  local _ttn_err _ttnts_err
  # Do NOT gate the removal on `[[ -e ]]`: `[[ -e "$file" ]]` on an unsearchable
  # $HB_DIR returns FALSE (EACCES reads as "absent"), which would SKIP the rm and
  # silently LEAVE a stale non-zero count that a later within-window thrashing tick
  # could chain into the >=2 burst-drain gate without the intervening
  # non-thrashing observation. `rm -f` is a no-op (rc 0) on a genuinely absent
  # file but fails LOUD (rc!=0) when the file exists-but-unremovable OR its parent
  # dir cannot be searched — so dropping the `[[ -e ]]` guard distinguishes
  # confirmed-absent from cannot-determine and never leaves a usable stale count
  # unreported.
  if ! _ttn_err="$(rm -f "$THRASH_TICKS_FILE" 2>&1)"; then
    problems+=("thrash-ticks counter neutralize FAILED at ${THRASH_TICKS_FILE}: $(printf '%s' "${_ttn_err:-<no stderr>}" | tr '\n' ' ') — a stale non-zero count may survive a failed zeroing update and chain into the burst-drain gate without the >=2-tick confirmation")
  fi
  if ! _ttnts_err="$(rm -f "$THRASH_TS_FILE" 2>&1)"; then
    problems+=("thrash-ticks timestamp neutralize FAILED at ${THRASH_TS_FILE}: $(printf '%s' "${_ttnts_err:-<no stderr>}" | tr '\n' ' ') — a stale count could still read fresh next tick and chain into the burst-drain gate")
  fi
}
# Operator escape hatch: `touch $HB_DIR/.governor-disabled` to suspend the
# auto-drain (e.g. a deliberate bulk-ci burst on a host with real headroom that
# the 4x-core heuristic misreads). Detection/logging continue; only the drain
# is skipped, and the skip is surfaced so it can't be silently forgotten.
GOVERNOR_DISABLED_FLAG="$HB_DIR/.governor-disabled"
governor_thrashing=0
# load1-sanity guard: a non-numeric load1 (`sysctl -n vm.loadavg | awk` yielded
# empty or garbage — §6b already surfaces the load-probe failure) compares
# LEXICALLY greater than a numeric limit inside awk ("bogus" > "64" is true by
# string order), so it would set governor_thrashing and, after two ticks,
# TREE-KILL live burst runners though load was never established. Validate load1
# numeric up front — exactly as §6b guards its own load-vs-idle probe — and when
# it is not, refuse the thrash decision and, because every load-gated governor
# mutation below gates on governor_thrashing, all of them too. Surface it loud.
governor_load_ok=1
if ! [[ "$load1" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  governor_load_ok=0
  problems+=("burst-runner governor load probe FAILED: 1-min load '${load1}' (sysctl -n vm.loadavg) is empty/non-numeric — refusing the thrash decision and ALL load-gated governor mutations this tick (a non-numeric load must never actuate a destructive burst drain)")
fi
# Threshold-sanity guard: a bogus ncpu (empty → load_limit=0 from §6) would make
# `load > limit` true for any positive load and drain burst runners on an IDLE
# host. Never actuate a destructive drain on an unusable threshold.
if [[ "$governor_load_ok" -eq 1 && "$ncpu" =~ ^[0-9]+$ && "$load_limit" -gt 0 ]] \
   && awk -v l="$load1" -v lim="$load_limit" 'BEGIN {exit !(l > lim)}'; then
  governor_thrashing=1
fi
if [[ "${hb_dir_writable:-1}" -ne 1 ]]; then
  # round-14 HIGH 2/3: §0 found $HB_DIR unwritable — the thrash-streak counter can
  # be neither advanced nor neutralized this tick, so fail CLOSED. Force
  # thrash_ticks=0 (the drain gate requires >=2, so no burst drain / tree-kill can
  # fire) and DO NOT touch $THRASH_TICKS_FILE below (a failed neutralizing rm would
  # leave a reusable count). §0 already surfaced the unwritable-dir problem loudly.
  thrash_ticks=0
elif [[ "$governor_thrashing" -eq 1 ]]; then
  _tt_now="$(date +%s)"
  # Persisted-counter hygiene mirrors the §11 streak counters: raw text is
  # validated and base-10-normalized BEFORE arithmetic — a corrupt value like
  # '08' fed straight into $(( )) would abort EVERY tick as invalid octal and
  # never self-repair. Missing file is the benign first-tick state; an
  # unreadable or non-numeric file is surfaced, then repaired.
  _tt_raw=0
  if [[ -f "$THRASH_TICKS_FILE" ]]; then
    if ! _tt_raw="$(cat "$THRASH_TICKS_FILE" 2>&1)"; then
      problems+=("thrash-ticks counter ${THRASH_TICKS_FILE} is unreadable: $(printf '%s' "${_tt_raw:-<no stderr>}" | tr '\n' ' ') — treating as 0 (surfaced, not silent)")
      _tt_raw=0
    else
      if [[ ! "$_tt_raw" =~ ^[0-9]{1,9}$ ]]; then
        problems+=("thrash-ticks counter ${THRASH_TICKS_FILE} held non-numeric '${_tt_raw}' — reset to 0 (surfaced, not silent)")
        _tt_raw=0
      fi
    fi
  fi
  # Time-anchor the streak via the shared _streak_ts_fresh helper (round-7
  # finding 1 + round-8 finding 3 + round-9 finding 1). A stored count only
  # proves a CONSECUTIVE streak when the prior observation is recent AND not in
  # the future AND the CURRENT epoch is itself trustworthy; a non-numeric "now",
  # or a missing / unreadable / non-numeric / FUTURE-dated / stale sidecar, all
  # force the streak to restart, so neither a gap/reboot, a corrupt future
  # timestamp, NOR a bad `date +%s` can chain a stale count into the >=2 drain
  # gate on the first high tick. The helper now validates the "now" itself
  # (round-9 finding 1), so this call is NO LONGER pre-guarded on `$_tt_now`
  # numeric — a non-numeric now flows through the helper to RESET, never past it
  # to advance. Only surface when a REAL streak (count>0) is discarded — a fresh
  # count==0 needs no note. The non-numeric `date +%s` is also surfaced below.
  if [[ "$((10#$_tt_raw))" -gt 0 ]] \
     && ! _tt_stale_why="$(_streak_ts_fresh "$_tt_now" "$THRASH_TS_FILE" "$THRASH_STALE_SECS")"; then
    problems+=("thrash-ticks streak reset: ${_tt_stale_why} — a reboot/freeze/clock-corruption/non-numeric-now broke the consecutive streak so the persisted count $((10#$_tt_raw)) cannot chain into the burst-drain gate; starting over (surfaced, not silent)")
    _tt_raw=0
  fi
  thrash_ticks=$(( 10#$_tt_raw + 1 ))
  # Record this observation's time so the next tick can distinguish a genuine
  # consecutive streak from a stale count across a gap/reboot. A failed write
  # (or a non-numeric `date`) means the next tick sees no fresh timestamp and
  # treats the streak as stale (fail-safe toward NOT draining) — surface loud.
  if [[ "$_tt_now" =~ ^[0-9]+$ ]]; then
    if ! _tts_err="$( { echo "$_tt_now" > "$THRASH_TS_FILE"; } 2>&1 )"; then
      problems+=("thrash-ticks timestamp WRITE failed at ${THRASH_TS_FILE}: $(printf '%s' "${_tts_err:-<no stderr>}" | tr '\n' ' ') — the next tick cannot confirm a consecutive streak and will treat the count as stale")
    fi
  else
    problems+=("thrash-ticks timestamp probe FAILED: 'date +%s' returned non-numeric '${_tt_now}' — cannot time-anchor the thrash streak this tick")
  fi
else
  thrash_ticks=0
fi
# Persist the counter ONLY when $HB_DIR is writable (round-14 HIGH 2/3): under an
# unwritable dir this write (and any neutralize) would fail anyway, and the §0 gate
# already forced thrash_ticks=0 + surfaced the fault, so skip it (a `&&`-guard, not a
# wrapping if/fi, so the persisted-block slice boundary is unchanged) rather than emit
# a duplicate write-failure problem every tick.
if [[ "${hb_dir_writable:-1}" -eq 1 ]] && ! _ttw_err="$( { echo "$thrash_ticks" > "$THRASH_TICKS_FILE"; } 2>&1 )"; then
  problems+=("thrash-ticks counter WRITE failed at ${THRASH_TICKS_FILE}: $(printf '%s' "${_ttw_err:-<no stderr>}" | tr '\n' ' ') — the governor's consecutive-tick confirmation cannot accumulate while this persists")
  # A FAILED ZEROING update (thrash_ticks==0, a non-thrashing tick) must not leave
  # the prior non-zero count on disk to chain into the drain gate (round-10
  # finding 4). Use `|| helper` (never `if/fi`) so the persisted-block slice
  # boundary is unchanged. A failed ACCUMULATING write leaves a LOWER stale count,
  # which only DELAYS a drain (the safe direction), so it needs no neutralize.
  [[ "$thrash_ticks" -ne 0 ]] || _thrash_neutralize_stale_count
fi
# Enumerate burst runners two ways: loaded/root plists AND live listener procs
# (manually-started burst runners have no plist in the LaunchAgents root).
# Word-split (not `mapfile`/`read -a`) is DELIBERATE: launchd runs this under
# /bin/bash = macOS bash 3.2, which has no mapfile. pgrep yields bare numeric
# PIDs (no spaces/globs), so the split is safe. Do not "fix" per SC2207.
# Escape the absolute consumer-controlled root/prefix before handing it to
# pgrep as a regex. A basename-only pattern can select another runner tree
# whose root happens to share the same final directory component.
# Anchor a trailing boundary after Runner.Listener (end-of-arg or whitespace)
# so the pattern selects ONLY the real listener argv — never a sibling command
# that merely embeds the path (e.g. `tail -F <root>test-temp-1/bin/Runner.Listener.log`),
# which pgrep -f would otherwise tree-kill.
capture_cmd python3 -c 'import re, sys; print(re.escape(sys.argv[1]) + r"[0-9]+/bin[^/]*/Runner\.Listener($|[[:space:]])")' "${RUNNERS_ROOT}/${BURST_PREFIX}"
burst_pattern="$CAP_OUT"
burst_pattern_rc="$CAP_RC"
burst_pattern_err="$CAP_ERR"
burst_proc_probe_ok=0
burst_procs=()
if [[ "$burst_pattern_rc" -ne 0 || -z "$burst_pattern" ]]; then
  problems+=("burst-runner process-pattern build FAILED for ${RUNNERS_ROOT}/${BURST_PREFIX}: python rc=${burst_pattern_rc}, stderr='${burst_pattern_err:-<none>}' — refusing governor mutations this tick")
else
  capture_cmd pgrep -f "$burst_pattern"
  if [[ "$CAP_RC" -eq 0 ]]; then
    if [[ "$CAP_OUT" =~ ^[0-9]+([[:space:]]+[0-9]+)*$ ]]; then
      # shellcheck disable=SC2206
      burst_procs=($CAP_OUT)
      burst_proc_probe_ok=1
    else
      problems+=("burst-runner process probe FAILED validation for anchored pattern ${burst_pattern}: pgrep returned '${CAP_OUT}' — refusing governor mutations this tick")
    fi
  elif [[ "$CAP_RC" -eq 1 ]]; then
    burst_proc_probe_ok=1
  else
    problems+=("burst-runner process probe FAILED for anchored pattern ${burst_pattern}: pgrep rc=${CAP_RC}, stderr='${CAP_ERR:-<none>}' — refusing governor mutations this tick")
  fi
fi
has_burst=0
for _bp in "$LAUNCH_AGENTS"/actions.runner.${HOST_CI_REPO//\//-}.${BURST_PREFIX}*.plist; do
  [[ -e "$_bp" ]] && has_burst=1
done
[[ "${#burst_procs[@]}" -gt 0 ]] && has_burst=1
