#!/usr/bin/env bash
# gc_stack_docker.sh — the docker-facing half of gc-orphaned-ci-stacks.sh:
# inventory, per-resource dating, and removal. Sourced by that script, never run
# on its own.
#
# Split out so each file stays under the fleet 400-line cap for new files and so
# the two concerns read separately: the caller decides WHICH projects are over
# (the GitHub oracle), this file decides HOW a project is enumerated and taken
# apart safely.
#
# Uses from the caller: log(), warn(), DRY_RUN, SCRIPT_DIR,
# RUN_SCOPED_PROJECT_RE, RUN_IMAGE_SERVICE, and the counters rerun_guarded /
# removed_here.

# Every compose project with ANY resource on this host — containers in any
# state, volumes, networks, or an exact run-scoped built image — written to $1.
#
# Containers alone are not enough, and that is not a hypothetical: on the
# reference consumer's host 78 projects existed ONLY as volumes, their
# containers long gone. A lane whose
# containers were removed but whose `*_pgdata` volume survived would have been
# invisible to a container-only inventory, so the disk would keep filling with
# exactly the debris this script exists to remove. Running containers are
# explicitly included too — a leaked stack is running by definition.
#
# Returns non-zero if ANY listing failed. A partial inventory must never be
# treated as the truth: it silently downgrades "I could not look" into "there is
# nothing there", and this script would then print a clean summary while the
# leak it exists to remove sat unexamined.
collect_inventory() {
  local out="$1" tmp image_tmp rc=0 image_ref image_project
  tmp="$(mktemp)" || return 1
  image_tmp="$(mktemp)" || { rm -f "$tmp"; return 1; }
  docker ps -a --format '{{.Label "com.docker.compose.project"}}' >>"$tmp" || rc=1
  docker volume ls --format '{{.Label "com.docker.compose.project"}}' >>"$tmp" || rc=1
  docker network ls --format '{{.Label "com.docker.compose.project"}}' >>"$tmp" || rc=1
  docker image ls --format '{{.Repository}}:{{.Tag}}' >"$image_tmp" || rc=1
  if [[ "$rc" -ne 0 ]]; then rm -f "$tmp" "$image_tmp"; return 1; fi
  while IFS= read -r image_ref; do
    # Images do not survive as a Compose "resource" in `docker compose down`,
    # so an image-only leak has no project label for the inventories above.
    # Derive the project only from the EXACT tag shape `<project>-<service>:latest`
    # with a claimable project — no substring, glob or age-only guess. Kept
    # consistent with cleanup-run-scoped-ci-image.sh, which re-validates.
    [[ -n "$RUN_IMAGE_SERVICE" && "$image_ref" == *"-${RUN_IMAGE_SERVICE}:latest" ]] || continue
    image_project="${image_ref%"-${RUN_IMAGE_SERVICE}:latest"}"
    if [[ -n "$RUN_IMAGE_PROJECT_RE" && "$image_project" =~ $RUN_IMAGE_PROJECT_RE ]]; then
      printf '%s\n' "$image_project" >>"$tmp"
    fi
  done <"$image_tmp"
  # `awk NF` drops blanks and exits 0 on empty input — an empty host is a valid
  # inventory, unlike a failed listing above.
  sort -u "$tmp" | awk 'NF' > "$out" || { rm -f "$tmp" "$image_tmp"; return 1; }
  rm -f "$tmp" "$image_tmp"
}

# Ids of one resource class belonging to a project. A failed query returns
# non-zero rather than an empty list, so a transient docker error cannot read as
# "this project has no containers" and let the caller claim a complete teardown.
list_scope_ids() {
  local scope="$1" project="$2" sel="label=com.docker.compose.project=$2"
  case "$scope" in
    container) docker ps -aq --filter "$sel" ;;
    network)   docker network ls -q --filter "$sel" ;;
    volume)    docker volume ls -q --filter "$sel" ;;
  esac
}

# Creation time of one resource, as a unix epoch; empty if it cannot be read.
#
# `{{json .Created}}`, not `{{.Created}}`: a bare `.Created` renders through Go's
# default layout, and for NETWORKS that is
# `2026-08-11 03:21:25.146460964 +0200 CEST` — space-separated, with a timezone
# NAME — which no ISO parser accepts. Containers and volumes happen to render
# RFC3339, so a stub modelling only those hides the defect completely (this
# script shipped with exactly that blind spot until the formats were read off
# the real daemon). `json` marshals every one of them as RFC3339. Parsing lives
# in scripts/gc_stack_time.py, where it is unit-testable without a daemon.
# A failed inspect keeps the resource, and now SAYS WHY. Discarding the daemon's
# stderr made a permissions problem and a vanished resource produce the identical
# silent keep, so an operator reading the log could not tell a healthy skip from
# a broken one.
resource_created_epoch() {
  local scope="$1" id="$2" raw rc=0
  case "$scope" in
    container) raw="$(docker inspect --format '{{json .Created}}' "$id" 2>&1)" || rc=$? ;;
    network)   raw="$(docker network inspect --format '{{json .Created}}' "$id" 2>&1)" || rc=$? ;;
    volume)    raw="$(docker volume inspect --format '{{json .CreatedAt}}' "$id" 2>&1)" || rc=$? ;;
  esac
  if [[ "$rc" -ne 0 ]]; then
    warn "WARNING: cannot inspect ${scope} ${id} (rc=${rc}: ${raw%%$'\n'*})"
    return 0
  fi
  [[ -n "$raw" ]] || return 0
  python3 "${SCRIPT_DIR}/gc_stack_time.py" created "$raw"
}

