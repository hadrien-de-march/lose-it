#!/usr/bin/env bash
# gc-orphaned-ci-stacks.sh — reap docker compose stacks whose owning GitHub
# Actions run is OVER, keyed on an AUTHORITATIVE oracle rather than a heuristic.
#
# WHY THIS EXISTS, and why it is not gc-stale-docker-stacks.sh.
#
# A CI lane brings up a run-scoped compose stack (own project, ports, subnet).
# The lane tears it down on every path it can observe; the one it cannot is
# SIGKILL — the runner kills a job that outlives its cancellation grace, and no
# trap runs. The reference consumer measured finished runs leaving Postgres +
# Redis containers `Up 21 hours (healthy)`, and per-attempt image tags filling
# the Docker VM. This script is the untrappable-SIGKILL backstop.
#
# gc-stale-docker-stacks.sh cannot do it: it reaps containers only in a
# DEFINITELY-done state (`exited`/`dead`) and never a running one, because it
# cannot tell a live sandbox from a leaked one. A leaked stack IS running and
# healthy, and its Postgres writes WAL forever, so every local signal (state,
# uptime, mtime) says "busy". So this script does not guess: a run-scoped
# project name embeds the GitHub run id, and GitHub knows whether that run is
# over. That observation is what makes reaping a RUNNING container safe.
#
# DIVISION OF LABOUR (they do not overlap):
#   * this script        — projects whose NAME carries a run id + attempt,
#                          decided by the run-status oracle;
#   * gc-stale-docker-stacks.sh — everything else, by state + staleness.
#
# THE RERUN HAZARD is closed in the PRODUCER, not here: a rerun reusing a
# finished run's project would reuse its named volumes, and no check made from
# outside is atomic with a remote run-status read. So a claimable name MUST carry
# the run ATTEMPT (`<slug>-<lane>[-<k>of<n>]-<run_id>-<attempt>[-<suffix>]`, the
# `ci_stack_reaper` knob — hstack.ci_stack_reaper_policy), so a rerun gets a
# different project and can never adopt this attempt's data. A run-id-only or
# hand-made name is simply not claimed. Kept as DEFENCE IN DEPTH:
#   * containers are removed only if they predate the run's completion;
#   * volumes and networks are removed WITHOUT `--force`, so the daemon refuses
#     while anything still references them;
#   * the image helper verifies the exact canonical tag and any Compose
#     ownership labels, refuses ANY remaining container reference, and calls
#     unforced `docker image rm` on one exact tag;
#   * `--min-age-minutes` is a settling window that also absorbs clock skew.
# There is no `docker system prune`, wildcard, or age-only rule anywhere here.
#
# Usage:
#   gc-orphaned-ci-stacks.sh [--min-age-minutes N] [--gh-timeout-seconds N]
#                            [--docker-timeout-seconds N] [--max-seconds N]
#                            [--dry-run]
# Defaults: min-age-minutes=15, gh-timeout-seconds=20,
# docker-timeout-seconds=60 (per docker call), max-seconds=120.
#
# Inputs (env): REPO (owner/name, required), GH_TOKEN (required), GITHUB_API_URL
# (default https://api.github.com). Needs curl and python3 — never `gh`.
#
# Exit codes:
#   0  success (incl. docker absent, no lane configured, and dry-run)
#   4  argv error
#   5  the sweep is INCOMPLETE: a teardown failed, a resource or a run could
#      not be read or dated (its stack is KEPT), or the --max-seconds budget
#      ran out with projects left unexamined (truncated=1)
#   6  a docker listing failed, the daemon did not answer, or curl/python3 is
#      missing — NOTHING was
#      reaped: a listing that failed must never read as "there is nothing here".
set -euo pipefail

# The ownership pattern, rendered from `.hstack.yaml` `ci_stack_reaper.lanes`.
# Groups: 1 lane, 2 shard tag, 3 run id, 4 attempt, 5 suffix. Empty = no lane.
RUN_SCOPED_PROJECT_RE=''
# Every lane's EXACT stack shape (shard required/forbidden/optional): a name must
# match this too, so the union above never widens a lane (hstack#2382).
RUN_SCOPED_SHAPE_RE=''
# The projects whose built image is claimable (e.g. only `...-<attempt>-app`);
# empty = no image is claimable.
RUN_IMAGE_PROJECT_RE=''
# The compose service whose built image is `<project>-<service>:latest`;
# empty = no image is reaped (`ci_stack_reaper.image_service`).
RUN_IMAGE_SERVICE=''

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

