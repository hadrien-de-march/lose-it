# shellcheck shell=bash
# ci-heartbeat.sh, part 2 of 10: sections 1 to 6b: listeners, docker, credsStore, disks, load, runner QoS jail.
# Sourced by ci-heartbeat.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

# ── 1. Runner listeners ─────────────────────────────────────────────
# Discover registered runners from their configured LaunchAgent plist pools.
# No hardcoded runner names: the plist set IS the roster.
# The roster comes from the resolver (default: this repo's own owner-name
# token; extendable via host_ci.runner_plist_owners for a host that watches
# sibling pools too). Word-split on the space-separated roster is deliberate
# (tokens are [A-Za-z0-9_.-], no spaces/globs; bash 3.2 has no arrays here).
for _owner_token in ${HOST_CI_RUNNER_PLIST_OWNERS}; do
  owner_found_plist=0
  for plist in "$LAUNCH_AGENTS"/actions.runner."${_owner_token}".*.plist; do
    [[ -e "$plist" ]] || continue
    owner_found_plist=1
    runner_name="$(basename "$plist" .plist)"
    # _read_plist_program keeps the exact plutil rc + diagnostic, so a malformed
    # plist, an unreadable one, and a missing field stay distinguishable.
    if ! prog="$(_read_plist_program "$plist" 2>&1)"; then
      problems+=("runner ${runner_name}: ${prog}")
      continue
    fi
    # prog is .../actions-runner-X/bin/runsvc.sh (or similar under the runner root)
    runner_root="${prog%/bin/*}"
    runner_root="${runner_root%/runsvc.sh}"
    # Anchor a trailing boundary (end-of-arg or whitespace) after Runner.Listener
    # so a sibling command that merely embeds the path — e.g.
    # `tail -F <runner_root>/bin/Runner.Listener.log` — cannot satisfy the
    # liveness probe and MASK a dead listener (same boundary as the §10 burst
    # pattern). The real listener argv is `.../bin/Runner.Listener run`, so the
    # boundary always matches a live listener.
    capture_cmd pgrep -f "$(ere_escape "$runner_root")/bin/Runner\.Listener($|[[:space:]])"
    if [[ "$CAP_RC" -eq 1 ]]; then
      problems+=("runner listener DOWN: ${runner_name} (${runner_root})")
    elif [[ "$CAP_RC" -gt 1 ]]; then
      problems+=("runner listener probe FAILED for ${runner_name} (${runner_root}): pgrep rc=${CAP_RC}, stderr='${CAP_ERR:-<none>}'")
    fi
  done
  if [[ "$owner_found_plist" -eq 0 ]]; then
    problems+=("runner-listener probe FAILED for configured owner ${_owner_token}: no actions.runner.${_owner_token}.*.plist found in ${LAUNCH_AGENTS}")
  fi
done

# ── 2. Docker daemon (colima) ───────────────────────────────────────
docker_ok=0
if docker_ver="$(with_timeout 15 docker info --format '{{.ServerVersion}}' 2>&1)"; then
  docker_ok=1
else
  problems+=("docker daemon UNRESPONSIVE (colima): $(echo "$docker_ver" | head -1)")
fi

# ── 3. Dangling credsStore key (auto-remediated) ────────────────────
if [[ -f "$DOCKER_CFG" ]]; then
  creds_fix="$(python3 - "$DOCKER_CFG" <<'PY' 2>&1
import json, os, shutil, subprocess, sys, tempfile
p = sys.argv[1]
with open(p) as f:
    cfg = json.load(f)
