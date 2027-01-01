#!/usr/bin/env bash
# ci-compose-up.sh — robustly bring up a CI docker-compose stack on a
# SHARED self-hosted Docker daemon under high concurrency.
#
# Observed on the shared macOS runner pool during merge bursts: several
# runs each run `docker compose up` at once, and the per-run compose
# network creation fails with
#   "failed to set up container networking: network <project>_default"
#   "Error response from daemon: ... Pool overlaps with other one ..."
#   "##[error]Docker compose failed after 3 attempts"
# burning a whole job slot on an infra error. Three compounding causes,
# each handled here:
#
#   1. Concurrent `docker network create` on ONE daemon race on the
#      daemon's network/iptables subsystem. We serialize ONLY the
#      network-creation phase behind a host-wide lock (`docker compose
#      create`), then start + healthcheck-wait OUTSIDE the lock
#      (`up --no-recreate --wait`) so the slow healthcheck wait still
#      runs fully in parallel across runs. macOS has no `flock`, so the
#      lock is an atomic `mkdir` keyed on the holder PID: it is reclaimed
#      ONLY from a dead holder (never a live but slow `create`), and is
#      released ONLY by the process that holds it.
#
#   2. Two runs computing the SAME explicit /28 CI_SUBNET collide. On a
#      network-conflict error we advance CI_SUBNET to the next /28 in the
#      198.18.0.0/15 ring (8192 slots) and retry, instead of failing.
#
#   3. Transient daemon hiccups: retry up to CI_COMPOSE_UP_ATTEMPTS with
#      linear backoff, running the stale-network cleanup between attempts.
#
# Usage: ci-compose-up.sh <compose-file>
# Env:
#   CI_SUBNET                  (required) initial /28, e.g. 198.18.3.16/28
#   CI_DB_PORT, CI_REDIS_PORT  passed through to compose as DB_PORT/REDIS_PORT
#   CI_COMPOSE_RESOLVED_ENV    optional file that receives the final CI_DB_PORT, CI_REDIS_PORT and CI_SUBNET of a
#                              healthy stack; naming it also lets an occupied host port advance to the next one
#   CI_COMPOSE_UP_ATTEMPTS     default 6
#   CI_NET_LOCK_DIR            default /tmp/<slug>-ci-netcreate.lock (repo.slug,
#                              baked by hstack sync; one lock per repo on a host)
#   CI_NET_LOCK_WAIT_SECONDS   default 600 — max wait for a live lock holder
#   CI_CLEANUP_SCRIPT          default: sibling cleanup-ci-docker-state.sh
#
# Exit 0 on a healthy stack; non-zero (loud) after exhausting attempts.
set -euo pipefail

# The file of an earlier run goes before anything else can fail: a gate that finds one reads the ports of a stack that
# is up. A file that cannot be replaced is refused and left alone.
resolved_env="${CI_COMPOSE_RESOLVED_ENV:-}"
if [ -n "$resolved_env" ]; then
  if [[ -L "$resolved_env" || ( -e "$resolved_env" && ! -f "$resolved_env" ) || ! -d "$(dirname -- "$resolved_env")" ]]; then
    echo "ci-compose-up: ERROR: CI_COMPOSE_RESOLVED_ENV='$resolved_env' must be a plain file in an existing directory (no symlink)" >&2
    exit 2
  fi
  rm -f -- "$resolved_env"
fi

compose_file="${1:?usage: ci-compose-up.sh <compose-file>}"
attempts="${CI_COMPOSE_UP_ATTEMPTS:-6}"
# Rendered from .hstack.yaml repo.slug — never a particular consumer's name in
# the canonical file. Single-quoted: the slug is validated, and quoted as data.
default_lock_dir='/tmp/loseit-ci-netcreate.lock'
lock_dir="${CI_NET_LOCK_DIR:-${default_lock_dir}}"
lock_wait="${CI_NET_LOCK_WAIT_SECONDS:-600}"
script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cleanup_script="${CI_CLEANUP_SCRIPT:-${script_dir}/cleanup-ci-docker-state.sh}"
: "${CI_SUBNET:?CI_SUBNET must be set (initial /28, e.g. 198.18.3.16/28)}"
# Require the port contract rather than masking an unset/renamed var with a
# `:-` default (which would let compose fall back to default ports and start
# a collision-prone stack instead of failing loud on the env regression).
: "${CI_DB_PORT:?CI_DB_PORT must be set by the workflow port step}"
: "${CI_REDIS_PORT:?CI_REDIS_PORT must be set by the workflow port step}"