MIN_AGE_MINUTES=15
GH_TIMEOUT_SECONDS=20
# Wall for ONE docker call: a daemon that accepts the connection and never
# answers would otherwise wedge the tick (review round 2 on hstack#2326).
DOCKER_TIMEOUT_SECONDS=60
# Seconds a probe may take to honour SIGTERM before it is SIGKILLed.
TIMEOUT_KILL_GRACE=5
MAX_SECONDS=120
DRY_RUN=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --gh-timeout-seconds|--docker-timeout-seconds|--max-seconds|--min-age-minutes)
      [[ $# -ge 2 ]] || { printf 'gc-orphaned-ci-stacks: %s requires a value\n' "$1" >&2; exit 4; }
      case "$1" in
        --gh-timeout-seconds) GH_TIMEOUT_SECONDS="$2" ;;
        --docker-timeout-seconds) DOCKER_TIMEOUT_SECONDS="$2" ;;
        --max-seconds) MAX_SECONDS="$2" ;;
        --min-age-minutes) MIN_AGE_MINUTES="$2" ;;
      esac
      shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) printf 'gc-orphaned-ci-stacks: unknown argument %s\n' "$1" >&2; exit 4 ;;
  esac
done

for _pair in "--min-age-minutes:${MIN_AGE_MINUTES}" "--gh-timeout-seconds:${GH_TIMEOUT_SECONDS}" \
             "--docker-timeout-seconds:${DOCKER_TIMEOUT_SECONDS}" "--max-seconds:${MAX_SECONDS}"; do
  [[ "${_pair#*:}" =~ ^[0-9]+$ ]] \
    || { printf 'gc-orphaned-ci-stacks: %s must be a non-negative integer, got %s\n' "${_pair%%:*}" "${_pair#*:}" >&2; exit 4; }
done

# Hard production floor, mirroring gc-stale-docker-stacks.sh: production stacks
# are `<prefix>_repo`. Always applied — over-matching here only ever KEEPS.
PROD_FLOOR='*_repo*'

reaped=0; would_reap=0; kept_live=0; kept_young=0; kept_unknown=0; rerun_guarded=0; errors=0

log() { printf 'gc-orphaned-ci-stacks: %s\n' "$*"; }
# Diagnostics go to STDERR: run_state() runs inside a command substitution, so a
# warning on stdout would be swallowed into the caller's variable unseen.
warn() { printf 'gc-orphaned-ci-stacks: %s\n' "$*" >&2; }
summary() {
  log "summary reaped=${reaped} would_reap=${would_reap} kept_live=${kept_live} kept_young=${kept_young} kept_unknown=${kept_unknown} rerun_guarded=${rerun_guarded} errors=${errors} truncated=${1}"
}

# Run a command with a hard wall-clock bound (macOS ships no coreutils
# `timeout`). Polls rather than racing a `( sleep N; kill ) &` watchdog, whose
# orphaned `sleep` would hold our stdout pipe. `set -m` puts the probe in its
# OWN process group so the signals reach any grandchild holding that pipe too;
# TERM escalates to an uncatchable KILL after a bounded grace, because a probe
# that ignores TERM would otherwise wedge `wait` — and with it every later tick.
# Liveness is read on the GROUP (`kill -0 -PGID`), never the leader alone: a
# leader that exits while a descendant keeps our pipe open would otherwise end
# the wait early, skip the kill, and leave the caller blocked on that pipe.
with_timeout() {
  local secs="$1"; shift
  set -m
  "$@" </dev/null &  # never the caller's stdin: the main loop reads its inventory from it
  local cmd_pid=$! waited=0 rc=0 grace=0
  set +m
  # Polled in tenths of a second: every docker call goes through here, so a
  # whole-second poll would add a second to each of them.
  while (( waited < secs * 10 )) && kill -0 -"$cmd_pid" 2>/dev/null; do
    sleep 0.1
    waited=$(( waited + 1 ))
  done
  if kill -0 -"$cmd_pid" 2>/dev/null; then
    # Named HERE, on stderr: the caller only sees exit 124, so without this a
    # stalled `docker volume ls` reads as a generic listing failure.
    warn "TIMEOUT: \`$*\` gave no answer within its ${secs}s wall — terminating it"
    kill -TERM -"$cmd_pid" 2>/dev/null || kill -TERM "$cmd_pid" 2>/dev/null || true
    while (( grace < TIMEOUT_KILL_GRACE )) && kill -0 -"$cmd_pid" 2>/dev/null; do
      sleep 1
      grace=$(( grace + 1 ))
    done
    if kill -0 -"$cmd_pid" 2>/dev/null; then
      warn "probe group ${cmd_pid} ignored SIGTERM for ${TIMEOUT_KILL_GRACE}s — escalating to SIGKILL"
      kill -KILL -"$cmd_pid" 2>/dev/null || kill -KILL "$cmd_pid" 2>/dev/null || true
    fi
    wait "$cmd_pid" 2>/dev/null || true
    return 124
  fi
  wait "$cmd_pid" || rc=$?
  return "$rc"
}

