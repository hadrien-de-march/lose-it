#!/usr/bin/env bash
# Reap ephemeral own-pr / CI docker stacks (containers + named volumes)
# the own-pr daemons leak. This is InfrastructureGC Phase 3d — the
# straggler sweep + safety net for the per-PR / per-CI ``docker compose``
# projects that nothing tears down when a PR merges/closes or a worktree
# is released.
#
# Usage:
#   gc-stale-docker-stacks.sh [--stale-days N] [--stale-minutes N]
#                             [--allow-prefix PAT]...     (repeatable)
#                             [--exclude-pattern PAT]...  (repeatable)
#                             [--reap-any-unmounted-stale]
#                             [--prune-networks] [--prune-builder]
#                             [--prune-images-until-hours H]
#                             [--probe-image IMG] [--dry-run]
#
# Defaults: stale-days=5, stale-minutes=0 (disabled; when positive it
# overrides the day window), a baked allow-list of daemon/CI ephemeral name
# shapes, a baked exclude-list protecting production ``*_repo`` stacks,
# prunes OFF unless flagged, probe-image=alpine:3.20.
#
# NOTE: there is deliberately NO ``--prune-volumes``. ``docker volume prune``
# is an UNSCOPED global that, depending on the Docker version, deletes unused
# *named* volumes too — it would bypass the allow-list / staleness / prod-floor
# gates below and could destroy an unmounted production ``*_repo`` volume
# (hstack#1121 DESIGN_CONFLICT). All volume removal therefore goes through the
# gated reaper. ANONYMOUS volumes (64-hex names) — the bulk of compose/CI debris
# the global prune used to catch — are eligible BY DEFAULT through that same
# gated path (they are never prod), so no blind prune is needed. Other
# non-allow-listed *named* volumes additionally require ``--reap-any-unmounted-
# stale``. The network / builder / image prunes are kept: they remove only
# re-creatable config / cache / re-pullable images, never persistent volume data.
#
# Safety model (defense in depth — a volume is reaped only when ALL hold):
#   1. its name matches an --allow-prefix glob, OR it is an anonymous volume
#      (64-hex name — never prod), OR --reap-any-unmounted-stale is set,
#   2. its name matches NO --exclude-pattern glob (incl. the always-on
#      ``*_repo*`` prod floor),
#   3. it is NOT mounted by any RUNNING container, AND
#   4. it is "stale": no file inside was modified in the last --stale-days
#      days (newest-mtime probe — the empirically-validated signal; a live
#      DB writes its WAL continuously and is therefore self-excluded).
# Containers are reaped only when allow-listed, non-excluded, and in a
# DEFINITELY-done state (exited/dead). ``created`` is excluded — it is a
# transient compose bring-up state and reaping it would race an in-flight stack.
# Running containers are NEVER touched — a running own-pr/CI sandbox may be
# mid-build, and the eager teardown at worktree release is the right place to
# stop those.
#
# Stdout (JSON, always — even on no-op / docker-absent):
#   {"docker_available":bool,"stale_days":N,"dry_run":bool,
#    "containers":{"examined":N,"reaped":N,"kept":N,"errors":N},
#    "volumes":{"examined":N,"candidates":N,"reaped":N,"kept_fresh":N,
#               "kept_mounted":N,"kept_filtered":N,"probe_errors":N,
#               "errors":N,"reclaimed_kb":N},
#    "prune":{"networks":"ran|skipped|error","builder":...,"images":...},
#    "reaped_total":N}
#
# Exit codes:
#   0  success (incl. docker absent no-op / dry-run)
#   4  argv error
#   5  at least one removal OR global prune failed (cleanup partial; JSON
#      still emitted)
#   6  docker inventory listing failed AFTER ``docker info`` succeeded —
#      reaping is aborted (never act on partial data); JSON carries "error"
#   7  invoked under Bash < 4.3 and no capable Bash found to re-exec into
#   8  a sibling part of this script (gc-stale-docker-stacks-*.sh) is missing: an
#      incomplete sync; nothing is reaped
#
# The mtime probe runs ``--probe-image`` (default ``alpine:3.20``) with
# ``--network none --pull never``: it never reaches the network and never
# auto-pulls a mutable tag, so the image MUST be present locally (pre-pull it,
# or pass a digest-pinned ``--probe-image``). A missing/failed probe image is
# safe — the batch is kept (no reap on an unverified mtime) and the rc+stderr
# are surfaced — but no volumes are reaped until the image is available. The
# probe runs in a named container under a watchdog timeout
# (``GC_DOCKER_PROBE_TIMEOUT`` seconds, default 120); on hang the watchdog
# force-removes the container and keeps the batch, so a stuck probe can never
# orphan a mount-holding container past the daemon's outer kill.
#
# Origin: hstack#1120 — on the QTP self-hosted runner the own-pr daemon
# leaked 39 orphan containers + 99 ``*_pgdata`` volumes (back to PR #1564)
# + ~150 GB of named worktree/CI volumes. ``InfrastructureGC`` measured
# the disk filling (``disk rc=1`` every cycle) but had no remediation
# lever. This helper is that lever.
#
# macOS Docker Desktop note: volume data lives inside the Linux VM, so
# the host cannot ``stat`` it. mtime is read via a throwaway read-only
# alpine mount, batched to keep the per-cycle wall-clock bounded.

