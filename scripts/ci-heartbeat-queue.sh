# shellcheck shell=bash
# ci-heartbeat.sh, part 3 of 10: section 6b remediation, 6c ungated test work, 7 queue depth, 8 port exhaustion probes.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# The divergence backstop must NOT silently disable itself when the load probe
# fails. `sysctl -n vm.loadavg | awk` (§6) can yield an empty/non-numeric load1
# (and an empty ncpu makes divergence_limit=0); feeding either to the awk gate
# below reads as "load not high" and skips the whole check. Validate up front and
# fail loud so a broken load probe is a visible problem, not a silent skip.
if ! [[ "$load1" =~ ^[0-9]+(\.[0-9]+)?$ ]] || [ "$divergence_limit" -le 0 ]; then
  problems+=("load-vs-idle probe FAILED: cannot evaluate the divergence backstop — 1-min load '${load1}' (sysctl -n vm.loadavg) or the 2x-core limit ${divergence_limit} (ncpu='${ncpu}') is empty/non-numeric; check sysctl output")
elif awk -v l="$load1" -v lim="$divergence_limit" 'BEGIN {exit !(l > lim)}'; then
  # (b) backstop detector — `iostat`, NOT `top`. capture_cmd runs it through an
  # mktemp stderr sink so a with_timeout SIGALRM (rc 142), a permission error, or a
  # usage error surfaces its CAUSE (rc + stderr), not just an unparseable value.
  #
  # This probe runs ONLY when the cheap load gate has already tripped, i.e.
  # exclusively on a host too busy to schedule it promptly. `top` was the wrong
  # tool for that job: it walks the whole PROCESS TABLE on every sample, so its
  # cost scales with exactly the thing being diagnosed. Measured on a consumer
  # host at load ~217, its cost is mostly FIXED startup — `top -l 2 -s 1` 15s,
  # `-s 2` 15s, `-s 10` 19s, `-s 30` 48s — and it kept blowing its alarm in
  # production (`exited 142` at load 291, again at load 97 on 2026-07-30): over
  # 400 ticks it FAILED 72 times and produced a usable verdict 4 times. A detector
  # that goes blind under load is worthless, because load is its entire subject.
  #
  # `iostat` reads kernel CPU counters and never enumerates processes, so its cost
  # is bounded by the sampling window alone (side by side at load 40:
  # `top -l 2 -n 0 -s 2` 5.6s/4.7s, `iostat -c 3 -w 1` 2.0s/2.0s). It also answers
  # BOTH halves of the question in ONE call: the last sample line carries
  # `us sy id` and `1m 5m 15m`, so idle and the 1-min load are observed at the
  # same instant — no stale load paired with a later idle snapshot.
  #
  # `-c 3 -w 1`: the FIRST iostat line is since-boot averages, not an interval, so
  # it is never read; samples 2 and 3 are true 1s intervals and `END` takes the
  # last. NF-relative indexing because the disk columns vary with how many disks
  # are attached — a fixed column index would silently read a disk metric as CPU
  # idle on a host with a different disk count. The 30s alarm is a 15x margin on
  # the ~2s expected cost; a probe that exceeds even that is worth reporting.
  capture_cmd with_timeout 30 iostat -c 3 -w 1
  probe_rc="$CAP_RC"
  probe_err="$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
  probe_out="$CAP_OUT"
  if [[ "$probe_rc" -ne 0 ]]; then
    problems+=("load-vs-idle probe FAILED: 'iostat -c 3 -w 1' exited ${probe_rc} (with_timeout 30; rc 142 = the 30s alarm fired) after initial load ${load1} > ${divergence_limit}: ${probe_err} — cannot rule out a QoS jail")
  else
    # Last sample line: '... us sy id 1m 5m 15m' -> idle is NF-3, 1-min is NF-2.
    aligned_load1="$(printf '%s\n' "$probe_out" | awk 'END {gsub(/,/,".",$(NF-2)); print $(NF-2)}')"
    idle_pct="$(printf '%s\n' "$probe_out" | awk 'END {gsub(/,/,".",$(NF-3)); print $(NF-3)}')"
    if ! [[ "$aligned_load1" =~ ^[0-9]+(\.[0-9]+)?$ ]] || ! [[ "$idle_pct" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
      problems+=("load-vs-idle probe FAILED: iostat returned unparseable aligned load '${aligned_load1}' or idle '${idle_pct}' (iostat rc=0; stderr: ${probe_err}) after initial load ${load1} > ${divergence_limit} — cannot rule out a QoS jail")
    elif awk -v l="$aligned_load1" -v lim="$divergence_limit" -v i="$idle_pct" 'BEGIN {exit !(l > lim && i >= 50)}'; then
      problems+=("load-vs-idle DIVERGENCE: aligned 1-min load ${aligned_load1} > ${divergence_limit} (2x ${ncpu} cores) while the same 1s CPU window is ${idle_pct}% idle — load is a core-subset queue (QoS jail class) or uninterruptible I/O wait storm, NOT real saturation; check taskpolicy on runner procs and disk health")
    fi
  fi
fi

# ── 6c. Ungated heavy test work (hstack#1740) ───────────────────────
# The host admission gate bounds only the work that asks it, and the load that
# skips it looks like unrelated CI flakiness in the repos that DO wait. The
# operator decided (2026-09-28, #1740 item 4a) that such work is DETECTED and
# REPORTED here rather than hard-blocked. The helper reads what each gate
# records (host-compute admissions, semaphore admission records, slot holders)
# and prints one problem line per heavy test process tree outside all of them;
# an unreadable record source is ONE loud "probe FAILED" line, never silence.
# The match patterns live in the helper, not in any argv, so it cannot see
# itself.
capture_cmd with_timeout 120 python3 "$SCRIPT_DIR/ci_heartbeat_ungated_work.py" scan
if [[ "$CAP_RC" -ne 0 ]]; then
  problems+=("ungated-work probe FAILED: ci_heartbeat_ungated_work.py scan exited ${CAP_RC} (with_timeout 120; rc 142 = the alarm fired): $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ' | cut -c1-400) -- heavy test processes outside every host admission cannot be detected this tick")
else
  while IFS= read -r _ungated_line; do
    [[ -n "$_ungated_line" ]] && problems+=("$_ungated_line")
  done <<< "$CAP_OUT"
fi

# ── 7. GitHub queue depth + zombies ─────────────────────────────────
# Capture the REAL failure cause through capture_cmd's fresh mktemp stderr sink,
# NOT a fixed `2>"$HB_DIR/.gh-token.err"`: a stale/unopenable target at that fixed
# path makes the redirect itself fail so `gh` never runs, and the later head-of-err
# then mis-reports a keychain/auth cause for what was really an unwritable sink.
# capture_cmd exposes the true rc + stderr (CAP_RC/CAP_ERR), so the loud problem
# names WHY the token was unreadable (keychain? bad account? gh missing?).
# Local attempt-file expiry runs every heartbeat, even when the token below is unreadable.
zombie_attempts cancel-expire || true
capture_cmd gh auth token --user "$GH_USER"
gh_token="$CAP_OUT"
gh_token_rc="$CAP_RC"
if [[ "$gh_token_rc" -ne 0 || -z "$gh_token" ]]; then
  gh_token=""
  problems+=("github probe FAILED: gh auth token unreadable for ${GH_USER} (rc=${gh_token_rc}; keychain not visible to launchd session? run 'gh auth status' interactively): $(printf '%s' "$CAP_ERR" | head -1 | tr -d '\r')")
else
  queue_json="$HB_DIR/.queue-probe.json"
  zombie_ids=""
  if GH_TOKEN="$gh_token" probe_to_file "$queue_json" with_timeout 25 gh api "repos/${REPO}/actions/runs?status=queued&per_page=100"; then
    if ! queue_parse_err="$(mktemp 2>/dev/null)"; then
      problems+=("github queue probe FAILED: mktemp could not allocate a parse-error sink (host disk/TMPDIR exhausted?) — cannot parse ${queue_json} without masking the cause this tick")
    else
      # The classifier ages each queued run by its CURRENT ATTEMPT
      # (run_started_at), never created_at: a rerun keeps the original run's
      # created_at, so aged by it a freshly restarted attempt reads as a >6h
      # zombie the moment it re-enters `queued` and would be cancelled seconds in.
      # It prints the problem lines plus one machine-readable
      # "__ZOMBIE_IDS__ <id>@<run_attempt>..." line (ZOMBIE_IDS_PREFIX in the module) that is
      # the reap list, never a problem.
      if queue_report="$(GH_TOKEN="$gh_token" python3 "$SCRIPT_DIR/ci_heartbeat_queue_zombies.py" classify "$queue_json" "$ZOMBIE_ALLOWLIST" --backoff-dir "$HB_DIR/zombie-backoff" --repo "$REPO" 2>"$queue_parse_err")"; then
        while IFS= read -r line; do
          case "$line" in
            "__ZOMBIE_IDS__ "*) zombie_ids="${line#__ZOMBIE_IDS__ }" ;;
            "") ;;
            *) problems+=("$line") ;;
          esac
        done <<< "$queue_report"
        # The parser above only sees page 1; surface a >100-run backlog loudly
        # rather than under-reporting the queue depth.
        append_truncation_problem "$queue_json" workflow_runs "GitHub queue"
      else
        # Capture the parser rc FIRST (this is main-script body, not a function, so
        # a plain var — $? still reflects the python3 command substitution here).
        _qparse_rc=$?
        problems+=("github queue probe FAILED parsing ${queue_json} or allowlist ${ZOMBIE_ALLOWLIST} (rc=${_qparse_rc}): $(err_cause "$queue_parse_err" "$_qparse_rc") — fix the named file/line before relying on queue telemetry")
      fi
      rm -f "$queue_parse_err"
    fi
  elif [[ "$PROBE_RC" -eq 127 && -z "$PROBE_ERR" ]]; then
    problems+=("github queue probe FAILED: mktemp could not allocate a stderr sink (host disk/TMPDIR exhausted?) — could not fetch queued runs this tick without masking the cause")
  else
    problems+=("github queue probe FAILED (rc=${PROBE_RC}): $(err_cause "$PROBE_ERR" "$PROBE_RC" first) — could not fetch queued runs this tick")
  fi
  [[ -n "$PROBE_ERR" ]] && rm -f "$PROBE_ERR"
  # AFTER the queue probe's own sink is removed: the capacity probe inside the
  # reap reuses the global PROBE_ERR/PROBE_RC, so reaping earlier would leak it.
  if [[ -n "$zombie_ids" ]]; then
    reap_queue_zombies "$gh_token" "$zombie_ids"
  fi