if "credsStore" in cfg:
    store = cfg["credsStore"]
    if not isinstance(store, str) or not store:
        raise ValueError(f"invalid credsStore value: {store!r}")
    helper = f"docker-credential-{store}"
    # NOTE: this heredoc runs inside a bash $(...) command substitution whose
    # bash-3.2 parser counts apostrophes, so every comment here stays
    # apostrophe-free (see the guarded-merge parity rule).
    # A configured store is valid when its credential helper exists (for example
    # osxkeychain). Only a genuinely dangling Docker Desktop-era lookup may be
    # removed; deleting a LIVE store breaks authenticated image pulls. The
    # heartbeat runs under the launchd RESTRICTED PATH, so probing
    # os.environ["PATH"] alone would misread a helper installed in a login-only
    # dir (~/.local/bin, homebrew, the Docker Desktop bundle) as ABSENT and strip
    # credsStore from the GLOBAL docker config (round-10 finding 6). Require
    # STRONGER evidence: the helper must be absent from a SUPERSET — the process
    # PATH, the common user/system bin dirs, AND (only when the fixed superset
    # already missed, to keep the login-shell cost off the hot path) the
    # interactive login-shell PATH. Any hit leaves credsStore untouched.
    search_dirs = []
    for _d in os.environ.get("PATH", "").split(os.pathsep):
        if _d and _d not in search_dirs:
            search_dirs.append(_d)
    _home = os.path.expanduser("~")
    for _d in (
        f"{_home}/.local/bin", f"{_home}/bin", f"{_home}/.docker/bin",
        "/opt/homebrew/bin", "/opt/homebrew/sbin",
        "/usr/local/bin", "/usr/local/sbin",
        "/usr/bin", "/bin", "/usr/sbin", "/sbin",
        "/Applications/Docker.app/Contents/Resources/bin",
    ):
        if _d and _d not in search_dirs:
            search_dirs.append(_d)
    found = shutil.which(helper, path=os.pathsep.join(search_dirs))
    # Tri-state removal decision (round-11 finding 1). remove_ok is True ONLY when
    # the helper is CONCLUSIVELY absent from every reachable PATH, False when it is
    # present, and None (INDETERMINATE) when the login-shell reachability probe
    # could not be run to a conclusion. Stripping credsStore on an INDETERMINATE
    # result would break authenticated image pulls, so a probe that cannot run
    # (SHELL unset, exec error, timeout, nonzero exit) must PRESERVE the key and
    # surface loud rather than fall back to a destructive removal. Only a probe
    # that RAN and still missed proves absence; the round-10 login-shell
    # reachability intent (a helper reachable only via login shell is present) is
    # preserved by the returncode-0 branch below.
    remove_ok = None
    reason = ""
    if found is not None:
        remove_ok = False
    else:
        login_shell = os.environ.get("SHELL")
        if not login_shell:
            reason = "SHELL is unset, so the login-shell PATH cannot be consulted to confirm the helper is absent"
        else:
            out = None
            try:
                out = subprocess.run(
                    [login_shell, "-lc",
                     "printf \"<<<HSTACK_PATH_BEGIN>>>%s<<<HSTACK_PATH_END>>>\" \"$PATH\""],
                    capture_output=True, text=True, timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                reason = f"login-shell PATH probe via {login_shell!r} could not run: {exc}"
            if out is not None:
                if out.returncode != 0:
                    reason = (
                        f"login-shell PATH probe via {login_shell!r} exited nonzero "
                        f"({out.returncode}): {out.stderr.strip()!r}"
                    )
                else:
                    # Banner-proof extraction (round-12 finding 2). A zero-exit login
                    # shell can print an MOTD/banner from startup files BEFORE the
                    # PATH; splitting the WHOLE stdout on os.pathsep would glue that
                    # banner to the first PATH dir (so it no longer starts with a
                    # slash) and silently DROP a dir that may hold the helper --
                    # stripping a LIVE credsStore. The probe emits the PATH wrapped in
                    # unambiguous sentinels; parse ONLY the bytes between them and
                    # ignore any banner. Absent or malformed sentinels mean the probe
                    # output is not as expected, so treat it as INDETERMINATE and KEEP
                    # credsStore (remove_ok stays None) rather than fall back to a
                    # destructive removal.
                    begin, end = "<<<HSTACK_PATH_BEGIN>>>", "<<<HSTACK_PATH_END>>>"
                    lo = out.stdout.find(begin)
                    hi = out.stdout.find(end, lo + len(begin)) if lo != -1 else -1
                    if lo == -1 or hi == -1:
                        reason = (
                            f"login-shell PATH probe via {login_shell!r} returned no "
                            f"parseable {begin}...{end} sentinel pair (a startup-file "
                            f"banner may have corrupted the output): {out.stdout[:200]!r}"
                        )
                    else:
                        path_str = out.stdout[lo + len(begin):hi]
                        extra = [d for d in path_str.split(os.pathsep) if d.startswith("/")]
                        login_found = shutil.which(helper, path=os.pathsep.join(extra)) if extra else None
                        remove_ok = login_found is None
    if remove_ok is True:
        cfg.pop("credsStore")
        mode = os.stat(p).st_mode & 0o7777
        fd, tmp = tempfile.mkstemp(prefix=".config.json.hb-", dir=os.path.dirname(p))
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(cfg, handle, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, mode)
            os.replace(tmp, p)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
        print(f"REMOVED dangling credsStore={store!r}; helper {helper!r} is absent from the process PATH, common bin dirs, and the login-shell PATH")
    elif remove_ok is None:
        # INDETERMINATE: keep credsStore intact and report loud. The bash caller
        # routes an INDETERMINATE line to problems, never to remediations.
        print(
            f"INDETERMINATE credsStore={store!r} probe: {reason}; KEPT credsStore "
            f"(a probe that cannot prove helper {helper!r} absent must not strip authenticated pulls)"
        )
PY
)"
  creds_rc=$?
  if [[ $creds_rc -ne 0 ]]; then
    problems+=("credsStore probe FAILED parsing ${DOCKER_CFG}: $(echo "$creds_fix" | tail -1)")
  elif [[ "$creds_fix" == INDETERMINATE* ]]; then
    # Probe could not conclusively prove the helper absent: credsStore was KEPT.
    # Surface loud (a problem, NOT a remediation) so a live credential store is
    # never silently stripped on a transient probe failure.
    problems+=("credsStore probe INDETERMINATE for ${DOCKER_CFG}: ${creds_fix} — left credsStore intact (removing it on an unprovable probe would break authenticated image pulls)")
  elif [[ -n "$creds_fix" ]]; then
    remediations+=("auto-fixed ${DOCKER_CFG}: ${creds_fix} (dangling Docker-Desktop credstore breaks colima image pulls)")
  fi