# hstack#1270: direct ``docker compose create/up`` CI stacks bypass
# compose-run-traced.sh, so they must stamp their own ephemeral resources for
# the daemon's Docker reaper. Fail closed if the compose config cannot be
# parsed or the override cannot be written; otherwise the direct stack would
# start unlabelled and recreate the leak this helper is preventing.
compose_args=(-f "$compose_file")
_gc_override=""
_resolved_candidate=""

# shellcheck disable=SC2329  # invoked by trap
_cleanup_gc_override() {
  if [[ -n "${_gc_override:-}" ]]; then
    rm -f "$_gc_override" 2>/dev/null || true
  fi
  if [[ -n "$_resolved_candidate" ]]; then
    rm -f -- "$_resolved_candidate"
  fi
}
trap _cleanup_gc_override EXIT

_build_gc_label_override() {
  local _gc_cfg_err _gc_py_err _gc_config_json _gc_override_body
  local -a _gc_profile_args=()
  _gc_compose_profile_args

  _gc_cfg_err="${TMPDIR:-/tmp}/ci-compose-gc-cfg-$$.err"
  _gc_py_err="${TMPDIR:-/tmp}/ci-compose-gc-py-$$.err"
  if _gc_config_json="$(DB_PORT="$CI_DB_PORT" REDIS_PORT="$CI_REDIS_PORT" \
      docker compose -f "$compose_file" ${_gc_profile_args[@]+"${_gc_profile_args[@]}"} config --format json 2>"$_gc_cfg_err")"; then
    if ! _gc_override_body="$(printf '%s' "$_gc_config_json" | _gc_label_override_yaml 2>"$_gc_py_err")"; then
      echo "ci-compose-up: could not build required GC-label override:" >&2
      sed 's/^/  /' "$_gc_py_err" >&2 || true
      return 1
    fi
    _gc_write_label_override || return 1
  else
    echo "ci-compose-up: could not read compose config for required GC labelling; refusing to start unlabelled direct CI stack:" >&2
    sed 's/^/  /' "$_gc_cfg_err" >&2 || true
    return 1
  fi
  rm -f "$_gc_cfg_err" "$_gc_py_err" 2>/dev/null || true
}

# Every compose profile as ``--profile NAME`` arguments in _gc_profile_args, so profiled services get labelled
# too. Enumeration failing is non-fatal: the reaper's name/anonymous fallback still covers them.
# Split out of _build_gc_label_override for the size cap (#1489); runs in its scope.
_gc_compose_profile_args() {
  local _gc_profiles _gc_profile _gc_prof_err
  _gc_prof_err="${TMPDIR:-/tmp}/ci-compose-gc-prof-$$.err"
  if _gc_profiles="$(DB_PORT="$CI_DB_PORT" REDIS_PORT="$CI_REDIS_PORT" \
      docker compose -f "$compose_file" config --profiles 2>"$_gc_prof_err")"; then
    while IFS= read -r _gc_profile; do
      if [[ -n "$_gc_profile" ]]; then
        _gc_profile_args+=(--profile "$_gc_profile")
      fi
    done <<< "$_gc_profiles"
  else
    echo "ci-compose-up: could not enumerate compose profiles for GC labelling (non-fatal; profiled deps may need the reaper name/anonymous fallback):" >&2
    sed 's/^/  /' "$_gc_prof_err" >&2 || true
  fi
  rm -f "$_gc_prof_err" 2>/dev/null || true
}

