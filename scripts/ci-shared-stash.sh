#!/usr/bin/env bash
# ci-shared-stash.sh — host-local cross-job transfer for single-host self-hosted CI.
#
# Why this exists (hstack#969). When ALL CI runners are self-hosted on the SAME host
# (single Mac / single VM / single bare-metal box, same user → same $HOME), pushing
# in-run cross-job payloads through ``actions/upload-artifact`` + ``download-artifact``
# round-trips megabytes per job through GitHub's account-wide artifact-storage quota.
# QTP exhausted that quota in ~8 days at ~50 PR runs × ~9 MB/run and every open PR
# became unmergeable until manual cleanup + a 6-12h billing-cache recalc.
#
# This helper replaces the artifact round-trip with a directory under $HOME (shared
# across every runner on the host) plus a bounded prune. Network-free, quota-free,
# disk-bounded.
#
# When to use this:
#   YES — every CI runner for this repo lives on ONE host, same user, same $HOME.
#         Cross-JOB transfer inside a single CI RUN.
#   NO  — GitHub-hosted runners (fresh VM per job; no shared $HOME).
#   NO  — Multi-host self-hosted (different machines have different $HOME).
#   NO  — Cross-RUN reuse keyed by content hash. ``actions/cache`` is the right
#         tool there; orthogonal to this issue.
#
# Subcommands:
#   stash   <bucket> <key> <src-path>
#       Copy <src-path> into ``${cache_root}/<bucket>/<key>`` and prune entries in
#       the same bucket older than ${HSTACK_CI_CACHE_MAX_AGE_DAYS:-1} days.
#   restore <bucket> <key> <dest-path>
#       Copy ``${cache_root}/<bucket>/<key>`` to <dest-path>. Fails loud (exit 2,
#       per the "could not find the key" code in the exit-codes table below) with
#       an ``ls -la`` of the bucket if the entry is missing — the upstream stash
#       didn't run, didn't see this key, or got pruned between the two lanes
#       (e.g. attempt-id mismatch).
#   prune   <bucket>
#       Standalone prune — same find/delete that ``stash`` runs inline. Useful
#       for periodic cleanup outside the CI flow.
#
# Env knobs:
#   HSTACK_CI_CACHE_ROOT       (default: $HOME/hstack-ci-cache)
#                              Root directory for buckets.
#   HSTACK_CI_CACHE_MAX_AGE_DAYS (default: 1)
#                              Files older than N days are deleted on ``stash``
#                              and ``prune``. Bounds worst-case disk footprint at
#                              N × per-PR-write-volume.
#
# Exit codes:
#   0   success (incl. ``prune`` partial-failure — see note below)
#   1   user error (missing args, missing source file, invalid bucket/key)
#   2   restore could not find the key
#
# Note on ``prune`` failure modes: the inline pattern is
# ``find ... 2>/dev/null || true`` (see ``_prune_bucket`` below). Both the
# exit code AND the stderr stream are suppressed — the ``|| true`` swallows
# the non-zero return, and ``2>/dev/null`` discards permission-denied /
# corrupted-directory error text. This is intentional for transient FS
# races (a concurrent purge from another job racing the same entry), but
# the trade-off is real: an operator scanning the job log will see
# NOTHING on a real failure, not just a clean exit. The NEXT stash
# retries the prune, so a one-off failure to reap stale data is
# acceptable; if the bucket directory grows beyond the expected ~24h
# footprint, log into the runner host and inspect manually (the job log
# alone is not enough).

set -euo pipefail

_die() {
  local code=$1
  shift
  printf 'ci-shared-stash: %s\n' "$*" >&2
  exit "${code}"
}

_cache_root() {
  printf '%s' "${HSTACK_CI_CACHE_ROOT:-${HOME}/hstack-ci-cache}"
}

_max_age_days() {
  printf '%s' "${HSTACK_CI_CACHE_MAX_AGE_DAYS:-1}"
}

_bucket_dir() {
  local bucket=$1
  printf '%s/%s' "$(_cache_root)" "${bucket}"
}

_validate_bucket_or_die() {
  local bucket=$1
  case "${bucket}" in
    "" | *..* | */* | *$'\n'*)
      _die 1 "invalid bucket name '${bucket}' — must be non-empty and contain no '/', '..', or newline"
      ;;
  esac
}

_validate_key_or_die() {
  local key=$1
  case "${key}" in
    "" | *..* | */* | *$'\n'*)
      _die 1 "invalid key '${key}' — must be non-empty and contain no '/', '..', or newline"
      ;;
  esac
}