fi

# ── 8. IPv4 ephemeral-port exhaustion (auto-remediates orphaned Colima usernet) ──
# 2026-07-06 root cause: an orphaned `limactl usernet`/`hostagent` for a Colima
# instance that no longer existed busy-looped localhost conns, filling the IPv4
# ephemeral range with 36k+ TIME_WAIT → EADDRNOTAVAIL on every new IPv4 connect()
# ("home Wi-Fi dead", also killed the browser + gh). Localhost exhaustion survives
# Wi-Fi<->hotspot switches, so it masquerades as a network outage.
# ONE loud netstat probe feeds every consumer below (TIME_WAIT counters, the
# port-headroom predictor, the top-remote diagnostic). The former per-pipeline
# `2>/dev/null` form read a failing/unavailable netstat as ZERO pressure —
# reporting healthy during actual ephemeral-port exhaustion.
netstat_ok=0
if netstat_out="$(netstat -an -p tcp 2>&1)"; then
  netstat_ok=1
else
  problems+=("netstat probe FAILED: $(printf '%s' "${netstat_out:-<no output>}" | head -1) — TIME_WAIT/port-exhaustion telemetry unavailable this tick")
  netstat_out=""
fi
tw_total=0
tw_local=0
tw_local_ok=1
if [[ "$netstat_ok" -eq 1 ]]; then
  # grep -c prints the match count and exits 0 (>=1 match) or 1 (no matches — a
  # legitimate "0 TIME_WAIT", NOT an error). rc>1 is a FATAL grep failure
  # (I/O/exec) that the old `|| true` swallowed into a silent 0, so a failed
  # count read as a HEALTHY tick reporting 0 TIME_WAIT during an actual
  # ephemeral-port storm. Accept rc 0/1 (both print a numeric count); a rc>1 or
  # non-numeric result is a loud problem and must not be trusted as 0.
  tw_total="$(grep -c TIME_WAIT <<<"$netstat_out")"
  _tw_total_rc=$?
  if [[ "$_tw_total_rc" -gt 1 || ! "$tw_total" =~ ^[0-9]+$ ]]; then
    problems+=("TIME_WAIT total count FAILED: grep -c TIME_WAIT rc=${_tw_total_rc}, value='${tw_total}' — a FATAL grep failure must not be trusted as 0 TIME_WAIT (that would report the tick healthy during an actual ephemeral-port storm); refusing to trust the TIME_WAIT total this tick")
    tw_total=0
  fi
  # `set -o pipefail` makes the assignment's rc the pipeline's rightmost non-zero
  # stage. It MUST be inspected: an `awk`/`wc` failure under host pressure yields
  # a partial/zero count, and a silent 0 disables BOTH the orphaned-usernet
  # cleanup (gate: tw_local > 5000) and the loopback reclaim (gate: tw_local >
  # 3000) — exactly during the ephemeral-port storm they exist to remediate. On
  # a failed pipeline (or a non-numeric count) raise a loud problem and flip
  # tw_local_ok=0 so the dependent automation refuses to trust the count this
  # tick (mirrors the ports_used_ok pipefail guard below).
  tw_local="$(awk '$NF=="TIME_WAIT" && $5 ~ /^127\.0\.0\.1\./' <<<"$netstat_out" | wc -l | tr -d ' ')"
  _tw_local_rc=$?
  if [[ "$_tw_local_rc" -ne 0 || ! "$tw_local" =~ ^[0-9]+$ ]]; then
    problems+=("loopback TIME_WAIT count FAILED: awk|wc pipeline rc=${_tw_local_rc}, value='${tw_local}' — a partial/zero count would DISABLE the orphaned-usernet cleanup and the loopback reclaim during an actual ephemeral-port storm; refusing to trust the loopback TIME_WAIT count this tick")
    tw_local_ok=0
    tw_local=0
  fi
