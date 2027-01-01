#!/usr/bin/env bash
# cleanup-run-scoped-ci-image.sh — remove one run-scoped CI lane's exact
# Compose-built image after first removing that project's containers.
#
# This is deliberately NOT a prune. The only accepted target is a project of the
# claimable run-scoped shape (`.hstack.yaml` `ci_stack_reaper.lanes`, see
# hstack.ci_stack_reaper_policy / gc-orphaned-ci-stacks.sh):
#
#   <slug>-<lane>[-<k>of<n>]-<github-run-id>-<run-attempt>[-<suffix>]
#
# and the image is derived, never supplied independently:
#
#   <project>-<service>:latest        (`ci_stack_reaper.image_service`)
#
# Some Compose versions stamp that image with project/service ownership labels
# and some do not (the reference consumer's hosted proof returned `<no value>`
# for both). The canonical tag itself is therefore the portable ownership
# record: it contains the validated machine-generated run id plus attempt and
# is re-read from the image's RepoTags before removal. When Compose labels ARE
# present they remain a mandatory second proof and must match exactly; a
# partial or different label set is kept. Any container still referencing the
# image after the exact project's containers are removed is also a keep;
# `docker image rm` is intentionally unforced, so the daemon closes the
# check/remove race as a second guard.
#
# Exit codes: 0 removed / would-remove / absent; 3 refused because a container
# still references the image (an expected keep); 4 argv or an unclaimable
# project; 5 a docker failure; 6 refused because the image's Compose ownership
# labels contradict its tag (an INCONSISTENCY an operator must see, never an
# ordinary keep — hstack#2334); 127 docker missing. Every outcome line carries `RUN_IMAGE_CLEANUP outcome=`.

# Rendered from `.hstack.yaml` `ci_stack_reaper`; the SAME values
# gc-orphaned-ci-stacks.sh bakes. Groups: 1 lane, 2 shard tag, 3 run id,
# 4 attempt, 5 suffix.
RUN_SCOPED_PROJECT_RE=''
# The projects whose built image is claimable, per lane (hstack#2382); a project
# must match it AND the pattern above, whose groups are read.
RUN_IMAGE_PROJECT_RE=''
RUN_IMAGE_SERVICE=''

set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage: cleanup-run-scoped-ci-image.sh --project <run-scoped-project> [--skip-project-container-removal] [--dry-run]

  --project NAME
      Exact run-scoped project:
      <slug>-<lane>[-<k>of<n>]-<run-id>-<run-attempt>[-<suffix>]
  --skip-project-container-removal
      Do not remove project containers. For the terminal-run janitor only,
      after its timestamp-aware container pass has already run.
  --dry-run
      Report the exact target without removing containers or the image.
  --simulated-removed-containers "ID ..."
      With --dry-run and --skip-project-container-removal: the container ids
      the caller's own dry run WOULD have removed, simulated away from the
      image's reference set exactly as this script simulates its own.
EOF
}