fi

# ── 4. Host disk ────────────────────────────────────────────────────
# capture_cmd runs df through a FRESH mktemp stderr sink (round-20 MEDIUM). The old
# `df 2>"$HB_DIR/.disk-probe.err" | awk` (a) IGNORED the pipeline exit status — the
# assignment rc is awk's, so a failed df read as a benign empty result — and (b)
# reused a FIXED sink whose OPEN failure (HB_DIR write-blocked) made the redirect
# fail BEFORE df ran, then left the diagnostic reading STALE/empty content. CAP_RC
# is df's OWN exit status; CAP_ERR its real stderr, so a probe failure surfaces its
# real cause instead of a masked "df returned nothing".
capture_cmd df -g /System/Volumes/Data
if [[ "$CAP_RC" -ne 0 ]]; then
  problems+=("host-disk probe FAILED: df -g /System/Volumes/Data exited ${CAP_RC}: $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ') — cannot read host free space this tick")
else
  avail_gb="$(printf '%s\n' "$CAP_OUT" | awk 'NR==2 {print $4}')"
  if [[ ! "$avail_gb" =~ ^[0-9]+$ ]]; then
    problems+=("host-disk probe FAILED: df -g rc 0 but no numeric free-GB column for /System/Volumes/Data (parsed '${avail_gb}' from: $(printf '%s' "$CAP_OUT" | tr '\n' ' '))")
  elif [[ "$avail_gb" -lt 30 ]]; then
    problems+=("host disk LOW: ${avail_gb}GB free (<30GB) — disk-full is the known CI-thrash root cause; clear runner _work + ~/.cache")
  fi
fi

# ── 5. Colima VM docker disk (only meaningful when the daemon answers) ──
if [[ "$docker_ok" -eq 1 ]]; then
  # Same fresh-sink capture as §4 (round-20 MEDIUM): a fixed
  # `2>"$HB_DIR/.vm-disk-probe.err"` sink masked a redirect-OPEN failure as an empty
  # `df` result while the trailing awk hid the real pipeline rc. capture_cmd
  # surfaces colima ssh's OWN rc (142 = the 20s with_timeout alarm fired) and its
  # real stderr instead of a stale/empty "could not read".
  capture_cmd with_timeout 20 colima ssh -- df -P /var/lib/docker
  if [[ "$CAP_RC" -ne 0 ]]; then
    problems+=("colima-VM-disk probe FAILED: 'colima ssh -- df -P /var/lib/docker' exited ${CAP_RC} (with_timeout 20; rc 142 = the 20s alarm fired): $(printf '%s' "${CAP_ERR:-<no stderr>}" | tr '\n' ' ')")
  else
    vm_use="$(printf '%s\n' "$CAP_OUT" | awk 'NR==2 {gsub("%","",$5); print $5}')"
    if [[ ! "$vm_use" =~ ^[0-9]+$ ]]; then
      problems+=("colima-VM-disk probe FAILED: df rc 0 but no numeric use% column for /var/lib/docker (parsed '${vm_use}' from: $(printf '%s' "$CAP_OUT" | tr '\n' ' '))")
    elif [[ "$vm_use" -gt 90 ]]; then
      problems+=("colima VM /var/lib/docker at ${vm_use}% (>90%) — image pulls will fail; docker system prune candidates")
    fi
  fi
fi

