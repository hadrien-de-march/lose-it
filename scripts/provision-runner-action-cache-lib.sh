#!/usr/bin/env bash
# provision-runner-action-cache-lib.sh -- the runner's ACTION ARCHIVE CACHE
# (hstack#4512): a per-host directory the runner reads action archives from,
# and the job-completed hook that fills it.
#
# SOURCED, never executed, by ``provision-runner-consumer-lib.sh``. It relies on
# the caller for ``die``, ``note``, ``ENV_FILE``, ``BASE_DIR``, ``DRY_RUN``, and
# on the consumer library's ``_composed_env_copy`` and
# ``_refuse_keys_the_env_file_sets``.
#
# WHY
#   Every job on a self-hosted runner downloaded each action archive again: 35 s
#   of a 58 s ``Set up job`` on one consumer, which pushed a 30 s ``quality``
#   job past the 180 s fast-platform lane target. The runner (>= 2.310.0) copies
#   ``<cache>/<owner>_<repo>/<sha>.tar.gz`` from ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE
#   instead of downloading, but never writes that directory, so the hook
#   (``runner-job-completed-hook.sh`` -> ``runner_action_cache_fill.py fill``)
#   fills it from the archives the job just downloaded.
#
# WHERE THE RECORDS GO
#   Into the SAME stamped environment source as every other variable: the
#   --env-file bytes, the consumer records, then these two. A re-run with the
#   same options composes the same bytes, so the stamp matches and nothing is
#   rewritten or restarted. Only a run that manages ``.env`` (an --env-file or a
#   --consumer-root) can carry them: composing them into a run without one would
#   make this provisioner rebuild a ``.env`` the operator never gave it, from
#   these two lines alone.

# ``--action-archive-cache <dir>``; empty means the default under the pool root,
# ``none`` turns the cache off.
ACTION_ARCHIVE_CACHE=""
ACTION_CACHE_DEFAULT_NAME="hstack-action-archive-cache"
# The directory this run prepares; empty when it prepares none.
ACTION_CACHE_DIR=""
# Kept in step with HOOK_DIR / HOOK_NAME in runner_action_cache_fill.py, which
# installs the hook there; a test pins the two together.
ACTION_CACHE_HOOK_RELPATH=".hstack-hooks/runner-job-completed-hook.sh"
ACTION_CACHE_SCRIPT="$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/runner_action_cache_fill.py" || {
  printf '\nprovision-runner: could not resolve the directory of provision-runner-action-cache-lib.sh.\n' >&2
  exit 2
}

# Usage: set_action_cache_option <value>
set_action_cache_option() {
  [ -n "$1" ] || die "--action-archive-cache was given an EMPTY value. That is an unset variable or a typo: omit the option for the default under --base-dir, pass a directory, or pass 'none'."
  ACTION_ARCHIVE_CACHE="$1"
}

# The directory, absolute, or nothing when the cache is off.
action_cache_dir() {
  local base="${BASE_DIR%/}"
  case "$ACTION_ARCHIVE_CACHE" in
    none) return 0 ;;
    "") ;;
    *) printf '%s\n' "$ACTION_ARCHIVE_CACHE"; return 0 ;;
  esac
  case "$base" in
    /*) printf '%s/%s\n' "$base" "$ACTION_CACHE_DEFAULT_NAME" ;;
    *) printf '%s/%s/%s\n' "$PWD" "$base" "$ACTION_CACHE_DEFAULT_NAME" ;;
  esac
}

# The value lands verbatim as a runner env record: a line break would forge a
# second record, and a relative path would resolve against the listener's cwd.
# WHITESPACE too: the runner starts a ``.sh`` job hook as ``bash -e {path}``
# through ProcessStartInfo.Arguments, which splits on spaces, so a hook path
# with a space is never opened and the hook step FAILS every job on the runner
# (agent-review HIGH on hstack#4516). The same set is refused by ``prepare`` in
# runner_action_cache_fill.py, which ``enable`` goes through.
_refuse_unusable_action_cache_dir() {
  case "$1" in
    /*) : ;;
    *) die "--action-archive-cache must be an absolute path or 'none'; got '$1'. The runner reads it verbatim from .env." ;;
  esac
  case "$1" in
    *[\"\'\`\$\\]* | *[[:space:]]*)
      die "--action-archive-cache contains a quote, backquote, dollar, backslash or whitespace; got '$1'. It lands verbatim in every runner's .env, where a line break would forge a second record, and the runner starts the hook under it as an unquoted 'bash -e <path>', where a space splits the path and fails every job. Pass a directory without them, or 'none' (a default under a --base-dir with a space needs an explicit one)." ;;
  esac
}

# Called by ``prepare_environment_source`` after the consumer records.
_compose_action_cache_environment() {
  local dir=""
  dir="$(action_cache_dir)"
  if [ -z "$dir" ]; then
    note "action archive cache: off (--action-archive-cache none)"
    return 0
  fi
  # The NOT-configured branch comes first: a run that writes no record has no
  # path to refuse, and refusing there would fail a run that never used one.
  if [ -z "$ENV_FILE" ]; then
    note "action archive cache: NOT configured. No --env-file or --consumer-root was given, so this run does not manage the runners' .env; pass one, or add the records to a runner with 'python3 ${ACTION_CACHE_SCRIPT} enable --runner-dir <dir> --cache-dir ${dir}' (hstack#4512)."
    return 0
  fi
  _refuse_unusable_action_cache_dir "$dir"
  _refuse_keys_the_env_file_sets --action-archive-cache ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE ACTIONS_RUNNER_HOOK_JOB_COMPLETED
  _composed_env_copy
  printf 'ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=%s\nACTIONS_RUNNER_HOOK_JOB_COMPLETED=%s/%s\n' \
    "$dir" "$dir" "$ACTION_CACHE_HOOK_RELPATH" >> "$CONSUMER_ENV_FILE" \
    || die "could not write the action archive cache records into the composed runner environment ${CONSUMER_ENV_FILE}."
  note "runner environment: plus ACTIONS_RUNNER_ACTION_ARCHIVE_CACHE=${dir} and its job-completed hook"
  ENV_FILE="$CONSUMER_ENV_FILE"
  ACTION_CACHE_DIR="$dir"
}

# Create the directory and install the hook, BEFORE any runner is (re)started
# onto an environment that names them. The preview refuses what the applied run
# refuses: a missing python3 or a missing script is said in both.
ensure_action_archive_cache() {
  [ -n "$ACTION_CACHE_DIR" ] || return 0
  [ -f "$ACTION_CACHE_SCRIPT" ] \
    || die "${ACTION_CACHE_SCRIPT} is missing; it ships beside the provisioner. Restore it with a sync, or pass --action-archive-cache none."
  command -v python3 > /dev/null \
    || die "python3 is not on PATH, and it creates the action archive cache and runs its hook. Install it, or pass --action-archive-cache none."
  if [ "$DRY_RUN" = "1" ]; then
    note "would create the action archive cache ${ACTION_CACHE_DIR} (mode 700) and install its job-completed hook"
    return 0
  fi
  python3 -I "$ACTION_CACHE_SCRIPT" prepare --cache-dir "$ACTION_CACHE_DIR" > /dev/null \
    || die "could not create the action archive cache ${ACTION_CACHE_DIR} or install its hook (see the line above). Fix it, or pass --action-archive-cache none."
  note "action archive cache: ${ACTION_CACHE_DIR}"
}
