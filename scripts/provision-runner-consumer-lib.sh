#!/usr/bin/env bash
# provision-runner-consumer-lib.sh -- the runner's ENVIRONMENT SOURCE: the
# --env-file the operator named, plus the consumer checkout the managed-drift
# guard needs to know about.
#
# SOURCED, never executed, by ``provision-runner-env-lib.sh``. It relies on the
# caller for ``die``, ``note`` and ``ENV_FILE``, on ``normalised_env_file`` from
# the environment library and on ``env_record_keys`` from the env-path library;
# the entrypoint calls ``prepare_environment_source`` once, after the arguments
# are parsed and before anything branches on DRY_RUN.
#
# Split out for hstack#2065 because the environment library and the entrypoint
# both sit near the 400-line cap, along the seam this file names: everything
# here decides WHAT the environment source is, and nothing here writes a runner.
#
# WHY THE CONSUMER CHECKOUT BELONGS HERE
#   ``check_managed_drift.sh`` re-renders ``shell/hstack.zsh``, which exports the
#   consumer checkout's MACHINE-LOCAL path, and it may never take that path from
#   PR bytes. When the merge base cannot attest it -- a first adoption has no
#   base ``.hstack.yaml`` -- the runner's own environment is the only source
#   left: HSTACK_CONSUMER_REPO_ROOT, or <PREFIX>_REPO once a prefix exists.
#   Nothing wrote either, so the first runner provisioned for a new consumer
#   failed its first-adoption PR until somebody hand-edited ``.env``.
#
#   The records travel through the SAME stamped source as every other
#   variable: the --env-file bytes plus these records, composed ONCE into a
#   private copy that becomes ENV_FILE. The stamp therefore covers them, a
#   re-run with the same options changes nothing, and nothing downstream learns
#   a second source.

CONSUMER_ROOT=""
CONSUMER_PREFIX=""
CONSUMER_ENV_FILE=""
# Spelled out rather than ``[A-Z]``: a bracket RANGE follows the locale's
# collation in bash 3.2, where it can admit lower-case letters.
_CONSUMER_UPPER="ABCDEFGHIJKLMNOPQRSTUVWXYZ"

# Usage: set_consumer_option <flag> <value>
set_consumer_option() {
  [ -n "$2" ] || die "$1 was given an EMPTY value. That is an unset variable or a typo, not 'no value': omit the option, or pass one."
  case "$1" in
    --consumer-root) CONSUMER_ROOT="$2" ;;
    --consumer-prefix) CONSUMER_PREFIX="$2" ;;
    *) die "set_consumer_option does not handle '$1'." ;;
  esac
}

# Checked HERE, before anything branches on DRY_RUN, so the preview and the real
# run agree. The comparison further in uses ``cmp``, which reports an unreadable
# source the same way it reports a difference -- so a dry run with a missing
# --env-file would announce "would copy" and exit 0 for an operation that cannot
# succeed.
_refuse_unusable_env_file() {
  [ -n "$ENV_FILE" ] || return 0
  [ -e "$ENV_FILE" ] || die "--env-file ${ENV_FILE} does not exist. It is copied into every runner's .env, so provisioning would bring runners online without the environment they were asked for."
  [ -r "$ENV_FILE" ] || die "--env-file ${ENV_FILE} exists but is not readable by this user."
  [ -f "$ENV_FILE" ] || die "--env-file ${ENV_FILE} is not a regular file."
}