set -euo pipefail

# Snapshot the ORIGINAL argv before the parser below ``shift``s it away — the
# deferred Bash-version re-exec (``_ensure_bash_43``) must restart the script
# with the real flags, not an emptied ``$@`` (which would silently drop
# ``--dry-run`` and reap for real — hstack#1121 cycle-18 HIGH).
_GC_ORIG_ARGS=("$@")

# This helper relies on Bash 4.3+ (associative arrays + ``local -n`` namerefs).
# The Bash-version gate is deliberately DEFERRED until after the
# docker-availability no-op below: a docker-absent host (which on stock macOS
# may only have Bash 3.2) must still get the clean ``docker_available:false``
# exit-0 no-op, NOT a Bash-version rc=7 every cycle (hstack#1121 cycle-17). Arg
# parsing + the docker checks are all Bash-3.2-safe, and the first Bash4-only
# construct (matches_any's ``local -n`` / the ``declare -A`` sets) only runs
# AFTER the gate, so deferring it is safe. See ``_ensure_bash_43`` below.

stale_days=5
stale_minutes=0
reap_any_unmounted_stale=0
prune_networks=0
prune_builder=0
prune_images_until_hours=0
probe_image="alpine:3.20"
dry_run=0
allow_prefixes=()
exclude_patterns=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --stale-days)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --stale-days requires a value\n' >&2; exit 4; }
      stale_days="$2"; shift 2 ;;
    --stale-minutes)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --stale-minutes requires a value\n' >&2; exit 4; }
      stale_minutes="$2"; shift 2 ;;
    --allow-prefix)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --allow-prefix requires a value\n' >&2; exit 4; }
      # Reject empty: an empty prefix would make matches_prefix (`name == pat*`)
      # match EVERY name, turning the opt-in into a wildcard (hstack#1121 cycle-22).
      [[ -n "$2" ]] || { printf 'gc-stale-docker-stacks: --allow-prefix value must be non-empty\n' >&2; exit 4; }
      allow_prefixes+=("$2"); shift 2 ;;
    --exclude-pattern)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --exclude-pattern requires a value\n' >&2; exit 4; }
      [[ -n "$2" ]] || { printf 'gc-stale-docker-stacks: --exclude-pattern value must be non-empty\n' >&2; exit 4; }
      exclude_patterns+=("$2"); shift 2 ;;
    --reap-any-unmounted-stale) reap_any_unmounted_stale=1; shift ;;
    --prune-networks) prune_networks=1; shift ;;
    --prune-builder) prune_builder=1; shift ;;
    --prune-images-until-hours)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --prune-images-until-hours requires a value\n' >&2; exit 4; }
      prune_images_until_hours="$2"; shift 2 ;;
    --probe-image)
      [[ $# -ge 2 ]] || { printf 'gc-stale-docker-stacks: --probe-image requires a value\n' >&2; exit 4; }
      probe_image="$2"; shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --*) printf 'gc-stale-docker-stacks: unknown flag %s\n' "$1" >&2; exit 4 ;;
    *) printf 'gc-stale-docker-stacks: unexpected positional argument %s\n' "$1" >&2; exit 4 ;;
  esac
