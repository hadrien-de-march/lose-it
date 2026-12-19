#!/usr/bin/env bash
# compose-run-traced.sh — `docker compose run` wrapped in a teardown trap
# so the project's containers and volumes get torn down on every exit
# path (clean exit, SIGINT, SIGTERM, SIGHUP, SIGKILL of the parent).
#
# Without this wrapper, daemon children that spawn `compose run --rm
# <service> <cmd>` and then die unexpectedly leave orphan ci-db /
# ci-redis containers behind. On a single 31GB Docker Desktop VM,
# accumulating orphans across many cycles eventually OOM-pressure the
# linuxkit kernel and panic the VM (incident: 2026-04-28; 5+ orphan
# `*-ci-db-1` containers were direct evidence; 8+ concurrent codex
# own-pr daemons + the main qtp_repo stack pushed the VM into kernel
# panic). hstack#300.
#
# Usage:
#   compose-run-traced.sh -p <project> -f <compose-file> -- <compose-run-args...>
#
# The trap fires `docker compose -f <compose-file> -p <project> down -v
# --remove-orphans` on EXIT, INT, TERM, HUP. Output is logged to a
# transcript path under "${TMPDIR:-/tmp}/compose-cleanup-<project>-$$.log"
# so operators can audit teardown after the fact.
#
# Exit codes pass through from the underlying `docker compose run`.

set -euo pipefail

usage() {
  cat >&2 <<USAGE
Usage: $(basename "$0") -p <project> -f <compose-file> -- <compose-run-args...>
  -p <project>        Compose project name (e.g. "own-pr-1234-ci")
  -f <compose-file>   Compose file (e.g. "docker-compose.ci.yml")
  -- <args>           Forwarded verbatim to "docker compose run --rm"
USAGE
}

project=""
compose_file=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    -p)
      project="${2:-}"
      shift 2
      ;;
    -f)
      compose_file="${2:-}"
      shift 2
      ;;
    --)
      shift
      break
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "compose-run-traced: unexpected argument '$1'" >&2
      usage
      exit 2
      ;;
  esac
done

if [[ -z "$project" || -z "$compose_file" ]]; then
  echo "compose-run-traced: -p <project> and -f <compose-file> are required" >&2
  usage
  exit 2
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "compose-run-traced: docker not found in PATH; refusing to run" >&2
  exit 127
fi

cleanup_log="${TMPDIR:-/tmp}/compose-cleanup-${project}-$$.log"
cleanup_ran=0
cleanup_return_rc=0

cleanup_once() {
  local parent_rc="$1"
  local trigger="$2"
  local cleanup_rc=0

  if [[ "$cleanup_ran" -eq 1 ]]; then
    return 0
  fi
  cleanup_ran=1

  # hstack#1124: remove the transient GC-label override file (best-effort).
  if [[ -n "${_gc_override:-}" ]]; then
    rm -f "$_gc_override" 2>/dev/null || true
  fi

  set +e
  {
    echo "=== compose-cleanup at $(date -u +%FT%TZ) (trigger=$trigger parent rc=$parent_rc) ==="
    docker compose -f "$compose_file" -p "$project" down -v --remove-orphans
  } >>"$cleanup_log" 2>&1
  cleanup_rc=$?
  set -e

  cleanup_return_rc="$parent_rc"
  if [[ "$cleanup_rc" -ne 0 ]]; then
    echo "compose-run-traced: teardown failed after $trigger (parent rc=$parent_rc cleanup rc=$cleanup_rc); transcript at $cleanup_log" >&2
    if [[ "$parent_rc" -eq 0 ]]; then
      cleanup_return_rc="$cleanup_rc"
    fi
  elif [[ "$parent_rc" -ne 0 ]]; then
    echo "compose-run-traced: parent rc=$parent_rc; teardown transcript at $cleanup_log" >&2
  fi
}

on_exit() {
  local parent_rc=$?
  cleanup_once "$parent_rc" EXIT
  return "$cleanup_return_rc"
}

# Forward the signal to the child docker compose process before
# tearing down. Without this, a CI supervisor that sends SIGTERM
# directly to the wrapper PID (instead of the whole process group)
# would have its signal swallowed by the trap, leaving the child
# compose-run process running while the wrapper itself exits — the
# exact orphan-leak failure mode this script is supposed to prevent.
# (hstack#318 round-1 review HIGH.) The wrapper now spawns the
# compose process in the background, captures its PID, and
# explicitly forwards INT/TERM/HUP so the child always sees the
# same signal the wrapper received.
on_signal() {
  local signal_name="$1"
  local signal_rc="$2"
  if [[ -n "${child_pid:-}" ]] && kill -0 "$child_pid" 2>/dev/null; then
    kill "-$signal_name" "$child_pid" 2>/dev/null || true
    # Wait for the child to actually exit so the teardown sees a
    # quiescent compose project. ``wait`` returns the child's exit
    # status; capture but do not propagate it (cleanup_once below
    # uses signal_rc instead, matching shell's standard 128+N
    # convention for signal-terminated processes).
    wait "$child_pid" 2>/dev/null || true
  fi
  cleanup_once "$signal_rc" "$signal_name"
  trap - EXIT
  exit "$cleanup_return_rc"
}

