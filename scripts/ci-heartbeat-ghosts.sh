# shellcheck shell=bash
# ci-heartbeat.sh, part 7 of 10: sections 10 and 10b: governor remediation and the ghost-runner reap.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

if [[ "$governor_thrashing" -eq 1 && "$thrash_ticks" -ge 2 && "$has_burst" -eq 1 && -f "$GOVERNOR_DISABLED_FLAG" ]]; then
  problems+=("burst-runner governor SUSPENDED via ${GOVERNOR_DISABLED_FLAG} while host THRASHING (load ${load1}) with burst runners live — remove the flag to let the governor drain them")
elif [[ "$governor_thrashing" -eq 1 && "$thrash_ticks" -ge 2 && "$has_burst" -eq 1 && "$burst_proc_probe_ok" -eq 1 ]]; then
  mkdir -p "$BURST_SHELF"
  drained=()
  # 1) tree-kill any live burst listeners NOW (frees cores immediately)
  for _pid in ${burst_procs[@]+"${burst_procs[@]}"}; do
    if _kt_err="$(killtree "$_pid" 2>&1)"; then
      drained+=("pid:$_pid")
    else
      problems+=("burst governor: FAILED to terminate process tree at listener pid ${_pid}: $(printf '%s' "${_kt_err:-<no stderr>}" | tr '\n' ' ') — workload may still be live and is NOT recorded as drained")
    fi
  done
  # 2) bootout + shelf any burst plists still in the LaunchAgents root
  for _bp in "$LAUNCH_AGENTS"/actions.runner.${HOST_CI_REPO//\//-}.${BURST_PREFIX}*.plist; do
    [[ -e "$_bp" ]] || continue
    _label="$(basename "$_bp" .plist)"
    # bootout of an already-unloaded label errors benignly, so the command's
    # own rc proves nothing — VERIFY the unload with launchctl print before
    # shelving. Treating an unload failure as success would record a drained
    # runner whose service is still alive (or restarts from the shelf gap).
    _bo_err="$(launchctl bootout "gui/$(id -u)/${_label}" 2>&1)" || true
    capture_cmd launchctl print "gui/$(id -u)/${_label}"
    _lp_rc="$CAP_RC"; _lp_out="$CAP_OUT"; _lp_err="$CAP_ERR"
    if [[ "$_lp_rc" -eq 0 ]]; then
      problems+=("burst governor: bootout did NOT unload ${_label} ($(printf '%s' "${_bo_err:-<no stderr>}" | tr '\n' ' ')) — leaving its plist in place; the service may still be running")
      continue
    fi
    case "${_lp_out} ${_lp_err}" in
      *"Could not find service"*|*"could not find service"*|*"Service not found"*|*"service not found"*) ;;
      *)
        problems+=("burst governor: unload verification FAILED for ${_label}: launchctl print rc=${_lp_rc}, stdout='${_lp_out:-<none>}', stderr='${_lp_err:-<none>}' — absence is unproven, leaving its plist in place")
        continue
        ;;
    esac
    # Shelf move must be LOUD on failure: an un-shelved plist left in the
    # LaunchAgents root is exactly the reboot-resurrection §10 exists to prevent.
    if _mv_err="$(mv "$_bp" "$BURST_SHELF/" 2>&1)"; then
      drained+=("$_label")
    else
      problems+=("burst governor: booted out ${_label} but FAILED to shelf ${_bp} ($(printf '%s' "${_mv_err:-<no stderr>}" | tr '\n' ' ')) — a reboot could resurrect it; move it to ${BURST_SHELF} manually")
    fi
  done
  # Post-drain backoff reset (Class A sibling of round-10 finding 4). This zeroes
  # the streak after a drain so it can't re-fire every tick. An UNCHECKED write
  # here silently left the pre-drain count (>=2) on disk: once a fresh burst
  # runner reappeared next tick the stale count would insta-drain it WITHOUT the
  # >=2-tick confirmation. Check the write and neutralize on failure.
  if ! _ttd_err="$( { echo 0 > "$THRASH_TICKS_FILE"; } 2>&1 )"; then
    problems+=("thrash-ticks post-drain reset WRITE failed at ${THRASH_TICKS_FILE}: $(printf '%s' "${_ttd_err:-<no stderr>}" | tr '\n' ' ') — a surviving stale count could re-trigger the burst drain without the >=2-tick confirmation")
    _thrash_neutralize_stale_count
  fi
  if [[ "${#drained[@]}" -gt 0 ]]; then
    remediations+=("host THRASHING (load ${load1} > ${load_limit}) for ${thrash_ticks} ticks — drained ${#drained[@]} burst runner(s) [${drained[*]}] + shelved plists (over-subscription governor). Base pool untouched; killed jobs re-queue, janitor retriggers runless heads.")
  fi