done

if ! [[ "$stale_days" =~ ^[0-9]+$ ]]; then
  printf 'gc-stale-docker-stacks: --stale-days must be a non-negative integer (got %s)\n' "$stale_days" >&2
  exit 4
fi
if ! [[ "$stale_minutes" =~ ^[0-9]+$ ]]; then
  printf 'gc-stale-docker-stacks: --stale-minutes must be a non-negative integer (got %s)\n' "$stale_minutes" >&2
  exit 4
fi
if ! [[ "$prune_images_until_hours" =~ ^[0-9]+$ ]]; then
  printf 'gc-stale-docker-stacks: --prune-images-until-hours must be a non-negative integer (got %s)\n' "$prune_images_until_hours" >&2
  exit 4
fi

stale_seconds=0
if (( stale_minutes > 0 )); then
  stale_seconds=$((stale_minutes * 60))
fi

# Baked default allow-list — ALWAYS applied. Deliberately MINIMAL: only the two
# prefixes coined by hstack itself (``own-pr-`` = the own-pr daemon's per-PR
# stacks, ``codex-fix-issue-`` = the codex-fix-issue workflow). No operator
# names an unrelated resource that way, so these can NEVER collide with a
# non-hstack volume/container (hstack#1121 decision A). Generic shapes that a
# user could plausibly also use — ``issue-*``, ``ci-pr*``, ``sync-v*``,
# ``fix-execution-ci-*``, or any ``*-ci-ci``/``*-gate-ci`` suffix — are NOT
# baked in (a stale unmounted ``issue-123_pgdata`` etc. could be a user's
# volume — cycle-14 HIGH); a consumer that wants them cleaned opts in with an
# anchored ``--allow-prefix`` (e.g. ``--allow-prefix 'loseit-pr[0-9]*-gate-ci'``).
# ``--allow-prefix`` is PREFIX-matched (cycle-20): the value matches the project
# AND its compose-suffixed resources (``..._pgdata``, ``...-db-1``) without a
# trailing ``*``. Anonymous (64-hex) volumes are still reaped by default (never prod),
# and ``--allow-prefix`` is ADDITIVE on top of this floor (cycle-10 MEDIUM). A
# hstack#1124 (decision A's option C, now implemented): in ADDITION to the
# name-prefix floor below, ephemeral own-pr/CI stacks are stamped with the
# ``com.hstack.gc=ephemeral`` docker label by compose-run-traced.sh — the run
# container via ``run --label``, named (non-external) volumes via a compose
# override, and (hstack#1137) every DECLARED SERVICE via that same override's
# ``services:`` section, so the dependency containers compose starts via ``run``
# (e.g. ``lane-foo-db-1``) inherit the label too. Reaping by label ends the
# name-pattern collision risk for leak-prone ``<project>_pgdata`` volumes AND
# the non-prefix-lane gap for dependency containers. The label only WIDENS the
# allow-set; the prod-floor exclude, not-mounted-by-running, and stale-mtime
# gates still apply independently. Override the key via ``GC_REAP_LABEL``;
# name-prefix matching remains the fallback for pre-label-rollout stacks.
gc_reap_label="${GC_REAP_LABEL:-com.hstack.gc=ephemeral}"
# shellcheck disable=SC2034  # consumed by matches_any() via a nameref.
default_allow_prefixes=(
  'own-pr-*'
  'codex-fix-issue-*'
)
# Hard prod-exclusion FLOOR — ALWAYS applied, never overridable. Downstream
# prod stacks are named ``<prefix>_repo`` (qtp_repo, kllm_repo, …) with volumes
# ``<prefix>_repo_<vol>``. The single glob ``*_repo*`` protects EVERY name
# containing ``_repo`` regardless of the trailing separator — ``qtp_repo``,
# ``qtp_repo_pgdata`` AND ``qtp_repo-pgdata`` (an earlier ``*_repo`` +
# ``*_repo_*`` pair missed the hyphen form, which ``--reap-any-unmounted-stale``
# could then reap — hstack#1121 cycle-6 HIGH). Over-matching here is safe: the
# floor only EXCLUDES (keeps) volumes, and daemon/CI ephemeral names never
# contain ``_repo``. Any operator ``--exclude-pattern`` ADDS to this floor — it
# can never drop prod protection. Belt-and-braces: a live prod DB is also
# retained by the staleness gate, but the floor removes any doubt.
# shellcheck disable=SC2034  # consumed by matches_any() via a nameref.
prod_exclude_floor=(
  '*_repo*'
)