# Read ``docker compose config --format json`` on stdin and print the override that labels every service and
# every non-external volume and network ``com.hstack.gc: "ephemeral"``. External volumes and NETWORKS
# (hstack#1443) are operator-owned, and Compose rejects labels merged onto resources declared external.
_gc_label_override_yaml() {
  python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except (json.JSONDecodeError, ValueError) as exc:
    sys.stderr.write(
        "could not parse \"docker compose config --format json\" output: %s" % exc
    )
    sys.exit(1)
sections = []
for kind in ("services", "volumes", "networks"):
    entries = (data.get(kind) or {}).items()
    names = [n for n, spec in entries if kind == "services" or not (spec or {}).get("external")]
    labels = ["  %s:\n    labels:\n      com.hstack.gc: \"ephemeral\"" % json.dumps(n) for n in names]
    if labels:
        sections.append(kind + ":\n" + "\n".join(labels))
sys.stdout.write("\n".join(sections))
'
}

# Write a non-empty override next to the compose file's arguments; refuse to start when it carried
# diagnostics or cannot be written, so a direct CI stack never starts unlabelled.
# Split out of _build_gc_label_override for the size cap (#1489); runs in its scope.
_gc_write_label_override() {
  if [[ -s "$_gc_py_err" ]]; then
    echo "ci-compose-up: GC-label override produced diagnostics; refusing to start unlabelled direct CI stack:" >&2
    sed 's/^/  /' "$_gc_py_err" >&2 || true
    return 1
  elif [[ -n "$_gc_override_body" ]]; then
    _gc_override="${TMPDIR:-/tmp}/ci-compose-gc-override-$$.yml"
    if printf '%s\n' "$_gc_override_body" >"$_gc_override"; then
      compose_args=(-f "$compose_file" -f "$_gc_override")
    else
      echo "ci-compose-up: could not write required GC-label override at $_gc_override; refusing to start unlabelled direct CI stack" >&2
      _gc_override=""
      return 1
    fi
  fi
}

# --- resolved endpoints. A host port that another stack holds is replaced by the next one ONLY when the caller
# named a file to read the final ports from. Any other caller would connect its tests to whoever holds the port
# it asked for, so it keeps the plain retry on the same ports.

# Refuse ports that cannot be counted up, before any stack exists.
_check_countable_ports() {
  local name
  for name in CI_DB_PORT CI_REDIS_PORT; do
    if ! [[ "${!name}" =~ ^[1-9][0-9]{0,4}$ ]] || (( ${!name} > 65535 )); then
      echo "ci-compose-up: ERROR: $name='${!name}' must be a port number from 1 to 65535" >&2
      exit 2
    fi
  done
  if [ "$CI_DB_PORT" = "$CI_REDIS_PORT" ]; then
    echo "ci-compose-up: ERROR: CI_DB_PORT and CI_REDIS_PORT are both $CI_DB_PORT; two services cannot publish one host port" >&2
    exit 2
  fi
}

# Written beside the target and renamed, so a reader sees the whole file or none.
_publish_resolved_env() {
  _resolved_candidate="${resolved_env}.candidate.$$"
  if ! (umask 077 && printf 'CI_DB_PORT=%s\nCI_REDIS_PORT=%s\nCI_SUBNET=%s\n' \
          "$CI_DB_PORT" "$CI_REDIS_PORT" "$CI_SUBNET" > "$_resolved_candidate") \
      || ! mv -f -- "$_resolved_candidate" "$resolved_env"; then
    echo "ci-compose-up: ERROR: the stack is up, but its ports could not be written to CI_COMPOSE_RESOLVED_ENV='$resolved_env'" >&2
    return 1
  fi
}

# Move the port variable $1 to the next number that is not $2 when a line of the docker output $3 says it is taken.
_rotate_busy_port() {
  local name="$1" old="${!1}" other="$2" busy next
  busy="$(grep -iE 'port is already allocated|address already in use' <<<"$3")" || [ $? -eq 1 ]
  [[ "$busy" =~ :${old}([^0-9]|$) ]] || return 0
  next=$(( old >= 65535 ? 20000 : old + 1 ))
  if [ "$next" = "$other" ]; then
    next=$(( next >= 65535 ? 20000 : next + 1 ))
  fi
  printf -v "$name" '%s' "$next"
  echo "ci-compose-up: ${name} ${old} is occupied — advancing to ${next}" >&2
}