# ── 6. Host load ────────────────────────────────────────────────────
ncpu="$(sysctl -n hw.ncpu)"
load1="$(sysctl -n vm.loadavg | awk '{print $2}')"
# Numeric-validate the load probe BEFORE the awk comparison (round-20 MEDIUM). awk
# compares a non-numeric load1 (an empty/garbage `sysctl -n vm.loadavg` result) as
# a STRING, so "bogus" > 64 is lexically TRUE and this gate would falsely report
# host-load THRASHING instead of a failed probe. A non-numeric/zero ncpu collapses
# the 4x-core limit the same way, so only compute it once ncpu is validated. §6b's
# divergence backstop keeps its own load1 guard (its slice is test-pinned).
load_limit=0
if [[ "$ncpu" =~ ^[0-9]+$ && "$ncpu" -gt 0 ]]; then
  load_limit=$(( ncpu * 4 ))
fi
if ! [[ "$load1" =~ ^[0-9]+(\.[0-9]+)?$ ]] || [[ "$load_limit" -le 0 ]]; then
  problems+=("host-load probe FAILED: 1-min load '${load1}' (sysctl -n vm.loadavg) or core count '${ncpu}' (sysctl -n hw.ncpu) is empty/non-numeric (4x-core limit '${load_limit}') — cannot evaluate the host-load thrash gate; NOT reporting thrashing on an unreadable probe")
elif awk -v l="$load1" -v lim="$load_limit" 'BEGIN {exit !(l > lim)}'; then
  problems+=("host load THRASHING: 1-min load ${load1} > ${load_limit} (4x ${ncpu} cores) — CI jobs will blow their timeout budgets")
fi

# ── 6b. Runner QoS jail + load-vs-idle divergence ───────────────────
# 2026-07-16 outage class: a hand-rolled sanctuary agent ran `taskpolicy -b` on every
# Runner.Listener/Worker, hard-confining ALL CI (children inherit the policy)
# to the 4 efficiency cores while the 12 P-cores sat idle. Load hit 67 with the
# host 70% IDLE (load counted the E-core run queue, not saturation); reviews
# took 96min, shards stalled in the unit-worker-gate hold, PRs queued for
# hours — and nothing repo-side could see it for days. Two detectors:
#
#   (a) direct: any runner process in the DARWIN_BG priority band. Empirically
#       pinned 2026-07-16: plain renice (the `sanctuary` host guard's policy)
#       keeps `ps pri` at 31 even at nice 15; `taskpolicy -b` drops pri to 4.
#       So pri<=4 = QoS-jailed, never a false positive on renice alone.
#   (b) mechanism-independent backstop: load above 2x cores while the host is
#       >=50% idle. High load on an idle host means runnable work is queueing
#       on a core subset (QoS jail class) or stuck in uninterruptible I/O wait
#       (disk-thrash class) — both are outage precursors, whatever caused them.
#       The `iostat` sample only runs when the cheap load gate already tripped,
#       so a quiet tick never pays for it.
#
# Detect-only, no auto-remediation: the jail is applied by an operator-intent
# agent (keep the Mac responsive); silently overriding it from the heartbeat
# would just make two daemons fight at 60s cadence and hide the drift.
# (a) direct detector. capture_cmd runs pgrep through an mktemp stderr sink so a
# stderr-redirect OPEN failure can never be conflated with pgrep's own rc: a fixed
# 2>"$file" that fails to open returns rc 1 WITHOUT running pgrep, masquerading as
# the benign "no runners matched". rc>1 = a real ENUMERATION ERROR (syntax/fatal,
# or mktemp itself failing → rc 127): fail loud, because a blind pgrep here would
# silently disarm the priority-band detector and report healthy while every runner
# sits QoS-jailed. rc=1 (no match → empty pid list, loop skipped) stays benign.
#
# ANCHORED on argv[0] — the EXECUTABLE — never on a name or path anywhere in the
# command line. `pgrep -f` matches the whole command line, so an unanchored
# pattern matches any process that merely MENTIONS a runner binary — including a
# policy agent's own lookup, e.g.
#
#     7699 pgrep -f Runner.Listener|Runner.Worker|runsvc.sh
#
# which is a child of a background-QoS parent and therefore reads pri=4: the
# detector reported that pgrep as a QoS-JAILED runner (measured live on a
# consumer host 2026-07-30: 25 matches for 24 real binaries). Requiring only a
# `/bin*/Runner.*` PATH is not enough either: `policy-agent --inspect
# /opt/actions-runner/bin/Runner.Worker` carries one in its arguments. Real
# runners always EXECUTE from `<runner_root>/bin/Runner.Listener` or
# `<runner_root>/bin.<version>/Runner.Worker`, so the pattern requires that path
# as the first word of the command line, ending at an argv boundary. (macOS
# `pgrep -x` is no substitute: it matches the basename of argv[0], so a mention
# passed as argv[0] matches it while a real runner's full argv does not.)
#
# The first word cannot contain whitespace, so a runner root that does would
# silently disarm this detector; that configuration is reported instead.
case "${RUNNERS_ROOT}" in
  *[[:space:]]*)
    problems+=("runner QoS-jail probe BLIND for runners under '${RUNNERS_ROOT}': the root contains whitespace, and the detector identifies a runner by its executable path as the FIRST word of the command line, which cannot contain whitespace — cannot rule out a QoS jail on this pool; move the runner root to a whitespace-free path")
    ;;