dry_run_json=$([ "$dry_run" -eq 1 ] && echo true || echo false)

emit_unavailable() {
  printf '{"docker_available":false,"stale_days":%d,"stale_minutes":%d,"dry_run":%s,"containers":{"examined":0,"reaped":0,"kept":0,"errors":0},"volumes":{"examined":0,"candidates":0,"reaped":0,"kept_fresh":0,"kept_mounted":0,"kept_filtered":0,"probe_errors":0,"errors":0,"reclaimed_kb":0},"prune":{"networks":"skipped","builder":"skipped","images":"skipped"},"reaped_total":0}\n' \
    "$stale_days" "$stale_minutes" "$dry_run_json"
}

# A docker list call failing AFTER ``docker info`` succeeded (daemon hiccup,
# permission/API error) must NOT masquerade as an empty inventory: silently
# it would skip all reaping (stale volumes pile up with no logged cause) or,
# worse, drop the running-mount exclusion and make an in-use volume look
# reapable. Surface the failure loudly and abort — never reap on partial
# data. ``$1`` is a fixed command label (no JSON metacharacters).
emit_inventory_error() {
  local what="$1" detail="$2"
  printf 'gc-stale-docker-stacks: %s failed after docker info succeeded (%s)\n' \
    "$what" "$detail" >&2
  printf '{"docker_available":true,"stale_days":%d,"stale_minutes":%d,"dry_run":%s,"error":"%s failed","containers":{"examined":0,"reaped":0,"kept":0,"errors":0},"volumes":{"examined":0,"candidates":0,"reaped":0,"kept_fresh":0,"kept_mounted":0,"kept_filtered":0,"probe_errors":0,"errors":0,"reclaimed_kb":0},"prune":{"networks":"skipped","builder":"skipped","images":"skipped"},"reaped_total":0}\n' \
    "$stale_days" "$stale_minutes" "$dry_run_json" "$what"
  exit 6
}

# Re-exec under a capable Bash (>= 4.3) if we were started by an older one
# (stock macOS /bin/bash 3.2, or a 4.0-4.2 build lacking namerefs). Called
# AFTER the docker checks so a docker-absent host still no-ops cleanly. Two
# loop-breakers (cycle-7): a candidate is exec'd ONLY after confirming it is
# itself >= 4.3, and a ``_GC_DOCKER_REEXECED`` sentinel caps it to one re-exec.
# Re-execs with the SNAPSHOTTED original argv (the parser already shifted ``$@``
# away — cycle-18 HIGH), set-u-safe even when argv is empty. Pure Bash-3.2-safe.
_ensure_bash_43() {
  if [ -n "${BASH_VERSINFO:-}" ] \
     && [ "${BASH_VERSINFO[0]}" -ge 4 ] \
     && { [ "${BASH_VERSINFO[0]}" -gt 4 ] || [ "${BASH_VERSINFO[1]}" -ge 3 ]; }; then
    return 0
  fi
  if [ -n "${_GC_DOCKER_REEXECED:-}" ]; then
    echo 'gc-stale-docker-stacks: re-exec did not yield Bash >= 4.3 (associative arrays + namerefs)' >&2
    exit 7
  fi
  # shellcheck disable=SC2016  # MUST stay single-quoted: evaluated by the CANDIDATE bash via -c, not here.
  local _bash_ge_43='[ "${BASH_VERSINFO[0]}" -gt 4 ] || { [ "${BASH_VERSINFO[0]}" -eq 4 ] && [ "${BASH_VERSINFO[1]}" -ge 3 ]; }'
  local _alt_bash
  for _alt_bash in /opt/homebrew/bin/bash /usr/local/bin/bash /usr/bin/bash; do
    if [ -x "$_alt_bash" ] && "$_alt_bash" -c "$_bash_ge_43" 2>/dev/null; then
      export _GC_DOCKER_REEXECED=1
      exec "$_alt_bash" "$0" ${_GC_ORIG_ARGS[@]+"${_GC_ORIG_ARGS[@]}"}
    fi
  done
  echo 'gc-stale-docker-stacks: requires Bash >= 4.3 (associative arrays + namerefs); none found on PATH' >&2
  exit 7
}