fi
lima_proc_probe_ok=0
lima_pids=""
# Enumerate the limactl WRAPPER pids. Anchor on an ACTUAL limactl EXECUTABLE
# (optional path + the `limactl` basename + a subcommand token), NOT a bare
# '/limactl ' substring: a substring admits any process whose args merely CONTAIN
# that text — e.g. `tail -f /some/path/limactl log` (its cmdline holds
# slash-limactl-space) — into lima_pids, which later reaches `kill $lima_pids`
# and would SIGTERM the unrelated process. `^([^[:space:]]*/)?limactl[[:space:]]`
# requires the command line to BEGIN with an optional path then the limactl
# basename, then whitespace before the subcommand — matching colima's real
# `<lima-prefix>/bin/limactl usernet|hostagent|start …` launch while excluding the
# substring decoy. Same executable-anchor shape as the §5 colima-start pattern
# (round-11 finding 2); applied to all three '/limactl ' re-enumerations.
capture_cmd pgrep -f '^([^[:space:]]*/)?limactl[[:space:]]'
if [[ "$CAP_RC" -eq 0 ]]; then
  lima_pids="$(printf '%s\n' "$CAP_OUT" | tr '\n' ' ' | sed 's/ *$//')"
  if [[ "$lima_pids" =~ ^[0-9]+([[:space:]]+[0-9]+)*$ ]]; then
    lima_proc_probe_ok=1
  else
    problems+=("Lima process probe FAILED validation: pgrep returned '${lima_pids}' — refusing all Colima cleanup/start automation this tick")
  fi