# Containers are force-removed: the creation gate has already established they
# belong to the finished run. Volumes and networks are NOT forced, deliberately
# — see reap_project. Docker refuses to remove a volume still mounted, or a
# network with active endpoints, and that refusal is the protection.
remove_resource() {
  local scope="$1" id="$2"
  case "$scope" in
    container) docker rm -f "$id" >/dev/null ;;
    network)   docker network rm "$id" >/dev/null ;;
    volume)    docker volume rm "$id" >/dev/null ;;
  esac
}

# Remove the resources of a project whose owning run is over, keeping any that
# postdate the moment that run finished.
#
# This gate is DEFENCE IN DEPTH, not the correctness argument. What makes the
# teardown safe is that a claimable project name is unique per run ATTEMPT (see
# the header of gc-orphaned-ci-stacks.sh), so a rerun never shares a project — and therefore never
# shares a volume — with the finished attempt this is tearing down.
# Their creation timestamp is the observable that distinguishes them: anything
# created at or after the recorded completion cannot belong to the finished run,
# so it is kept. An unreadable timestamp is also kept, and reported.
reap_containers() {
  local project="$1" finished_epoch="$2" ids="$3" rc=0 id created
  for id in $ids; do
    created="$(resource_created_epoch container "$id")"
    if [[ -z "$created" ]]; then
      warn "WARNING: cannot read the creation time of container ${id} (${project}) — KEEPING it"
      rc=1; continue
    fi
    if [[ "$created" -ge "$finished_epoch" ]]; then
      warn "KEEPING container ${id}: created after that run finished, so a RERUN owns it"
      rerun_guarded=$(( rerun_guarded + 1 )); continue
    fi
    if [[ -n "$DRY_RUN" ]]; then
      log "DRY RUN would remove container ${id} of ${project}"
      would_remove_here=$(( would_remove_here + 1 ))
      dry_run_removed_containers="${dry_run_removed_containers} ${id}"
      continue
    fi
    if remove_resource container "$id"; then removed_here=$(( removed_here + 1 )); else rc=1; fi
  done
  return "$rc"
}

# Volumes and networks are removed WITHOUT --force, and a refusal is a KEEP.
#
# Their creation time proves nothing: `docker compose up` REUSES an existing
# named volume or network across attempts, so a rerun routinely ADOPTS ones that
# predate the completed run (a review finding on the donor). Deleting on a
# timestamp would then destroy a live rerun's database.
#
# What does hold is the daemon's own reference count, evaluated atomically
# inside the remove call: a volume any container still mounts, or a network with
# active endpoints, cannot be removed. A live rerun holds both through its
# running containers, so it protects itself — and unlike a check we perform
# first, there is no window between deciding and acting.
reap_unforced() {
  local scope="$1" project="$2" ids="$3" id err err_lc
  for id in $ids; do
    if [[ -n "$DRY_RUN" ]]; then
      log "DRY RUN would remove ${scope} ${id} of ${project}"
      would_remove_here=$(( would_remove_here + 1 )); continue
    fi
    # Only an IN-USE refusal is the expected, healthy outcome. Classifying every
    # failure that way turned a daemon or permissions fault into a reassuring
    # "something still references it", so a real fault reported as success while
    # the leak stayed. The daemon's own wording is the discriminator, and
    # anything else counts as an error and reaches the exit code.
    # Lowercased with `tr` and matched with the bash operator rather than
    # `grep -q`: under `pipefail` a matching `grep -q` can exit 141 when it
    # closes the pipe early, which would invert a successful match into a
    # failure. bash 3.2 has no `${var,,}`, hence the explicit tr.
    if err="$(remove_resource "$scope" "$id" 2>&1)"; then
      removed_here=$(( removed_here + 1 ))
      continue
    fi
    err_lc="$(printf '%s' "$err" | tr 'A-Z' 'a-z')"
    if [[ "$err_lc" == *"in use"* || "$err_lc" == *"active endpoints"* || "$err_lc" == *"being used"* ]]; then
      log "keeping ${scope} ${id} of ${project}: still referenced (${err%%$'\n'*})"
      rerun_guarded=$(( rerun_guarded + 1 ))
    else
      warn "ERROR: could not remove ${scope} ${id} of ${project}, and NOT because it is in use: ${err%%$'\n'*}"
      unforced_errors=$(( unforced_errors + 1 ))
    fi
  done
}