trap on_exit EXIT
trap 'on_signal INT 130' INT
trap 'on_signal TERM 143' TERM
trap 'on_signal HUP 129' HUP

# hstack#1124: stamp this ephemeral stack with a GC label so the
# docker-stack reaper (gc-stale-docker-stacks.sh) identifies leaked
# own-pr/CI resources by LABEL instead of fragile name patterns. The
# teardown trap above removes everything on a clean exit; the label is
# the fallback for stacks orphaned by SIGKILL / crash / runtime cap.
#
# ``docker compose run --label`` (below) stamps the run CONTAINER. Named
# volumes are NOT labelled by ``run``, so we add the label to each DECLARED
# volume via a compose OVERRIDE file (``-f base -f override``): compose MERGES
# it into the base, PRESERVING the volume's own definition (driver /
# driver_opts). A plain ``docker volume create`` would instead make an
# unlabelled default volume that shadows the declared one — the container would
# mount the wrong storage (hstack#1124 review HIGH cycle 1). EXTERNAL volumes
# are SKIPPED: compose rejects an external volume once extra attributes like
# ``labels`` are merged in (hstack#1124 review HIGH cycle 2), and they are
# operator-managed (not ephemeral leaks) anyway. We read the resolved config as
# JSON and emit the override only for non-external volumes — python3 is always
# present (the daemon is python). Anonymous volumes are never labelled by
# compose and remain covered by the reaper's 64-hex heuristic.
#
# hstack#1137: the SAME override ALSO labels each DECLARED SERVICE, so the
# dependency containers compose starts via ``run`` (transitive ``depends_on``,
# named ``<project>-<dep>-1`` e.g. ``lane-foo-db-1``) inherit
# ``com.hstack.gc=ephemeral`` and are reaped by LABEL, not fragile name prefixes
# — closing the non-prefix-lane gap #1124 left open. Services have NO
# ``external`` restriction, so all are labelled; the run container is harmlessly
# double-stamped (explicit ``--label`` flag + merged service label). The
# override carries a ``services:`` and/or ``volumes:`` section, each emitted only
# when non-empty (a bare header with no mapping is invalid compose), so the
# override is produced whenever there is >=1 service OR >=1 non-external volume.
_HSTACK_GC_LABEL="com.hstack.gc=ephemeral"
_gc_override=""
# Keep docker's config-read stderr and the JSON-parse step's stderr in
# SEPARATE files: the former is only meaningful when ``config`` itself fails,
# the latter when ``config`` succeeded but emitted JSON we could not parse.
# Conflating them in one file once let a parse error be dropped silently
# (the success branch never printed it before ``rm``) (hstack#1124 review MEDIUM).
_gc_cfg_err="${TMPDIR:-/tmp}/compose-gc-cfg-${project}-$$.err"
_gc_py_err="${TMPDIR:-/tmp}/compose-gc-py-${project}-$$.err"
# ``docker compose run <svc>`` AUTO-ENABLES <svc>'s profiles and starts its
# (profiled) dependencies, but ``config`` WITHOUT profiles DROPS profiled
# services — so a profiled dependency would go unlabelled (hstack#1137 review
# MEDIUM). Read the config with ALL declared profiles enabled so every service
# — hence every dependency any run could start — is in the override; labelling
# a service this run does not start is inert. The probe is best-effort but
# NEVER silent (hstack#1142): a failed ``config --profiles`` is surfaced
# (non-fatal — the run falls back to a profile-less config + the reaper
# name/anonymous fallback) instead of being swallowed by ``2>/dev/null``, which
# matches the ``config --format json`` read's non-silent posture.
# ``${arr[@]+"${arr[@]}"}`` is the bash-3.2-safe empty-array expansion (no
# unbound error under ``set -u``).
_gc_prof_err="${TMPDIR:-/tmp}/compose-gc-prof-${project}-$$.err"
_gc_profile_args=()
if _gc_profiles="$(docker compose -f "$compose_file" -p "$project" config --profiles 2>"$_gc_prof_err")"; then
  while IFS= read -r _gc_profile; do
    if [[ -n "$_gc_profile" ]]; then
      _gc_profile_args+=(--profile "$_gc_profile")
    fi
  done <<< "$_gc_profiles"
else
  echo "compose-run-traced: could not enumerate compose profiles for GC labelling (non-fatal; profiled deps may need the reaper name/anonymous fallback):" >&2
  sed 's/^/  /' "$_gc_prof_err" >&2 || true