if [[ -z "$RUN_SCOPED_PROJECT_RE" ]]; then
  log "no run-scoped lane is configured (.hstack.yaml ci_stack_reaper.lanes is empty) — no project name is claimable, nothing to do"
  summary 0
  exit 0
fi

if ! command -v docker >/dev/null 2>&1; then
  log "docker not on PATH — nothing to do"
  summary 0
  exit 0
fi

# EVERY docker call — here, in the sourced gc_stack_docker.sh, and through the
# image helper — runs under a wall, so an unresponsive daemon is a reported
# failure, never a wedged tick. Defined only after the PATH probe above, which
# must see the real binary.
docker() {
  with_timeout "$DOCKER_TIMEOUT_SECONDS" command docker "$@"
}

# A docker BINARY with an unreachable daemon is not "no docker": the leak is
# going unexamined, so it must not exit 0 with a clean summary.
docker_rc=0
docker_err="$(docker info 2>&1 >/dev/null)" || docker_rc=$?
if (( docker_rc != 0 )); then
  if (( docker_rc == 124 )); then
    docker_err="docker info gave no answer within ${DOCKER_TIMEOUT_SECONDS}s"
  fi
  warn "ERROR: docker is installed but its daemon did not answer, so NOTHING was examined: ${docker_err%%$'\n'*}"
  errors=1
  summary 0
  exit 6
fi

: "${REPO:?gc-orphaned-ci-stacks: REPO (owner/name) must be set}"
: "${GH_TOKEN:?gc-orphaned-ci-stacks: GH_TOKEN must be set}"
for _tool in curl python3; do
  if ! command -v "$_tool" >/dev/null 2>&1; then
    warn "ERROR: \`$_tool\` is not on PATH, so no run's status can be read and NOTHING was examined — install it on this host (on a Linux CI box: linux_runners.provisioning.packages)"
    errors=1
    summary 0
    exit 6
  fi
done

# shellcheck source=scripts/gc_stack_docker.sh
source "${SCRIPT_DIR}/gc_stack_docker.sh"

# The run id embedded in a project name, or nothing when the name is not the
# claimable shape. A miss is a KEEP, never a guess. Anchored end to end, so the
# run id must sit exactly where the generator puts it.
project_run_id() {
  # The shape check comes first: BASH_REMATCH must be the PROJECT pattern's groups.
  if [[ -n "$RUN_SCOPED_SHAPE_RE" && "$1" =~ $RUN_SCOPED_SHAPE_RE && "$1" =~ $RUN_SCOPED_PROJECT_RE ]]; then
    printf '%s' "${BASH_REMATCH[3]}"
  fi
  return 0
}

# "<status> <finished_at>" for a run, or a non-zero return when GitHub could
# not be asked. An unreadable or timed-out run is a KEEP.
# A run's "<status> <updated_at>" from the REST API, with curl + python3: tools
# every supported host already has (both are in the default Linux provisioning
# packages; `gh` is NOT — review on hstack#2340, where a freshly provisioned box
# failed every tick on command-not-found). The token goes in a header FILE
# (mktemp, 0600), never argv, where any local user's `ps` could read it.
fetch_run_state() {   # $1 run id, $2 the header file run_state owns
  curl -sS --fail --max-time "$GH_TIMEOUT_SECONDS" -H @"$2" -H 'Accept: application/vnd.github+json' \
    "${GITHUB_API_URL:-https://api.github.com}/repos/${REPO}/actions/runs/${1}" \
    | python3 -c "$RUN_STATE_PY"
}
# A missing `status` key raises, so a malformed answer is an unreadable run (a KEEP).
# A null or empty status exits non-zero too: `str(None)` printed "None", which
# the judge read as a live status — kept_live, and the sweep exited 0 having
# judged nothing. Now it is an unreadable run: kept_unknown, an error, exit 5.
RUN_STATE_PY='import json, sys
run = json.load(sys.stdin)
status = run["status"]
if not isinstance(status, str) or not status.strip():
    sys.exit("run answered without a status: status=" + json.dumps(status))
print(status + " " + str(run.get("updated_at") or ""), end="")'

# The token's header file is created and removed HERE, in the supervising scope,
# never inside the probe: with_timeout may SIGKILL the probe's whole group, and
# a probe that owned the file would leave the token on the host (hstack#2347).
run_state() {
  local run_id="$1" raw rc=0 header
  if ! header="$(mktemp)"; then
    warn "WARNING: cannot create a header file for run ${run_id} — KEEPING its stack"
    return 1
  fi
  if printf 'Authorization: Bearer %s\n' "$GH_TOKEN" > "$header"; then
    raw="$(with_timeout "$GH_TIMEOUT_SECONDS" fetch_run_state "$run_id" "$header" 2>&1)" || rc=$?
  else
    raw="cannot write the header file ${header}"; rc=1
  fi
  rm -f "$header"
  if [[ "$rc" -ne 0 ]]; then
    # EVERY line, joined: the probe's own error AND the timeout's escalation.
    warn "WARNING: cannot read run ${run_id} (rc=${rc}: ${raw//$'\n'/ | }) — KEEPING its stack"
    return 1
  fi
  printf '%s' "$raw"
}