fi

# ── 10b. GitHub-side ghost-runner reap ──────────────────────────────
# §10 tree-kills LIVE burst listeners, but a burst runner that died locally
# (reboot, crash) leaves an OFFLINE registration on GitHub that §10 cannot see
# (no live listener, no root plist — has_burst=0, so §10 no-ops). Those ghosts
# are phantom pool capacity and can leave the sanctioned base pool reading
# offline until they are cleared: on 2026-07-12 all 6 mac-* runners showed
# offline while 4 dead burst ghosts were still registered and 19 runs sat
# queued >10min. Deregister every burst-prefixed runner GitHub reports OFFLINE.
# Gated on the SAME thrash + kill-switch conditions as §10 (API calls stay
# rare, operator override honored) but with NO 2-tick wait — an offline
# registration holds no live job, so removing it is non-disruptive, unlike
# killing a live burst runner. HARD safety: the filter is anchored to a
# burst name prefix AND requires status=offline, so a base runner can
# NEVER be selected (pinned by test_ci_heartbeat_governor.py).
if [[ "$governor_thrashing" -eq 1 && ! -f "$GOVERNOR_DISABLED_FLAG" && -n "$gh_token" ]]; then
  ghost_json="$(mktemp)"
  if fetch_gh_runners "$gh_token" "$ghost_json"; then
    # bash 3.2 has no mapfile; python3 prints bare-integer ids one per line, so
    # word-splitting is safe here exactly as for burst_procs above (SC2207).
    # The parser's rc is CHECKED: a truncated/malformed runners response must
    # surface loudly, never read as an empty "no ghosts" list that silently
    # disables the reap for the tick.
    ghost_parse_ok=1
    if ! ghost_parse_err="$(mktemp 2>/dev/null)"; then
      problems+=("burst governor: ghost-reap parser FAILED: mktemp could not allocate a stderr sink (host disk/TMPDIR exhausted?) — offline ${BURST_PREFIX}* ghosts may persist this tick")
      ghost_ids_raw=""
      ghost_parse_ok=0
    else
      # `elif ! cmd; then` would DESTROY the parser rc: the `!` resets $? to 0. Run
      # the parser, capture its rc (plain var — main-script body), then branch, so a
      # killed-before-stderr parser still reports its rc, never a causeless FAILED.
      ghost_ids_raw="$(python3 -c '
import json, sys
data = json.load(open(sys.argv[1]))
prefix = sys.argv[2]
for r in data.get("runners", []):
    if r.get("name", "").startswith(prefix) and r.get("status") == "offline":
        print(r["id"])