project=""
skip_project_container_removal=0
dry_run=0
simulated_removed_containers=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      [[ $# -ge 2 ]] || { echo "cleanup-run-scoped-ci-image: --project requires a value" >&2; exit 4; }
      project="$2"
      shift 2
      ;;
    --skip-project-container-removal)
      skip_project_container_removal=1
      shift
      ;;
    --dry-run)
      dry_run=1
      shift
      ;;
    --simulated-removed-containers)
      [[ $# -ge 2 ]] || { echo "cleanup-run-scoped-ci-image: --simulated-removed-containers requires a value" >&2; exit 4; }
      simulated_removed_containers="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "cleanup-run-scoped-ci-image: unknown argument: $1" >&2
      usage
      exit 4
      ;;
  esac
done

[[ -n "$project" ]] || { echo "cleanup-run-scoped-ci-image: --project is required" >&2; usage; exit 4; }

# The run id AND attempt are mandatory ownership components: a run-id-only tag
# can be adopted by a rerun, so this helper refuses it rather than guessing.
if [[ -z "$RUN_SCOPED_PROJECT_RE" || -z "$RUN_IMAGE_SERVICE" || -z "$RUN_IMAGE_PROJECT_RE" ]]; then
  echo "cleanup-run-scoped-ci-image: REFUSING project '$project': no run-scoped lane or no image service is configured (.hstack.yaml ci_stack_reaper.lanes / ci_stack_reaper.image_service), so no image is claimable." >&2
  exit 4
fi
if [[ "$project" =~ $RUN_IMAGE_PROJECT_RE && "$project" =~ $RUN_SCOPED_PROJECT_RE ]]; then
  scope="${BASH_REMATCH[1]}${BASH_REMATCH[2]}"
  run_id="${BASH_REMATCH[3]}"
  run_attempt="${BASH_REMATCH[4]}"
else
  echo "cleanup-run-scoped-ci-image: REFUSING project '$project': it does not match the claimable run-scoped image shape ${RUN_IMAGE_PROJECT_RE}. The run id plus attempt are the ownership boundary; broad, run-id-only, and operator-named targets are not accepted." >&2
  exit 4
fi
image_ref="${project}-${RUN_IMAGE_SERVICE}:latest"

command -v docker >/dev/null 2>&1 \
  || { echo "cleanup-run-scoped-ci-image: docker not found in PATH; cannot clean exact target $image_ref" >&2; exit 127; }

log() { printf 'cleanup-run-scoped-ci-image: %s\n' "$*"; }
fail() { printf 'cleanup-run-scoped-ci-image: ERROR: %s\n' "$*" >&2; exit 5; }

list_project_containers() {
  docker ps -aq --filter "label=com.docker.compose.project=${project}"
}

list_image_references() {
  # Include stopped/created containers as references too. Docker refuses image
  # deletion for those as well; treating every daemon container object as live
  # is the conservative ownership rule.
  docker ps -aq --filter "ancestor=${image_ref}"
}

project_containers="$(list_project_containers)" \
  || fail "could not list containers for exact project $project; no image was touched"

if [[ -n "$project_containers" && "$skip_project_container_removal" -eq 0 ]]; then
  if [[ "$dry_run" -eq 1 ]]; then
    while IFS= read -r container_id; do
      [[ -n "$container_id" ]] && log "DRY RUN would remove container $container_id of exact project $project before its image"
    done <<< "$project_containers"
  else
    while IFS= read -r container_id; do
      [[ -n "$container_id" ]] || continue
      container_rm_rc=0
      container_rm_err="$(docker rm -f "$container_id" 2>&1 >/dev/null)" || container_rm_rc=$?
      if [[ "$container_rm_rc" -ne 0 ]]; then
        # The gate's own compose-down and this last-resort cleanup can overlap
        # during cancellation. A container listed just above may disappear in
        # between. Re-measure that exact id: vanished is success; still present
        # is a hard refusal before image removal.
        still_present="$(docker ps -aq --filter "id=${container_id}")" \
          || fail "container removal failed and its exact-id recheck also failed for $container_id of $project: ${container_rm_err:-<no docker error>}"
        if [[ -n "$still_present" ]]; then
          fail "could not remove container $container_id of exact project $project; it is still present, so image removal is refused: ${container_rm_err:-<no docker error>}"
        fi
        log "container $container_id of exact project $project vanished during cleanup (the gate's compose teardown won the race); continuing"
      else
        log "removed container $container_id of exact project $project before its image"
      fi
    done <<< "$project_containers"
  fi
fi

image_ids="$(docker image ls --no-trunc --quiet "$image_ref")" \
  || fail "could not inspect whether exact image $image_ref exists; no image was touched"
image_ids="$(printf '%s\n' "$image_ids" | awk 'NF' | sort -u)"
if [[ -z "$image_ids" ]]; then
  log "RUN_IMAGE_CLEANUP outcome=absent scope=$scope run_id=$run_id attempt=$run_attempt project=$project image=$image_ref bytes_before=0 bytes_after=0"
  exit 0
fi
if [[ "$(printf '%s\n' "$image_ids" | wc -l | tr -d ' ')" -ne 1 ]]; then
  fail "exact tag $image_ref resolved to more than one image id, which should be impossible: $(printf '%s' "$image_ids" | tr '\n' ' ')"
fi

# An image built with no label has a null `Labels`, or, as some docker builds print it, no such key at all. Reading the
# missing key as a field (`.Config.Labels`) is a template error before `with` can guard it; `index` gives nil for both.
ownership="$(docker image inspect --format '{{ with index .Config "Labels" }}{{ index . "com.docker.compose.project" }}{{ end }}|{{ with index .Config "Labels" }}{{ index . "com.docker.compose.service" }}{{ end }}|{{.Size}}|{{.Id}}|{{json .RepoTags}}' "$image_ref")" \
  || fail "could not inspect ownership metadata and size for exact image $image_ref; no image was touched"
IFS='|' read -r owner_project owner_service bytes_before image_id repo_tags_json <<< "$ownership"
if [[ "$repo_tags_json" != *\"${image_ref}\"* ]]; then
  fail "image reached through exact ref $image_ref did not report that ref in RepoTags ($repo_tags_json); refusing an ownership-inconsistent removal"
fi

label_missing() {
  [[ -z "$1" || "$1" == "<no value>" ]]
}

ownership_mode="compose-labels"
if label_missing "$owner_project" && label_missing "$owner_service"; then
  # A real Compose shape (measured on hosted runners). The tag is not a caller-controlled wildcard: it was derived above from the
  # anchored generated project carrying both run id and attempt, and RepoTags
  # just proved the daemon still associates that exact name with this image.
  ownership_mode="canonical-tag"
  log "Compose project/service image labels are unavailable; ownership is proven by exact canonical RepoTag $image_ref (run_id=$run_id attempt=$run_attempt)"
elif [[ "$owner_project" != "$project" || "$owner_service" != "$RUN_IMAGE_SERVICE" ]]; then
  echo "cleanup-run-scoped-ci-image: REFUSING image $image_ref: Compose ownership labels are project='${owner_project:-<missing>}' service='${owner_service:-<missing>}', expected project='$project' service='$RUN_IMAGE_SERVICE'. A matching-looking tag without matching ownership is not this lane's image." >&2
  exit 6
fi
[[ "$bytes_before" =~ ^[0-9]+$ ]] \
  || fail "image $image_ref reported a non-numeric byte size '$bytes_before'; refusing an unmeasurable cleanup"

remaining_references="$(list_image_references)" \
  || fail "could not list containers referencing $image_ref; refusing image removal"
# The containers a dry run would have removed before this point: this script's
# own pass (the exact project's containers), or, under
# --skip-project-container-removal, the caller's timestamp-approved pass.
if [[ "$skip_project_container_removal" -eq 0 ]]; then
  simulated_removed="$project_containers"
else
  simulated_removed="$(printf '%s\n' $simulated_removed_containers)"
fi
if [[ "$dry_run" -eq 1 ]]; then
  # Dry-run never calls `docker rm` for the exact project's own containers
  # (see above) — it only logs what it would do. That means the ancestor
  # filter query above still sees those not-yet-removed containers as live
  # references. A real run would have removed them by this point, so
  # simulate that removal here: drop the exact project's own container ids
  # from the reference set before deciding. A reference held by a container
  # OUTSIDE this exact project is never simulated away and still causes the
  # hard refusal below — that refusal is the safety property this script
  # exists for, and dry-run must preview it exactly, not skip it.
  remaining_references="$(comm -23 \
    <(printf '%s\n' "$remaining_references" | awk 'NF' | sort -u) \
    <(printf '%s\n' "$simulated_removed" | awk 'NF' | sort -u))"
fi
if [[ -n "$remaining_references" ]]; then
  echo "cleanup-run-scoped-ci-image: REFUSING image $image_ref: container(s) still reference it after exact-project container cleanup: $(printf '%s' "$remaining_references" | tr '\n' ' '). No image was touched." >&2
  exit 3
fi

if [[ "$dry_run" -eq 1 ]]; then
  log "RUN_IMAGE_CLEANUP outcome=would-remove scope=$scope run_id=$run_id attempt=$run_attempt project=$project image=$image_ref image_id=$image_id ownership=$ownership_mode bytes_before=$bytes_before bytes_after=$bytes_before"
  exit 0
fi

# No --force. If a container appears after the reference probe, the daemon's
# own reference check refuses atomically here instead of deleting through it.
docker image rm "$image_ref" >/dev/null \
  || fail "docker refused unforced removal of exact image $image_ref (id=$image_id); it may have gained a container reference after the probe"

remaining_image_ids="$(docker image ls --no-trunc --quiet "$image_ref")" \
  || fail "could not verify removal of exact image $image_ref"
if [[ -n "$remaining_image_ids" ]]; then
  fail "exact image tag $image_ref still resolves after docker image rm: $(printf '%s' "$remaining_image_ids" | tr '\n' ' ')"
fi

log "RUN_IMAGE_CLEANUP outcome=removed scope=$scope run_id=$run_id attempt=$run_attempt project=$project image=$image_ref image_id=$image_id ownership=$ownership_mode bytes_before=$bytes_before bytes_after=0"