# Refused HERE, on the host, because the value lands verbatim as a runner env
# record and is later compared against a shell export: a line break would forge
# a second record, and a character the guard refuses in a shell root would fail
# every PR this runner serves instead of this one command.
_refuse_unusable_consumer_options() {
  [ -n "$CONSUMER_ROOT" ] || die "--consumer-prefix ${CONSUMER_PREFIX} needs --consumer-root: the prefix only names the variable, the root is its value."
  case "$CONSUMER_ROOT" in
    /*) : ;;
    *) die "--consumer-root must be an absolute path; got '${CONSUMER_ROOT}'. The runner stores it verbatim, and the managed-drift guard refuses a relative root." ;;
  esac
  case "$CONSUMER_ROOT" in
    *[\"\`\$\\]* | *$'\n'* | *$'\r'*)
      die "--consumer-root contains a quote, backquote, dollar, backslash or line break; got '${CONSUMER_ROOT}'. The managed-drift guard refuses such a root as an unsafe shell path, and a line break would forge a second runner environment record." ;;
  esac
  [ -d "$CONSUMER_ROOT" ] || die "--consumer-root ${CONSUMER_ROOT} is not an existing directory on this host. It must name the consumer checkout the operator runs 'hstack sync' in, on the machine these runners serve."
  [ -n "$CONSUMER_PREFIX" ] || return 0
  case "$CONSUMER_PREFIX" in
    [!$_CONSUMER_UPPER]* | *[!${_CONSUMER_UPPER}0123456789_]*)
      die "--consumer-prefix must be the consumer's repo.env_var_prefix, matching ^[A-Z][A-Z0-9_]*\$; got '${CONSUMER_PREFIX}'." ;;
  esac
}

# The runner applies the LAST assignment of a key, so a key that both the env
# file and an option set would have one of the two silently ignored.
# Usage: _refuse_keys_the_env_file_sets <option> <key>...
_refuse_keys_the_env_file_sets() {
  local option="$1" listed="" key="" nl=$'\n'
  shift
  [ -n "$ENV_FILE" ] || return 0
  listed="$(env_record_keys < "$ENV_FILE")" \
    || die "could not list the keys ${ENV_FILE} sets, so it is not known whether it already sets ${*}."
  for key in "$@"; do
    case "${nl}${listed}${nl}" in
      *"${nl}${key}${nl}"*) die "--env-file ${ENV_FILE} already sets ${key}, and ${option} would set it again. The runner keeps only the last assignment, so one of the two would be silently ignored; set it in exactly one place." ;;
    esac
  done
}

# The ONE composed copy of the environment source, created on first use from the
# --env-file bytes. Every composer (the consumer records here, the action archive
# cache records in provision-runner-action-cache-lib.sh) appends to it, so the
# stamp covers them all and the entrypoint's EXIT trap removes one file.
_composed_env_copy() {
  [ -z "$CONSUMER_ENV_FILE" ] || return 0
  CONSUMER_ENV_FILE="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-consumer-env.XXXXXX")" \
    || die "could not create a temp file in ${TMPDIR:-/tmp} to compose the runner environment."
  # The entrypoint later replaces this trap with one that ALSO removes the file.
  trap 'rm -f "$CONSUMER_ENV_FILE"' EXIT
  [ -n "$ENV_FILE" ] || return 0
  normalised_env_file "$ENV_FILE" > "$CONSUMER_ENV_FILE" \
    || die "could not read ${ENV_FILE} to compose the runner environment."
}

# A no-op unless --consumer-root or --consumer-prefix was given.
_compose_consumer_environment() {
  local key="" keys=(HSTACK_CONSUMER_REPO_ROOT)
  [ -n "${CONSUMER_ROOT}${CONSUMER_PREFIX}" ] || return 0
  _refuse_unusable_consumer_options
  [ -z "$CONSUMER_PREFIX" ] || keys+=("${CONSUMER_PREFIX}_REPO")
  _refuse_keys_the_env_file_sets --consumer-root "${keys[@]}"
  _composed_env_copy
  for key in "${keys[@]}"; do
    printf '%s=%s\n' "$key" "$CONSUMER_ROOT" >> "$CONSUMER_ENV_FILE" \
      || die "could not write ${key} into the composed runner environment ${CONSUMER_ENV_FILE}."
  done
  note "runner environment: ${ENV_FILE:-no --env-file} plus ${keys[*]}=${CONSUMER_ROOT}"
  ENV_FILE="$CONSUMER_ENV_FILE"
}

# The one call the entrypoint makes: validate the --env-file, then fold the
# consumer records and the action archive cache records into it, so everything
# after sees ONE environment source.
prepare_environment_source() {
  _refuse_unusable_env_file
  _compose_consumer_environment
  _compose_action_cache_environment
}

# shellcheck source=./provision-runner-action-cache-lib.sh
. "$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/provision-runner-action-cache-lib.sh" || {
  printf '\nprovision-runner: cannot source provision-runner-action-cache-lib.sh, the half that gives runners their action archive cache. Restore it with a sync.\n' >&2
  exit 2
}