# Reap the one exact Compose-built image that can belong to this project. The helper independently validates the canonical run-id+attempt
# shape, verifies the internally-derived canonical RepoTag plus exact Compose
# project/service labels whenever the daemon supplies them, refuses every
# remaining container reference, and uses unforced `docker image rm`. This call
# happens only AFTER reap_containers, so containers are always handled before
# images.
# The image helper's verdict for project $1 (exit $2, output $3): counts the
# keep or the removal, and returns 1 for any error. Split out of
# reap_run_scoped_image.
_judge_image_cleanup() {
  local project="$1" rc="$2" output="$3" outcome
  if [[ "$rc" -eq 3 ]]; then
    # A live reference is the expected, self-protecting refusal: a keep.
    rerun_guarded=$(( rerun_guarded + 1 ))
    return 0
  fi
  if [[ "$rc" -eq 6 ]]; then
    # An ownership-label mismatch is NOT a rerun's keep: the image is kept, and
    # the inconsistency is an error the tick must report (hstack#2334).
    warn "ERROR: the image of ${project} carries Compose ownership labels that contradict its tag — KEPT, and reported"
    return 1
  fi
  if [[ "$rc" -ne 0 ]]; then
    warn "ERROR: exact image cleanup for ${project} failed with rc=${rc}"
    return 1
  fi

  outcome="$(printf '%s\n' "$output" | sed -n 's/.*RUN_IMAGE_CLEANUP outcome=\([^ ]*\).*/\1/p' | tail -1)"
  case "$outcome" in
    removed) removed_here=$(( removed_here + 1 )) ;;
    would-remove) would_remove_here=$(( would_remove_here + 1 )) ;;
    absent) ;;
    *)
      warn "ERROR: exact image cleanup for ${project} returned success without a recognised outcome"
      return 1
      ;;
  esac
}

reap_run_scoped_image() {
  local project="$1" output rc=0 args
  # The same claimable shape the inventory used; the helper re-validates it
  # independently from its own rendered copy of the pattern.
  [[ -n "$RUN_IMAGE_SERVICE" && -n "$RUN_IMAGE_PROJECT_RE" && "$project" =~ $RUN_IMAGE_PROJECT_RE ]] || return 0

  args=(--project "$project" --skip-project-container-removal)
  if [[ -n "$DRY_RUN" ]]; then
    # The container pass above only SIMULATED its removals; hand the helper
    # exactly those ids, so its dry-run reference check previews what the real
    # sweep would see instead of refusing on containers it would have removed.
    args+=(--dry-run --simulated-removed-containers "${dry_run_removed_containers# }")
  fi
  # The helper's docker calls are its own; the whole call is bounded here.
  output="$(with_timeout "$(( DOCKER_TIMEOUT_SECONDS * 3 ))" \
              bash "${SCRIPT_DIR}/cleanup-run-scoped-ci-image.sh" "${args[@]}" 2>&1)" || rc=$?
  # Replayed on stdout only for a success; any refusal or failure goes to stderr
  # with the helper's own words, so it reaches the operator's log as a warning.
  if [[ -n "$output" ]]; then
    if (( rc == 0 )); then
      while IFS= read -r line; do log "$line"; done <<< "$output"
    else
      while IFS= read -r line; do warn "$line"; done <<< "$output"
    fi
  fi
  _judge_image_cleanup "$project" "$rc" "$output"
}

# Every id is listed BEFORE anything is deleted. Listing inside the delete loop
# meant a later scope failing left containers already gone — a partial teardown
# under a function promising the opposite.
# Fill the CALLER's c_ids / n_ids / v_ids (bash locals are dynamically scoped)
# with project $1's containers, networks and volumes; 1 when any listing failed.
# Split out of reap_project.
_list_project_ids() {
  local project="$1" scope
  for scope in container network volume; do
    if ! ids="$(list_scope_ids "$scope" "$project")"; then
      warn "ERROR: cannot list ${scope}s of ${project} — leaving the whole project untouched rather than half-reaping it"
      return 1
    fi
    case "$scope" in
      container) c_ids="$ids" ;; network) n_ids="$ids" ;; volume) v_ids="$ids" ;;
    esac
  done
}

reap_project() {
  local project="$1" finished_epoch="$2" rc=0 c_ids n_ids v_ids
  removed_here=0
  would_remove_here=0
  dry_run_removed_containers=""
  unforced_errors=0
  _list_project_ids "$project" || return 1
  # Containers first: removing them releases the volume/network references, so
  # a genuinely leaked stack becomes collectable in this same pass. The exact
  # run-scoped image is LAST: a container must never be removed after its image.
  reap_containers "$project" "$finished_epoch" "$c_ids" || rc=1
  reap_unforced network "$project" "$n_ids"
  reap_unforced volume "$project" "$v_ids"
  reap_run_scoped_image "$project" || rc=1
  # A non-in-use removal failure is a genuine fault, so it must reach the exit
  # code rather than being absorbed into the reassuring "still referenced" count.
  (( unforced_errors == 0 )) || rc=1
  return "$rc"
}