if [ -n "$resolved_env" ]; then
  _check_countable_ports
fi
_build_gc_label_override

# --- /28 ring over 198.18.0.0/15: index in [0,8192) <-> 198.A.B.C/28 ----
# Mirrors the assignment in the consumer workflow so a re-pick lands on a
# valid, in-range, daemon-unused /28.
_subnet_to_index() {  # 198.A.B.C/28 -> index
  local ip="${1%/*}" oct2 oct3 oct4
  IFS=. read -r _ oct2 oct3 oct4 <<<"$ip"
  echo $(( (oct2 - 18) * 4096 + oct3 * 16 + oct4 / 16 ))
}
_index_to_subnet() {  # index -> 198.A.B.C/28 (wraps within the /15)
  local idx=$(( ( $1 % 8192 + 8192 ) % 8192 ))
  local rem=$(( idx % 4096 ))
  echo "198.$(( 18 + idx / 4096 )).$(( rem / 16 )).$(( ( rem % 16 ) * 16 ))/28"
}

# --- stale-network cleanup runner: never silently swallow a missing or
# failing helper (retries must not run without the promised cleanup
# unannounced).
_run_cleanup() {
  if [ ! -f "$cleanup_script" ]; then
    echo "ci-compose-up: warning: cleanup helper not found at '$cleanup_script' — skipping stale-network cleanup" >&2
    return 0
  fi
  bash "$cleanup_script" \
    || echo "ci-compose-up: warning: cleanup helper '$cleanup_script' exited non-zero (continuing)" >&2
}

# --- portable host lock (macOS has no flock): atomic mkdir keyed on a
# LIVE holder PID. `_lock_state` records the outcome so the matching
# `_release_lock` only ever removes a lock THIS process holds:
#   held    — we own it; release removes it.
#   timeout — a LIVE holder kept it past the wait cap; we did NOT create
#             and must NOT release (the holder still owns it).
# An uncreatable lock dir (bad parent/perms) fails LOUD inside
# `_acquire_lock` (exit 1) rather than degrading to unserialized creation.
_lock_state=""
# Write our pid into the lock dir just created; when that fails, remove the lock again and stop the run, so no
# unidentifiable live lock is left behind. Split out of _acquire_lock for the size cap (#1489).
_record_lock_holder() {
  if ! printf '%s\n' "$$" > "$lock_dir/holder.pid"; then
    echo "ci-compose-up: ERROR: created lock dir '$lock_dir' but failed to write holder pid — refusing to leave an unidentifiable live lock" >&2
    rm -f "$lock_dir/holder.pid" 2>/dev/null || true
    rmdir "$lock_dir" 2>/dev/null || true
    exit 1
  fi
}

# Go on only when mkdir failed because the lock was held, for which its own reason is the proof: the last words of its
# message, since the path before them may hold any words. The holder may have released it since: that no directory is
# there now says nothing about the parent.
_require_held_lock() {
  local reason="$1"
  if [[ "$reason" != *": File exists" ]]; then
    # A bad parent, permissions, a full disk. The network-create serialization is unavailable; fail LOUD rather
    # than silently degrade to concurrent (racy) creation.
    echo "ci-compose-up: ERROR: cannot create lock dir '$lock_dir' (${reason:-mkdir gave no reason}) — refusing to create networks unserialized" >&2
    exit 1
  fi
  if [ -f "$lock_dir" ]; then
    echo "ci-compose-up: ERROR: lock path '$lock_dir' is a file, not a lock dir — refusing to create networks unserialized" >&2
    exit 1
  fi
}