elif [[ "$CAP_RC" -eq 1 ]]; then
  # pgrep's documented no-match status proves there are no limactl wrappers.
  lima_proc_probe_ok=1
else
  problems+=("Lima process probe FAILED: pgrep rc=${CAP_RC}, stderr='${CAP_ERR:-<none>}' — refusing all Colima cleanup/start automation this tick")
fi
colima_running=0
colima_probe_ok=1
# `colima status` exit codes: 0 = running, 1 = colima executed and reports NOT
# running (the benign, expected stopped state). Collapsing every OTHER outcome
# into "not running" let the autostart/cleanup branches below fire against an
# UNKNOWN backend state (empty Lima inventory + un-runnable colima -> a phantom
# "launched colima start" remediation). Two distinct un-runnable modes:
#   * colima missing from PATH — with_timeout's `perl exec` FAILS and returns rc 0
#     (a FALSE "running"), so guard the missing binary explicitly; and
#   * a broken shim (127), a not-permitted binary (126), or a 20s probe timeout
#     (perl SIGALRM -> 142) — all rc != 0/1.
# Both are surfaced loud and disqualify Colima automation this tick.
if ! command -v colima >/dev/null 2>&1; then
  colima_probe_ok=0
  problems+=("Colima status probe UN-RUNNABLE: 'colima' not found on PATH — cannot distinguish running from stopped; refusing all Colima autostart/cleanup automation this tick")