_prune_bucket() {
  local bucket_dir=$1
  local max_age=$2
  if [ ! -d "${bucket_dir}" ]; then
    return 0
  fi
  # ``-mindepth 1`` prevents the bucket directory itself from being deleted.
  # ``-mtime +N`` selects entries strictly older than N×24h.
  # ``|| true`` keeps a transient FS race (concurrent purge from another job)
  # from killing the calling step — the next stash will retry the prune.
  find "${bucket_dir}" -mindepth 1 -mtime "+${max_age}" -print -delete 2>/dev/null || true
}

cmd_stash() {
  local bucket=${1:-}
  local key=${2:-}
  local src=${3:-}
  [ -n "${bucket}" ] || _die 1 "stash: missing bucket (usage: stash <bucket> <key> <src-path>)"
  [ -n "${key}" ] || _die 1 "stash: missing key (usage: stash <bucket> <key> <src-path>)"
  [ -n "${src}" ] || _die 1 "stash: missing src-path (usage: stash <bucket> <key> <src-path>)"
  _validate_bucket_or_die "${bucket}"
  _validate_key_or_die "${key}"
  [ -f "${src}" ] || _die 1 "stash: src-path is not a regular file: ${src}"

  local bucket_dir
  bucket_dir="$(_bucket_dir "${bucket}")"
  mkdir -p "${bucket_dir}"

  local dest="${bucket_dir}/${key}"
  # ``cp -f`` overwrites a stale entry under the same key — re-runs of the same
  # (run_id, attempt) lane stay idempotent without a separate ``rm`` step.
  cp -f "${src}" "${dest}"
  local size
  size="$(du -h "${dest}" 2>/dev/null | awk '{print $1}')"
  printf 'ci-shared-stash: stashed %s -> %s (%s)\n' "${src}" "${dest}" "${size:-?}"

  _prune_bucket "${bucket_dir}" "$(_max_age_days)"
}

cmd_restore() {
  local bucket=${1:-}
  local key=${2:-}
  local dest=${3:-}
  [ -n "${bucket}" ] || _die 1 "restore: missing bucket (usage: restore <bucket> <key> <dest-path>)"
  [ -n "${key}" ] || _die 1 "restore: missing key (usage: restore <bucket> <key> <dest-path>)"
  [ -n "${dest}" ] || _die 1 "restore: missing dest-path (usage: restore <bucket> <key> <dest-path>)"
  _validate_bucket_or_die "${bucket}"
  _validate_key_or_die "${key}"

  local bucket_dir
  bucket_dir="$(_bucket_dir "${bucket}")"
  local src="${bucket_dir}/${key}"
  if [ ! -f "${src}" ]; then
    printf 'ci-shared-stash: restore failed — no entry at %s\n' "${src}" >&2
    if [ -d "${bucket_dir}" ]; then
      printf 'ci-shared-stash: bucket %s contents:\n' "${bucket_dir}" >&2
      ls -la "${bucket_dir}" >&2 || true
    else
      printf 'ci-shared-stash: bucket directory does not exist (upstream stash never ran)\n' >&2
    fi
    exit 2
  fi

  mkdir -p "$(dirname "${dest}")"
  cp -f "${src}" "${dest}"
  printf 'ci-shared-stash: restored %s -> %s\n' "${src}" "${dest}"
}

cmd_prune() {
  local bucket=${1:-}
  [ -n "${bucket}" ] || _die 1 "prune: missing bucket (usage: prune <bucket>)"
  _validate_bucket_or_die "${bucket}"
  local bucket_dir
  bucket_dir="$(_bucket_dir "${bucket}")"
  _prune_bucket "${bucket_dir}" "$(_max_age_days)"
}

# Split out of main.
_usage() {
  cat <<'USAGE'
ci-shared-stash.sh — host-local cross-job transfer for single-host self-hosted CI.

Usage:
  ci-shared-stash.sh stash   <bucket> <key> <src-path>
  ci-shared-stash.sh restore <bucket> <key> <dest-path>
  ci-shared-stash.sh prune   <bucket>

Env:
  HSTACK_CI_CACHE_ROOT          default: $HOME/hstack-ci-cache
  HSTACK_CI_CACHE_MAX_AGE_DAYS  default: 1

See docs/ci-cross-job-transfer.md for the regime that gates use of this tool.
USAGE
}

main() {
  local subcommand=${1:-}
  shift || true
  case "${subcommand}" in
    stash) cmd_stash "$@" ;;
    restore) cmd_restore "$@" ;;
    prune) cmd_prune "$@" ;;
    "" | -h | --help | help)
      _usage
      ;;
    *)
      _die 1 "unknown subcommand '${subcommand}' (run --help for usage)"
      ;;
  esac
}

main "$@"