# docker BINARY absent is a legitimate, expected no-op (not every host runs
# docker) — stay silent. Exit 0 so the daemon does not treat it as an error.
if ! command -v docker >/dev/null 2>&1; then
  emit_unavailable
  exit 0
fi
# ``docker info`` failing is ALSO a no-op (daemon down / not reachable), but
# the CAUSE matters: a permission-denied or API error is operator
# misconfiguration worth surfacing, not a silent "no docker here". Capture the
# stderr and log it (the daemon records the helper's stderr into docker_error
# and now logs it every cycle) while keeping the no-op exit 0 (hstack#1121
# cycle-6 MEDIUM).
docker_info_err="$(docker info 2>&1 >/dev/null)" || {
  printf 'gc-stale-docker-stacks: docker info failed (treating as unavailable no-op): %s\n' \
    "$docker_info_err" >&2
  emit_unavailable
  exit 0
}

# Docker is present — the real GC work below needs Bash 4.3+. Re-exec/gate now
# (after the docker-absent no-op above, before the first Bash4-only construct).
# Uses the snapshotted ``_GC_ORIG_ARGS`` for the re-exec, NOT the shifted ``$@``.
_ensure_bash_43

# Deterministic name for the mtime-probe container + a child-level timeout, so
# a hung probe can never (a) survive the daemon's outer 600s kill as an orphan
# holding RO volume mounts, nor (b) burn the whole budget (hstack#1121 cycle-11
# MEDIUM). The EXIT trap force-removes the probe container on any helper exit
# (normal/error/SIGTERM); the per-batch watchdog handles a genuine hang.
_probe_container="gc-stale-docker-probe-$$"
_PROBE_TIMEOUT_SECONDS="${GC_DOCKER_PROBE_TIMEOUT:-120}"
if ! [[ "$_PROBE_TIMEOUT_SECONDS" =~ ^[0-9]+$ ]] || (( _PROBE_TIMEOUT_SECONDS < 1 )); then
  printf 'gc-stale-docker-stacks: GC_DOCKER_PROBE_TIMEOUT must be a positive integer (got %s)\n' \
    "$_PROBE_TIMEOUT_SECONDS" >&2
  exit 4
fi
# shellcheck disable=SC2064  # expand _probe_container now — it is fixed for this run.
trap "docker rm -f '$_probe_container' >/dev/null 2>&1 || true" EXIT

# Returns 0 if $1 matches any glob in the named array ($2 = array name).
matches_any() {
  local name="$1" arrname="$2" pat
  local -n _arr="$arrname"
  for pat in "${_arr[@]}"; do
    # shellcheck disable=SC2053  # RHS is an intentional glob, not a literal.
    [[ "$name" == $pat ]] && return 0
  done
  return 1
}