' "$ghost_json" "$BURST_PREFIX" 2>"$ghost_parse_err")"
      _ghost_parse_rc=$?
      if [[ "$_ghost_parse_rc" -ne 0 ]]; then
        problems+=("burst governor: ghost-reap parser FAILED for ${ghost_json} (rc=${_ghost_parse_rc}): $(err_cause "$ghost_parse_err" "$_ghost_parse_rc") — offline ${BURST_PREFIX}* ghosts may persist")
        ghost_ids_raw=""
        ghost_parse_ok=0
      fi
    fi
    [[ -n "$ghost_parse_err" ]] && rm -f "$ghost_parse_err"
    # Only page 1 was fetched; a >100-runner roster hides page-2 offline ghosts.
    [[ "$ghost_parse_ok" -eq 1 ]] && append_truncation_problem "$ghost_json" runners "ghost-reap runner-list"
    # shellcheck disable=SC2206
    ghost_ids=($ghost_ids_raw)
    reaped_ghosts=()
    for _gid in ${ghost_ids[@]+"${ghost_ids[@]}"}; do
      if _gd_err="$(GH_TOKEN="$gh_token" with_timeout 25 \
           gh api -X DELETE "repos/${REPO}/actions/runners/${_gid}" 2>&1 >/dev/null)"; then
        reaped_ghosts+=("$_gid")
      else
        problems+=("burst governor: FAILED to deregister offline ghost runner id ${_gid} ($(printf '%s' "${_gd_err:-<no stderr>}" | tr '\n' ' ')) — remove it via the repo Actions runner settings")
      fi
    done
    rm -f "$ghost_json"
    if [[ "${#reaped_ghosts[@]}" -gt 0 ]]; then
      remediations+=("deregistered ${#reaped_ghosts[@]} offline ${BURST_PREFIX}* ghost burst runner(s) [ids: ${reaped_ghosts[*]}] — died locally but stayed GitHub-registered as phantom capacity while the host THRASHED (GitHub-side governor reap)")
    fi
  elif [[ "$PROBE_RC" -eq 127 && -z "$PROBE_ERR" ]]; then
    rm -f "$ghost_json"
    problems+=("burst governor: ghost-reap probe FAILED: mktemp could not allocate a stderr sink (host disk/TMPDIR exhausted?) — offline ${BURST_PREFIX}* ghosts may persist this tick")
  else
    rm -f "$ghost_json"
    problems+=("burst governor: could not list GitHub runners for the ghost reap (rc=${PROBE_RC}: $(err_cause "$PROBE_ERR" "$PROBE_RC" first)) — offline ${BURST_PREFIX}* ghosts may persist")
  fi
  [[ -n "$PROBE_ERR" ]] && rm -f "$PROBE_ERR"
fi