_acquire_lock() {
  local waited=0 holder refused
  _lock_state=""
  while true; do
    if refused="$(LC_ALL=C mkdir "$lock_dir" 2>&1)"; then
      _record_lock_holder
      _lock_state="held"
      return 0
    fi
    _require_held_lock "$refused"
    holder="$(cat "$lock_dir/holder.pid" 2>/dev/null || echo '')"
    if [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; then
      echo "ci-compose-up: reclaiming lock from dead holder pid=${holder}" >&2
      rm -f "$lock_dir/holder.pid" 2>/dev/null || true
      rmdir "$lock_dir" 2>/dev/null || true
      continue
    fi
    sleep 1
    waited=$(( waited + 1 ))
    if [ "$waited" -ge "$lock_wait" ]; then
      # A LIVE holder is wedged. Do NOT proceed to create concurrently
      # (that's the race this lock prevents) and do NOT touch its lock.
      echo "ci-compose-up: net lock held >${lock_wait}s by live pid=${holder:-?} — failing this attempt (will retry)" >&2
      _lock_state="timeout"
      return 1
    fi
  done
}
_release_lock() {
  # Only release a lock we actually hold.
  [ "$_lock_state" = "held" ] || return 0
  local holder
  holder="$(cat "$lock_dir/holder.pid" 2>/dev/null || echo '')"
  if [ -z "$holder" ] || [ "$holder" = "$$" ]; then
    rm -f "$lock_dir/holder.pid" 2>/dev/null || true
    rmdir "$lock_dir" 2>/dev/null || true
  fi
}

index="$(_subnet_to_index "$CI_SUBNET")"

for (( attempt = 1; attempt <= attempts; attempt++ )); do
  _run_cleanup
  CI_SUBNET="$(_index_to_subnet "$index")"
  export CI_SUBNET
  echo "ci-compose-up: attempt ${attempt}/${attempts} CI_SUBNET=${CI_SUBNET}"

  if ! _acquire_lock; then
    # Could not obtain the host lock (live holder wedged past the cap).
    # Back off and retry WITHOUT creating a network concurrently.
    sleep $(( attempt * 3 ))
    continue
  fi

  # Phase 1 (LOCKED): create networks + containers — the contended step.
  set +e
  out="$( DB_PORT="$CI_DB_PORT" REDIS_PORT="$CI_REDIS_PORT" \
          docker compose "${compose_args[@]}" create 2>&1 )"
  rc=$?
  set -e
  _release_lock
  printf '%s\n' "$out"

  # Phase 2 (UNLOCKED): start + healthcheck-wait — not network-contended.
  if [ "$rc" -eq 0 ]; then
    set +e
    out2="$( DB_PORT="$CI_DB_PORT" REDIS_PORT="$CI_REDIS_PORT" \
             docker compose "${compose_args[@]}" up -d --no-recreate --wait 2>&1 )"
    rc=$?
    set -e
    printf '%s\n' "$out2"
    out="${out}"$'\n'"${out2}"
  fi

  if [ "$rc" -eq 0 ]; then
    if [ -n "$resolved_env" ]; then
      _publish_resolved_env || exit 1
    fi
    exit 0
  fi

  # A subnet/network-setup conflict → advance to the next /28 and retry.
  if printf '%s' "$out" | grep -qiE 'pool overlaps|overlaps with other|failed to set up container networking|all predefined address pools'; then
    index=$(( index + 1 ))
    echo "ci-compose-up: network conflict — advancing to next /28 (index ${index})" >&2
  fi
  if [ -n "$resolved_env" ]; then
    _rotate_busy_port CI_DB_PORT "$CI_REDIS_PORT" "$out"
    _rotate_busy_port CI_REDIS_PORT "$CI_DB_PORT" "$out"
  fi
  # Pass DB_PORT/REDIS_PORT so a compose file that interpolates
  # them still parses during cleanup; surface (don't swallow) failures.
  if ! DB_PORT="$CI_DB_PORT" REDIS_PORT="$CI_REDIS_PORT" \
       docker compose "${compose_args[@]}" down -v --remove-orphans 2>&1; then
    echo "ci-compose-up: warning: inter-attempt 'down' cleanup failed (continuing)" >&2
  fi
  sleep $(( attempt * 3 ))
done

echo "ci-compose-up: ERROR: compose up failed after ${attempts} attempts for ${compose_file}" >&2
exit 1