esac
capture_cmd pgrep -f "^[^[:space:]]*/bin[^/]*/Runner\.(Listener|Worker)([[:space:]]|$)"
qos_runner_pids="$CAP_OUT"
qos_pgrep_rc="$CAP_RC"
qos_pgrep_err="$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
if [[ "$qos_pgrep_rc" -gt 1 ]]; then
  problems+=("runner QoS-jail probe FAILED: pgrep could not enumerate Runner.(Listener|Worker) processes (rc=${qos_pgrep_rc}: ${qos_pgrep_err}) — the priority-band jail detector is BLIND this tick, cannot rule out a QoS jail")
fi
jailed_runner_pids=""
qos_ps_failures=""
# pgrep emits bare numeric PIDs (no spaces/globs), so the word-split is safe;
# bash 3.2 (launchd's /bin/bash) has no mapfile. Do not "fix" per SC2086.
# shellcheck disable=SC2086
for runner_pid in $qos_runner_pids; do
  # Same mktemp-sink capture: a ps lookup FAILURE for a still-live runner must be
  # distinguishable from the benign exit race AND carry ps's stderr cause.
  capture_cmd ps -o pri= -p "$runner_pid"
  ps_rc="$CAP_RC"
  ps_err="$(printf '%s' "$CAP_ERR" | tr '\n' ' ')"
  runner_pri="$(printf '%s' "$CAP_OUT" | tr -d ' ')"
  if [[ "$ps_rc" -eq 0 && "$runner_pri" =~ ^[0-9]+$ ]]; then
    if [ "$runner_pri" -le 4 ]; then
      if python3 "$SCRIPT_DIR/ci_heartbeat_hllm_holds.py" "$runner_pid" "Runner"; then continue; fi
      jailed_runner_pids="$jailed_runner_pids $runner_pid"
    fi
  elif kill -0 "$runner_pid" 2>/dev/null; then
    # ps yielded no usable priority for a runner that is STILL ALIVE (kill -0
    # succeeds) — a real lookup FAILURE, NOT the benign exit race. A jailed
    # (pri<=4) runner must not hide behind it, so surface it with ps's cause.
    qos_ps_failures="$qos_ps_failures ${runner_pid}(ps_rc=${ps_rc},stderr='${ps_err}')"
  fi
  # else: pid gone between pgrep and ps (kill -0 fails) — benign exit race, skip
done
if [ -n "$jailed_runner_pids" ]; then
  problems+=("runner QoS-JAILED (pri<=4 DARWIN_BG):${jailed_runner_pids} — a background-QoS policy (taskpolicy -b) is confining CI to the efficiency cores and children inherit it; CI will crawl at high load while the host sits idle. Fix: taskpolicy -B -p <pid>, then run the hstack sanctuary host guard (hstack host-guard install sanctuary --replace-legacy), which clears background QoS with taskpolicy -B every tick and retires a hand-rolled policy agent")
fi
if [ -n "$qos_ps_failures" ]; then
  problems+=("runner QoS-jail probe FAILED: ps -o pri= could not read priority for still-live runner pid(s)${qos_ps_failures} — a QoS-jailed (pri<=4) runner could be hiding behind the lookup failure; cannot confirm jail state this tick")
fi
# Guard the arithmetic exactly like §6's load_limit: a non-numeric ncpu (a garbage
# `sysctl -n hw.ncpu`) fed straight to `$(( ncpu * 2 ))` is read by bash as a
# variable NAME, dereferenced, found unset, and under `set -u` ABORTS the whole tick
# — so §§7–11 never run and the load-probe failure is never recorded. Fail toward
# divergence_limit=0, which the guard just below reports as a probe failure.
divergence_limit=0
if [[ "$ncpu" =~ ^[0-9]+$ && "$ncpu" -gt 0 ]]; then
  divergence_limit=$(( ncpu * 2 ))
fi