# Seconds since an ISO-8601 instant; empty when unparseable.
age_seconds() {
  python3 "${SCRIPT_DIR}/gc_stack_time.py" age "$1"
}

# judge_project PROJECT — 0 when its run is over and settled (sets
# finished_epoch), 1 when it is kept (the counter is already moved).
# Fill the CALLER's ``age`` with how long ago run $2 finished ($3) and return 0
# when that is past the settling window; otherwise count the keep (and the error,
# for an unparseable time) and return 1. Split out of judge_project.
_finished_long_enough() {
  local project="$1" run_id="$2" finished_at="$3"
  # Empty, not a negative sentinel, is "unparseable": `[[ "" -lt N ]]` reads an
  # empty string as 0, which would pass as a perfectly fresh timestamp.
  age="$(age_seconds "$finished_at")"
  if [[ -z "$age" ]]; then
    warn "WARNING: run ${run_id} has an unparseable finish time '${finished_at}' — KEEPING ${project}"
    kept_unknown=$(( kept_unknown + 1 )); errors=$(( errors + 1 )); return 1
  fi
  if [[ "$age" -lt "$min_age_seconds" ]]; then
    log "keeping ${project}: run ${run_id} finished ${age}s ago, under the ${min_age_seconds}s settling window"
    kept_young=$(( kept_young + 1 )); return 1
  fi
}

judge_project() {
  local project="$1" run_id state status finished_at age
  run_id="$(project_run_id "$project")"
  [[ -n "$run_id" ]] || return 1
  # An unanswerable run KEEPS its stack, and is also an ERROR: the sweep is
  # incomplete, so the tick must not exit 0 as if it had judged everything.
  if ! state="$(run_state "$run_id")"; then
    kept_unknown=$(( kept_unknown + 1 )); errors=$(( errors + 1 )); return 1
  fi
  status="${state%% *}"
  finished_at="${state#* }"
  if [[ "$status" != "completed" ]]; then
    log "keeping ${project}: run ${run_id} is ${status}"
    kept_live=$(( kept_live + 1 )); return 1
  fi
  _finished_long_enough "$project" "$run_id" "$finished_at" || return 1
  # One reading of the clock serves both comparisons.
  finished_epoch=$(( $(date +%s) - age ))
  log "reaping ${project}: run ${run_id} completed ${age}s ago"
}

# Count one judged project. A DRY RUN reports `would_reap`, never `reaped`, and
# a project nothing was removed from is not a reap.
reap_and_count() {
  local project="$1"
  if ! reap_project "$project" "$finished_epoch"; then
    warn "ERROR: teardown of ${project} was incomplete — resources may remain"
    errors=$(( errors + 1 )); return 0
  fi
  if (( removed_here > 0 )); then
    reaped=$(( reaped + 1 ))
  elif (( would_remove_here > 0 )); then
    would_reap=$(( would_reap + 1 ))
  else
    kept_live=$(( kept_live + 1 ))
  fi
}

min_age_seconds=$(( MIN_AGE_MINUTES * 60 ))
started_at="$SECONDS"
deadline_hit=0

inventory="$(mktemp)" || { warn "ERROR: cannot create a temporary file for the inventory"; exit 5; }
trap 'rm -f "$inventory"' EXIT
if ! collect_inventory "$inventory"; then
  warn "ERROR: a docker listing failed — refusing to act on a partial inventory (nothing was reaped)"
  errors=1
  summary 0
  exit 6
fi

while IFS= read -r project; do
  [[ -n "$project" ]] || continue
  # Whole-run bound: per-call timeouts alone still add up. Stopping early is
  # safe (the next tick resumes) but must SAY so.
  if (( SECONDS - started_at >= MAX_SECONDS )); then
    deadline_hit=1
    warn "budget of ${MAX_SECONDS}s exhausted — stopping early; remaining projects are examined on the next tick"
    break
  fi
  # shellcheck disable=SC2254  # PROD_FLOOR is a glob on purpose.
  case "$project" in
    $PROD_FLOOR) continue ;;
  esac
  judge_project "$project" || continue
  reap_and_count "$project"
done < "$inventory"

summary "$deadline_hit"
[[ "$errors" -eq 0 && "$deadline_hit" -eq 0 ]] || exit 5