else
  capture_cmd with_timeout 20 colima status
  _colima_status_rc="$CAP_RC"
  if [[ "$_colima_status_rc" -eq 0 ]]; then
    colima_running=1
  elif [[ "$_colima_status_rc" -ne 1 ]]; then
    colima_probe_ok=0
    problems+=("Colima status probe UN-RUNNABLE: 'colima status' rc=${_colima_status_rc}, stderr='${CAP_ERR:-<none>}' — cannot distinguish running from stopped; refusing all Colima autostart/cleanup automation this tick")
  fi
fi
# Backend-agnostic count of LIVE Lima instances. `colima status`/`docker info`
# time out under host load, and a process-name probe misses Intel QEMU and VZ.
# Worse, lima_pids includes wrappers for every Lima instance, so a cleanup
# based only on Colima can kill an unrelated healthy VM.  Enumerate Lima's own
# state, validate every row, and fail closed on command/schema errors.  Factored
# (round-12 finding 1) so BOTH the tick inventory below AND the pre-stop freshness
# guard apply the EXACT same liveness definition — a broad `colima stop` must
# abort on the same signal the inventory would have blocked on. Echoes the
# non-Stopped count on stdout (rc 0), or a human reason on stdout (rc 1) on a
# command/schema error. Bash-3.2 safe.
# capture_cmd the count of non-stopped instances in `limactl list --json`
# output $1 (CAP_OUT/CAP_RC/CAP_ERR). Split out of _count_live_lima_instances.
_lima_live_count() {
  local _out="$1"
  capture_cmd python3 -c '
import json
import sys

rows = []
for line in sys.argv[1].splitlines():
    if not line.strip():
        continue
    value = json.loads(line)
    rows.extend(value if isinstance(value, list) else [value])
live = 0
for row in rows:
    if not isinstance(row, dict) or not isinstance(row.get("status"), str):
        raise ValueError(f"invalid Lima row: {row!r}")
    # Only an explicit terminal Stopped state proves absence.  Running,
    # Starting, Broken, and future states all block destructive automation.
    if row["status"].strip().lower() != "stopped":
        live += 1
print(live)
' "$_out"
}

# Colima keeps its instances in its own Lima home, so a bare `limactl list` reads the
# default home and reports "none" with a VM running: this count was always 0 on a
# Colima host, and the cleanups below stopped healthy VMs (hstack#3770). Both homes count.
_count_live_lima_instances() { # -> rc0: live-count on stdout ; rc1: reason
  local _home _total=0
  for _home in "${LIMA_HOME:-$HOME/.lima}" "${COLIMA_HOME:-$HOME/.colima}/_lima"; do
    capture_cmd with_timeout 20 env LIMA_HOME="$_home" limactl list --json
    if [[ "$CAP_RC" -ne 0 ]]; then
      printf "'limactl list --json' in %s rc=%s, stderr='%s'" "$_home" "$CAP_RC" "${CAP_ERR:-<none>}"
      return 1
    fi
    _lima_live_count "$CAP_OUT"
    if [[ "$CAP_RC" -ne 0 || ! "$CAP_OUT" =~ ^[0-9]+$ ]]; then
      printf "parsing 'limactl list --json' in %s FAILED: rc=%s, stderr='%s'" "$_home" "$CAP_RC" "${CAP_ERR:-<none>}"
      return 1
    fi
    _total=$((_total + CAP_OUT))
  done
  printf '%s' "$_total"
}
# The tick inventory: every cleanup/start branch below requires a successful
# probe with zero live (or starting/unknown-state) instances.
lima_vm_probe_ok=0
lima_live_instances=0
if _lima_live_out="$(_count_live_lima_instances)"; then
  lima_live_instances="$_lima_live_out"
  lima_vm_probe_ok=1