# Like matches_any, but treats each entry as a PREFIX glob: it matches the full
# name OR the name with the entry as a leading prefix. This makes ``--allow-
# prefix`` behave as its name says — e.g. ``loseit-pr[0-9]*-gate-ci`` matches the
# project AND its compose-suffixed resources (``..._pgdata``, ``...-db-1``)
# without the operator having to append a trailing ``*`` (hstack#1121 cycle-20).
matches_prefix() {
  local name="$1" arrname="$2" pat
  local -n _arr="$arrname"
  for pat in "${_arr[@]}"; do
    # Skip empty patterns defensively: an empty pat makes ``$pat*`` == ``*``,
    # matching every name (hstack#1121 cycle-22). argv parsing already rejects
    # empty --allow-prefix, but never let a stray empty entry become a wildcard.
    [ -n "$pat" ] || continue
    # shellcheck disable=SC2053  # RHS is an intentional glob, not a literal.
    [[ "$name" == $pat || "$name" == $pat* ]] && return 0
  done
  return 1
}

# Excluded = matches the always-on prod floor OR an operator --exclude-pattern.
is_excluded() {
  matches_any "$1" prod_exclude_floor && return 0
  matches_any "$1" exclude_patterns
}
# Containers use STRICT allow-listing. The --reap-any-unmounted-stale escape
# hatch is VOLUME-ONLY (its name says so): it must never widen the container
# reap surface to non-allow-listed prod/dev containers (an earlier shared
# predicate let the flag allow-list EVERY stopped container).
is_allowed_container() {
  # hstack#1124: a GC-labelled container is allow-listed regardless of name.
  [[ -n "${gc_label_containers[$1]:-}" ]] && return 0
  matches_prefix "$1" default_allow_prefixes && return 0
  matches_prefix "$1" allow_prefixes
}
# A Docker ANONYMOUS volume has a 64-char lowercase-hex name (no operator
# ever names a volume that way). They are pure compose/CI debris and are
# NEVER production — prod always uses named volumes — so they are eligible by
# default, replacing the unsafe global ``docker volume prune`` (hstack#1121
# decision A+). They still pass through the SAME safety gates as any other
# volume: prod-floor exclude (a hex name can't match ``*_repo*`` anyway),
# not-mounted-by-running, and the stale-mtime probe — so an anonymous volume
# in active use is kept and only orphaned, >N-day-stale ones are reaped.
is_anonymous_volume() { [[ "$1" =~ ^[0-9a-f]{64}$ ]]; }
# Volumes honour the escape hatch AND auto-include anonymous volumes: with
# --reap-any-unmounted-stale, any volume is allow-listed; otherwise the
# allow-list plus anonymous-volume detection. The prod floor, not-mounted,
# and staleness gates still independently protect in-use / prod data.
is_allowed_volume() {
  (( reap_any_unmounted_stale == 1 )) && return 0
  # hstack#1124: a GC-labelled named volume is allow-listed regardless of name
  # (covers the leak-prone ``<project>_pgdata`` set that no longer needs to
  # match a name prefix). The prod-floor/mount/staleness gates still apply.
  [[ -n "${gc_label_volumes[$1]:-}" ]] && return 0
  is_anonymous_volume "$1" && return 0
  matches_prefix "$1" default_allow_prefixes && return 0
  matches_prefix "$1" allow_prefixes
}

# The sweep and the prunes live in two sibling parts (size cap, #1489), sourced so they run in this
# shell. BOTH are checked before either runs: a missing part must stop the script before anything is
# reaped, never between the sweep and the prunes.
_gc_dir="$(dirname "${BASH_SOURCE[0]}")"
for _gc_part in "$_gc_dir/gc-stale-docker-stacks-sweep.sh" "$_gc_dir/gc-stale-docker-stacks-prune.sh"; do
  if [[ ! -f "$_gc_part" ]]; then
    printf 'gc-stale-docker-stacks: required part %s is missing; refusing to run partially\n' "$_gc_part" >&2
    exit 8
  fi
done
# shellcheck source=SCRIPTDIR/gc-stale-docker-stacks-sweep.sh
source "$_gc_dir/gc-stale-docker-stacks-sweep.sh"
# shellcheck source=SCRIPTDIR/gc-stale-docker-stacks-prune.sh
source "$_gc_dir/gc-stale-docker-stacks-prune.sh"
exit 0