# ── 10c. Base-pool dispatch throttle (load-adaptive) ────────────────
# §10/§10b handle only disposable BURST runners. But the SANCTIONED base pool
# can itself over-subscribe a 16-core host when many heavy CI runs overlap
# (load 100+, 2026-07-12): each pytest lane wants ~16 xdist workers, so ~8
# concurrent runs >> 16 cores, every job crawls and blows its timeout budget.
# This throttle temporarily takes IDLE consumer base runners OFFLINE under SUSTAINED
# thrash so GitHub QUEUES the excess work instead of piling it on, then restores
# them the instant load recovers.
#
# SAFETY (pinned by test_ci_heartbeat_governor.py):
#  * NEVER pauses a BUSY runner — only a listener with no live Runner.Worker
#    child, so an in-flight job is never killed (unlike the burst tree-kill).
#  * Pauses at most ONE runner per tick and keeps a FLOOR of running consumer base
#    runners — gradual, self-limiting, can never stall the pool.
#  * Targets ONLY consumer base runners: the plist glob is anchored to the
#    consuming repo's owner-name token AND excludes the burst prefix; sibling
#    pools are never touched.
#  * RESUMES unconditionally whenever we are NOT in a sustained-thrash state
#    (load recovered, kill-switch set, or unusable ncpu). A paused runner
#    therefore self-heals within 60s of recovery or a heartbeat restart, and
#    its plist is left in place so a reboot relaunches it — fail-SAFE toward
#    full capacity.
#  * Same operator kill-switch (.governor-disabled) as §10; a >=3 thrash-tick
#    gate (one tick longer than the burst drain — base capacity is more
#    consequential) and only when there are NO burst runners left to drain
#    (§10 is preferred: burst runners are disposable, base runners are not).
BASE_THROTTLE_PAUSED="$HB_DIR/.base-throttle-paused"
BASE_THROTTLE_FLOOR=2
# Upper bound on how long the throttle may hold runners paused. Pausing CI
# runners can only shed load that CI ITSELF created; it cannot touch load from
# agent sessions, a VM, or anything else on a shared host. When the load does
# not recover, the resume branch never runs and the pool stays at the floor
# INDEFINITELY — CI starves and every PR queues behind it. Measured on a consumer
# host 2026-07-30: three base runners sat booted out for over an hour while load
# held at ~200-280 from non-CI work, the queue backed up, and it took a human to
# bootstrap them back. Past this bound the pause is proven not to be working —
# the load did not drop — so holding it longer trades a real CI outage for a
# contention benefit that demonstrably is not arriving.
_ov_max_pause="${HOST_CI_ENV_PREFIX}_BASE_THROTTLE_MAX_PAUSE_SECONDS"
_base_max_pause_raw="${!_ov_max_pause:-900}"
# Validated before use: it feeds `(( _paused_for >= ... ))`, and under `set -u` a
# non-numeric value aborts the whole heartbeat, while an enormous one silently
# restores the indefinite starvation this bound exists to remove — so it is
# bounded on BOTH sides. Canonicalized to DECIMAL first: bash reads a
# leading-zero literal as OCTAL inside `(( ))`, so a raw `01000` would pass the
# range check as 512 and release the pool after 512s. Leading zeros are stripped
# TEXTUALLY rather than via `10#`, which also bounds the digit count: bash
# arithmetic wraps silently at 64 bits, so an absurd 25-digit override could
# otherwise wrap into the accepted window.
_base_max_pause_dec="$_base_max_pause_raw"
while [[ "${#_base_max_pause_dec}" -gt 1 && "$_base_max_pause_dec" == 0* ]]; do
  _base_max_pause_dec="${_base_max_pause_dec#0}"
done
# The window's widest member is 4 digits (3600), so a longer canonical string is
# out of range by construction and never reaches `(( ))`.
if [[ "$_base_max_pause_raw" =~ ^[0-9]+$ && "${#_base_max_pause_dec}" -le 4 ]] \
     && (( _base_max_pause_dec >= 60 && _base_max_pause_dec <= 3600 )); then
  # Store the CANONICAL decimal — the futility release compares against it.
  BASE_THROTTLE_MAX_PAUSE_SECONDS="$_base_max_pause_dec"
else
  BASE_THROTTLE_MAX_PAUSE_SECONDS=900
  problems+=("base-pool throttle: ${_ov_max_pause}='${_base_max_pause_raw}' (decimal '${_base_max_pause_dec}') is not an integer in [60,3600] — using the 900s default. A non-numeric value would abort this heartbeat under set -u; an unbounded one would restore the indefinite CI starvation the release exists to prevent; a leading-zero one would be read as OCTAL and silently release the pool early")
fi
BASE_THROTTLE_PAUSED_AT="$HB_DIR/.base-throttle-paused-at"
base_should_pause=0
# A base-pool mutation must be gated on a SUCCESSFUL burst enumeration
# (burst_proc_probe_ok==1): a FAILED burst pgrep leaves burst_proc_probe_ok=0
# AND, when no burst plists exist, has_burst=0 — an UNKNOWN inventory, not a
# proven-empty one. Pausing a base runner then while §10 refused to drain an
# unenumerable burst pool is exactly the wrong order (burst is disposable, base
# is not). Require has_burst==0 AND a probe that actually ran.
if [[ "$ncpu" =~ ^[0-9]+$ && "$load_limit" -gt 0 && "$governor_thrashing" -eq 1 \
      && "$thrash_ticks" -ge 3 && "$burst_proc_probe_ok" -eq 1 && "$has_burst" -eq 0 \
      && ! -f "$GOVERNOR_DISABLED_FLAG" ]]; then
  base_should_pause=1