fi
if _gc_config_json="$(docker compose -f "$compose_file" -p "$project" ${_gc_profile_args[@]+"${_gc_profile_args[@]}"} config --format json 2>"$_gc_cfg_err")"; then
  # GC labelling is best-effort: a parse failure must neither abort the run
  # (``|| _gc_override_body=""`` keeps ``set -e``/``pipefail`` from firing on a
  # non-zero python) nor be silent (the cause is written to ``$_gc_py_err`` and
  # surfaced below). The ``except`` is narrowed to JSON-decode errors so an
  # unexpected bug surfaces as a traceback in ``$_gc_py_err`` rather than being
  # swallowed by a bare ``except Exception`` (hstack#1124 review MEDIUM).
  _gc_override_body="$(printf '%s' "$_gc_config_json" | python3 -c '
import json, sys
try:
    data = json.load(sys.stdin)
except (json.JSONDecodeError, ValueError) as exc:
    sys.stderr.write(
        "could not parse \"docker compose config --format json\" output: %s" % exc
    )
    sys.exit(0)


def _entry(name):
    # YAML-quote the key. A Compose file may declare a quoted key like "123" /
    # "true"; emitting it bare (123:/true:) would re-parse as a number/bool and
    # break "docker compose -f base -f override" before the service starts
    # (hstack#1124 review HIGH). json.dumps yields a valid YAML double-quoted
    # scalar (same escape rules), covering numeric/bool/special keys.
    return "  %s:\n    labels:\n      com.hstack.gc: \"ephemeral\"" % json.dumps(name)


sections = []
# SERVICES (hstack#1137): label every DECLARED service so the dependency
# containers compose starts via "run" (transitive depends_on, named
# <project>-<dep>-1, e.g. lane-foo-db-1) inherit com.hstack.gc=ephemeral and are
# reaped by LABEL, not fragile name prefixes. Services have NO "external"
# attribute, so (unlike volumes) NONE are skipped.
svc = [_entry(name) for name in (data.get("services") or {})]
if svc:
    sections.append("services:\n" + "\n".join(svc))
# VOLUMES (hstack#1124): label each NON-external declared volume. EXTERNAL
# volumes are SKIPPED — compose rejects extra attrs (labels) merged onto them
# (review HIGH cycle 2). Anonymous volumes stay covered by the reaper heuristic.
vol = [
    _entry(name)
    for name, spec in (data.get("volumes") or {}).items()
    if not (spec or {}).get("external")
]
if vol:
    sections.append("volumes:\n" + "\n".join(vol))
# Emit each top-level section ONLY when it has >=1 entry: a bare "volumes:" /
# "services:" header with no mapping is INVALID compose ("volumes must be a
# mapping") and would fail the run step (not config-parse). When both are empty
# the body is empty and no override file is written below (hstack#1137).
sys.stdout.write("\n".join(sections))
' 2>"$_gc_py_err")" || _gc_override_body=""
  if [[ -n "$_gc_override_body" ]]; then
    # python emits the ``services:`` / ``volumes:`` section headers itself (each
    # only when non-empty), so the override is written verbatim — no bash-side
    # header that could leave a lone empty mapping (hstack#1137).
    _gc_override="${TMPDIR:-/tmp}/compose-gc-override-${project}-$$.yml"
    printf '%s\n' "$_gc_override_body" > "$_gc_override"
  fi
  # Non-fatal, but NEVER silent: surface why GC labelling was skipped so a
  # malformed ``config`` payload is diagnosable (hstack#1124 review MEDIUM).
  if [[ -s "$_gc_py_err" ]]; then
    echo "compose-run-traced: GC-label override skipped (non-fatal; reaper name/anonymous fallbacks apply):" >&2
    sed 's/^/  /' "$_gc_py_err" >&2 || true
  fi
else
  echo "compose-run-traced: could not read compose config for GC labelling (non-fatal; reaper name/anonymous fallbacks apply):" >&2
  sed 's/^/  /' "$_gc_cfg_err" >&2 || true
fi
rm -f "$_gc_cfg_err" "$_gc_py_err" "$_gc_prof_err"

# Run the compose command in the background so we can forward signals to it
# from the trap above. Capture the PID, then ``wait`` to block the wrapper.
# ``wait`` is signal-interruptible. ``--label`` stamps the run container;
# ``-f <override>`` (present whenever there is >=1 declared service or
# non-external volume) adds the GC label to dependency containers + named
# volumes (hstack#1124, #1137). Two explicit branches keep this ``set -u``-safe
# without an empty-array expansion.
if [[ -n "$_gc_override" ]]; then
  docker compose -f "$compose_file" -f "$_gc_override" -p "$project" run --rm --label "$_HSTACK_GC_LABEL" "$@" &
else
  docker compose -f "$compose_file" -p "$project" run --rm --label "$_HSTACK_GC_LABEL" "$@" &
fi
child_pid=$!
wait "$child_pid"