else
  problems+=("Lima VM liveness probe FAILED: ${_lima_live_out} — refusing all Colima cleanup/start automation this tick")
fi

# Age of the oldest colima/limactl wrapper process in seconds. A LEGIT boot
# holds limactl with colima_running=0 for its first ~45-120s; anything acting
# on "limactl present but instance not running" MUST first prove the state is
# old enough to be a wedge, not a boot in progress (2026-07-07: the 60s tick
# repeatedly murdered healthy boots — qemu SIGTERM'd seconds after spawn).
# Seconds in a validated `ps` etime $2 ([[dd-]hh:]mm:ss) of pid $1; 65 when a
# field is out of range. Split out of proc_age_secs.
_etime_to_seconds() {
  local et="$2" d=0 a b c h m s
  et="${et//[[:space:]]/}"
  if [[ "$et" == *-* ]]; then d="${et%%-*}"; et="${et#*-}"; fi
  IFS=: read -r a b c <<<"$et"
  if [[ -z "$c" ]]; then h=0; m="$a"; s="$b"; else h="$a"; m="$b"; s="$c"; fi
  d=$((10#$d)); h=$((10#$h)); m=$((10#$m)); s=$((10#$s))
  if [[ "$m" -ge 60 || "$s" -ge 60 ]]; then
    printf 'ps etime probe returned out-of-range value for pid %s: %s\n' "$1" "$et" >&2
    return 65
  fi
  echo $(( ((d*24 + h)*60 + m)*60 + s ))
}
proc_age_secs() {  # pid -> elapsed seconds (parses macOS etime [[dd-]hh:]mm:ss)
  local et
  capture_cmd ps -p "$1" -o etime=
  if [[ "$CAP_RC" -ne 0 ]]; then
    printf 'ps etime probe FAILED for pid %s (rc=%s): %s\n' \
      "$1" "$CAP_RC" "${CAP_ERR:-<no stderr>}" >&2
    return "$CAP_RC"
  fi
  et="$CAP_OUT"
  if [[ ! "$et" =~ ^[[:space:]]*([0-9]+-)?[0-9]+:[0-9]{2}(:[0-9]{2})?[[:space:]]*$ ]]; then
    printf 'ps etime probe returned malformed value for pid %s: %q\n' "$1" "$et" >&2
    return 65
  fi
  _etime_to_seconds "$1" "$et"
}
# Re-age a pid set IMMEDIATELY before a kill and prove EVERY pid is older than
# <gate>s (round-10 finding 5 / Class C enumerate-then-mutate TOCTOU). Any age
# gate computed from an EARLIER snapshot can be invalidated before the kill — by
# a fresh `colima start` (wedged branch, pattern-selected) or by a snapshot pid
# that died and had its number reused (orphaned branch). rc 0 (no output) when
# the set is empty or every pid is provably older than the gate; rc 1 + a
# human reason on stdout when any pid is younger-or-equal or its age is
# unprovable — the caller MUST then refuse the kill. Bash-3.2 safe.
_pids_all_older_than() { # _pids_all_older_than <gate-secs> <pid...>
  local _gate="$1"; shift
  local _pid _age
  for _pid in "$@"; do
    [[ "$_pid" =~ ^[0-9]+$ ]] || continue
    if ! _age="$(proc_age_secs "$_pid" 2>&1)"; then
      printf 'age re-probe FAILED for target pid %s: %s' "$_pid" "${_age:-<no diagnostic>}"
      return 1
    fi
    if (( _age <= _gate )); then
      printf 'target pid %s is only %ss old (<=%ss) — too fresh to kill (a boot in progress or a reused pid)' "$_pid" "$_age" "$_gate"
      return 1
    fi
  done
  return 0
}