fi
# FUTILITY RELEASE: if the oldest pause of this episode has outlived the bound and
# the load is still high, the throttle is not achieving anything — force the
# resume path. Ordered BEFORE the branch below so the existing, tested resume
# logic does the restarting; this only flips the decision, it never duplicates it.
# There is deliberately NO test that the stamp EXISTS in the condition: an absent
# stamp is precisely the starving case (runners paused, no clock, release
# unreachable), so gating on its presence would skip the block exactly when it is
# needed.
if [[ "$base_should_pause" -eq 1 && -s "$BASE_THROTTLE_PAUSED" ]]; then
  _paused_since=""
  _stamp_err=""
  if [[ -e "$BASE_THROTTLE_PAUSED_AT" ]]; then
    # Keep the read's own stderr: an operator cannot tell an I/O error from a
    # permission failure (or a directory where the stamp should be) without it.
    capture_cmd cat "$BASE_THROTTLE_PAUSED_AT"
    if [[ "$CAP_RC" -eq 0 ]]; then
      _paused_since="$(printf '%s' "$CAP_OUT" | tr -d '[:space:]')"
    else
      _stamp_err="cat rc=${CAP_RC}: $(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
    fi
  fi
  # Syntax is not enough, and every arithmetic site below shares one predicate:
  #  * LENGTH-BOUNDED to 11 digits, not merely digits. Bash arithmetic is signed
  #    64-bit and WRAPS silently, so a corrupted 9223372036854775808 would turn
  #    negative, pass the future check and leave `_paused_for` negative forever.
  #    A real epoch stays 10 digits until the year 2286.
  #  * `10#` forces base 10: a stamp like `09` reads as invalid OCTAL and the
  #    arithmetic would abort the whole heartbeat instead of releasing the pool.
  #  * AT OR BEFORE NOW: a stamp corrupted into the future, or a host clock that
  #    stepped backwards, keeps `_paused_for` negative so the release never fires.
  if [[ "$_paused_since" =~ ^[0-9]{1,11}$ ]] \
    && (( 10#$_paused_since > $(date +%s) )); then
    problems+=("base-pool throttle: pause timestamp ${_paused_since} at ${BASE_THROTTLE_PAUSED_AT} is in the FUTURE (now $(date +%s)) — the elapsed time would stay negative and the futility release could never fire. Treating it as unusable and releasing; check for a corrupted stamp or a host clock step")
    _paused_since=""
  fi
  if [[ ! "$_paused_since" =~ ^[0-9]{1,11}$ ]]; then
    # LOUD, and it RELEASES: the release is the only exit from a pause the load
    # will never clear, and it is gated entirely on this timestamp. Leaving the
    # runners paused on an unusable clock would reproduce the indefinite
    # starvation this block exists to prevent.
    problems+=("base-pool throttle: pause timestamp at ${BASE_THROTTLE_PAUSED_AT} is missing or malformed ('${_paused_since}') while ${BASE_THROTTLE_PAUSED} still lists paused runners — the futility release cannot be timed, so the runners are being RELEASED now rather than left unreleasable. Read error: ${_stamp_err:-<none; file absent or empty>}")
    base_should_pause=0
  fi
  if [[ "$_paused_since" =~ ^[0-9]{1,11}$ ]]; then
    _paused_for=$(( $(date +%s) - 10#$_paused_since ))
    if (( _paused_for >= BASE_THROTTLE_MAX_PAUSE_SECONDS )); then
      base_should_pause=0
      problems+=("base-pool throttle: RELEASING paused runners after ${_paused_for}s (bound ${BASE_THROTTLE_MAX_PAUSE_SECONDS}s) even though load ${load1} > ${load_limit} — pausing further IDLE runners did not lower it, so holding the pool at the floor is costing CI without buying capacity back. What that proves is only that the REMAINING load is not coming from the runners this throttle can pause; it may be the floor runners' own CPU-heavy jobs, or another tenant on this host. Check both before concluding either")
    fi
  fi
fi
