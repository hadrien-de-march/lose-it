#!/usr/bin/env bash
# provision-runner-host.sh — bring THIS machine into a self-hosted runner pool.
#
# WHY THIS EXISTS
#   Registering a runner takes one command and looks finished. It is not. A
#   runner configured over a non-interactive ssh session inherits that session's
#   PATH into its ``.path`` file, so every job it later accepts runs without
#   Homebrew on PATH. The runner reports ``online``, GitHub assigns it work, and
#   the work fails with ``gh: command not found`` on somebody's real pull
#   request. That happened on 2026-08-23, an hour after two runners were added
#   to a second host by hand, and the tell was invisible from the GitHub side.
#
#   The lesson is not "remember the .path file". It is that a HOST joins a pool
#   only when its ENVIRONMENT does, and a checklist nobody runs twice is not a
#   mechanism. So this script writes the environment it will need, then PROVES
#   the tools resolve under it before any runner is allowed to come online.
#
# WHAT IT WILL NOT DO
#   * Reconfigure a peer machine. It provisions the host it runs on, full stop.
#   * Touch a runner that is BUSY. A listener with a live Runner.Worker is
#     serving somebody's job; stopping it records that job as a FAILURE on a PR
#     head and the owner chases a phantom red.
#   * Claim a runner NAME that is registered and busy elsewhere.
#     ``config.sh --replace`` claims a name wherever it lives, so a second host
#     pointed at the same --name-prefix would silently steal a listener. The
#     name is queried before anything is downloaded; an idle takeover is
#     announced rather than refused, because it costs a visible offline
#     listener, where a busy one costs somebody an invisible red check.
#   * Half-provision. Every precondition failure exits non-zero naming the
#     missing piece, and a re-run after the fix completes the job rather than
#     duplicating what already exists.
#   * Write a token anywhere, print one under ``bash -x``, or put one where
#     ``ps`` can read it: tracing is suppressed for the variable's whole life
#     and restored, and config.sh is handed it through the environment.
#
# USAGE
#   provision-runner-host.sh --repo <owner/name> --count <n> \
#       --name-prefix <prefix> --base-dir <dir> [--labels a,b] [--host-id <id>] \
#       [--require-cli gh --require-cli codex] [--min-free-gib 25] \
#       [--require-ac] [--env-file <path>] [--adopt-env] [--action-archive-cache <dir>|none] \
#       [--consumer-root <dir> [--consumer-prefix <P>]] [--runner-version <v>] [--dry-run]
#
# Nothing about a particular operator, machine, repository or label is baked in:
# every one of those is an argument. This script is the most likely place in the
# whole two-host plan to leak one environment into canonical bytes, so it holds
# none.
set -euo pipefail

REPO=""
# The server the runners belong to; see is_configured for why it is part of the
# identity, and --github-host for how to point it elsewhere.
GITHUB_HOST="github.com"
COUNT=""
NAME_PREFIX=""
LABELS=""
HOST_ID=""
MIN_FREE_GIB="25"
REQUIRE_AC="0"
ENV_FILE=""
# NO default, deliberately. The pool root is a fact about the HOST, and a
# baked-in path is one operator's workstation layout leaking into a canonical
# template (CLAUDE.md: no hardcoded user/host references in canonical assets)
# -- the documented invocation omitted --base-dir, so any host following it
# silently grew that operator's directory tree (agent-review MEDIUM on
# hstack#1727). Required below, failing loud when unset.
BASE_DIR=""
# Force-rewrite of an existing ``.env`` that carries no digest stamp; see
# env_file_is_current. Off by default: an unstamped env file is refused.
ADOPT_ENV="0"
# The BOOTSTRAP version, and only that. A self-hosted runner configured without
# ``--disableupdate`` -- which is how this script configures one -- is
# force-updated by GitHub to the current release before it will accept a job, so
# this default does not decide which runner ends up running anybody's CI. The
# evidence is on the pool host itself: actions-runner-hstack holds bin.2.335.1
# beside bin.2.336.0 and an ``update.finished`` stamped 2026-07-23, three days
# after 2.336.0 was published. It was provisioned at 2.335.1 and updated itself.
#
# So the default tracks the release the pool already runs. actions/runner#4570
# (open: Runner.Worker deadlocks in Process.Start on macOS arm64, every job
# hangs) is real, but pinning 2.335.1 here would NOT avoid it: the new host
# updates to 2.336.0 on its first job and hangs the same way, while this script
# reports a version it no longer runs. Measured on this pool -- macOS arm64 on
# 2.336.0 -- no Runner.Worker above 90% CPU and jobs complete, so #4570 is not
# universal to the platform. A host that DOES hang is fixed by configuring with
# ``--disableupdate`` by hand, not by this line.
RUNNER_VERSION="2.338.2"
# The published SHA-256 of the tarball for RUNNER_VERSION on this platform. The
# archive is unpacked and its config.sh/svc.sh are EXECUTED, so an unverified
# download is arbitrary code execution on a machine that runs everybody's CI.
# Paired with the version above: change one and the other must change with it,
# which is why --runner-version alone is refused below (tests/test_actions_runner_release.py pins the pair).
RUNNER_SHA256_DEFAULT="25a065af409ffa317ab4d5a3b614dd15fc9c40f2172bc1b35a1b1258e919a388"
RUNNER_SHA256=""
DRY_RUN="0"
REQUIRED_CLIS=()

die() {
  echo "provision-runner-host FAILED: $*" >&2
  exit 1
}

note() { echo "provision-runner-host: $*"; }

usage() {
  sed -n '2,46p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

# ``shift 2`` when only the flag remains fails, and under ``set -e`` that exits
# the script with no message at all -- the operator sees a silent non-zero from a
# tool whose whole contract is naming what went wrong. Every value-taking option
# goes through this, so the diagnostic cannot be forgotten for one of them.
_need_value() {
  [ "$#" -ge 2 ] || die "option '$1' requires a value and none was given."
}

# ---------------------------------------------------------------------------
# The runner model lives beside this file.
#
# Split out because the whole thing had grown past this fleet's 400-line file
# cap, and the seam is a real one: everything below is this MACHINE (its
# arguments, its PATH, its disk, its power), and the libraries are a RUNNER (its
# state on the server, its files on disk, its service). They read REPO,
# RUNNER_PATH, DRY_RUN and BASE_DIR from inside functions, at CALL time, so they
# are sourced BEFORE the arguments are parsed -- which is what lets argument
# validation use the SAME refusals the runner model uses instead of a second
# copy: two copies of a rule are two rules (round-23 of hstack#1727).
#
# ``scripts/provision-runner-host.sh`` is a symlink into this directory, so
# ``dirname "${BASH_SOURCE[0]}"`` would miss the libraries. The link is followed
# to the real file first; a relative target resolves against the link's own
# directory, which is what makes the repo's ``../templates/scripts/...`` work.
# ---------------------------------------------------------------------------
_self="${BASH_SOURCE[0]}"
while [ -L "$_self" ]; do
  _link="$(readlink "$_self")"
  case "$_link" in
    /*) _self="$_link" ;;
    *) _self="$(dirname "$_self")/${_link}" ;;
  esac
done
_lib_dir="$(cd "$(dirname "$_self")" && pwd)"
# Eight, in order: refusals first (what follows validates at source time), lifecycle last.
for _part in provision-runner-preflight-lib.sh provision-runner-host-api.sh provision-runner-env-lib.sh provision-runner-env-suffix-lib.sh provision-runner-env-path-lib.sh provision-runner-path-filter-lib.sh provision-runner-service-lib.sh provision-runner-host-lib.sh; do
  _lib="${_lib_dir}/${_part}"
  [ -f "$_lib" ] || die "a runner-model library is missing: ${_lib}. All eight ship beside this script; a copy of one without the others cannot provision anything."
  # shellcheck source=provision-runner-host-api.sh
  # shellcheck source=provision-runner-preflight-lib.sh
  # shellcheck source=provision-runner-env-lib.sh
  # shellcheck source=provision-runner-env-suffix-lib.sh
  # shellcheck source=provision-runner-env-path-lib.sh
  # shellcheck source=provision-runner-path-filter-lib.sh
  # shellcheck source=provision-runner-service-lib.sh
  # shellcheck source=provision-runner-host-lib.sh
  . "$_lib"
done

while [ "$#" -gt 0 ]; do
  # LABELS, ENV_FILE and RUNNER_VERSION are read by the sourced runner-model
  # library, not by this file. ShellCheck does not follow the source across
  # the resolved-symlink path used below, so it reports them unused.
  # shellcheck disable=SC2034
  case "$1" in
    --repo) _need_value "$@"; REPO="$2"; shift 2 ;;
    --github-host) _need_value "$@"; GITHUB_HOST="$2"; shift 2 ;;
    --count) _need_value "$@"; COUNT="$2"; shift 2 ;;
    --name-prefix) _need_value "$@"; NAME_PREFIX="$2"; shift 2 ;;
    --labels) _need_value "$@"; LABELS="$2"; shift 2 ;;
    --host-id) _need_value "$@"; HOST_ID="$2"; shift 2 ;;
    --require-cli) _need_value "$@"; REQUIRED_CLIS+=("$2"); shift 2 ;;
    --min-free-gib) _need_value "$@"; MIN_FREE_GIB="$2"; shift 2 ;;
    --require-ac) REQUIRE_AC="1"; shift ;;
    # ``_need_value`` counts arguments; it cannot see that the argument is
            # EMPTY. ``--env-file "$UNSET_VAR"`` therefore read as "no env file"
            # and brought runners online without the environment they were asked
            # for, silently (round-11 review of hstack#1727).
    --env-file) _need_value "$@"; [ -n "$2" ] || die "--env-file was given an EMPTY value. That is not 'no env file': it is an unset variable or a typo, and treating it as absent would bring this runner online without the environment it was asked for. Omit the option, or pass a path."; ENV_FILE="$2"; shift 2 ;;
    --adopt-env) ADOPT_ENV="1"; shift ;;
    --consumer-root|--consumer-prefix) _need_value "$@"; set_consumer_option "$1" "$2"; shift 2 ;;
    --action-archive-cache) _need_value "$@"; set_action_cache_option "$2"; shift 2 ;;
    --base-dir) _need_value "$@"; BASE_DIR="$2"; shift 2 ;;
    --runner-version) _need_value "$@"; RUNNER_VERSION="$2"; shift 2 ;;
    --runner-sha256) _need_value "$@"; RUNNER_SHA256="$2"; shift 2 ;;
    --dry-run) DRY_RUN="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "unknown argument '$1'. Run with --help." ;;
  esac
done

[ -n "$REPO" ] || die "--repo <owner/name> is required."
[ -n "$COUNT" ] || die "--count <n> is required."
[ -n "$NAME_PREFIX" ] || die "--name-prefix <prefix> is required."
[ -n "$BASE_DIR" ] || die "--base-dir <dir> is required: it is the pool root every runner directory, tarball and completion marker lives under, and this canonical template ships no default because a baked-in path would be one operator's machine layout imposed on every host."
refuse_mac_pool_labels "$LABELS" "--labels" || die "refusing to register a macOS runner with a universal-pool label (hstack#4715); nothing on this host was touched."
# The prefix becomes a DIRECTORY NAME under the pool root, so anything that can
# leave that root has to be refused here. It matters more since re-registration
# learned to run ``config.sh remove --local``: ``--name-prefix ../peer`` would
# aim that at another host-local runner and destroy a configuration this script
# promises never to touch. A positive charset, not a blocklist -- the ways to
# spell a traversal are not enumerable, and a leading dash would also be read as
# an option by the tools this name is passed to.
case "$NAME_PREFIX" in
  *[!A-Za-z0-9._-]* | -* | *..*)
    die "--name-prefix must be a plain directory name matching [A-Za-z0-9._-], not starting with '-' and containing no '..'; got '${NAME_PREFIX}'. It names a directory under the pool root, and a prefix that escapes that root would let this script reconfigure or REMOVE a runner it does not own."
    ;;
esac
case "$REPO" in */*) : ;; *) die "--repo must be <owner>/<name>; got '$REPO'." ;; esac
require_whole_number "$COUNT" 1 "--count" "It is how many runners this host registers."
require_whole_number "$MIN_FREE_GIB" 0 "--min-free-gib" "It is the free-space floor, in GiB, below which provisioning refuses to add a runner."

# The version is not only a URL segment: it is interpolated into the tarball
# path under the pool root and into the completion marker beside it. A value
# such as ../../../victim/archive normalises OUTSIDE that root, so the download
# and the marker write land on a file this script does not own -- the same class
# of escape --name-prefix is checked for above, through a different door. A
# positive charset for the shape a release tag actually has.
case "$RUNNER_VERSION" in
  '' | *[!0-9.]* | .* | *. | *..*)
    die "--runner-version must be a release number of digits and dots, such as 2.338.2; got '${RUNNER_VERSION}'. It is interpolated into paths under ${BASE_DIR}, and a value that can leave that directory would make this script write outside the runner pool."
    ;;
esac

# A version this script did not ship a digest for must bring its own. Refusing
# is the only safe default: silently skipping verification for "unknown" versions
# would make the guard opt-out by typo.
if [ -z "$RUNNER_SHA256" ]; then
  [ "$RUNNER_VERSION" = "2.338.2" ] || die "--runner-version ${RUNNER_VERSION} has no built-in checksum, so the archive could not be verified before its scripts are executed. Pass --runner-sha256 <hex> (the value published in that release's notes on github.com/actions/runner)."
  RUNNER_SHA256="$RUNNER_SHA256_DEFAULT"
fi
case "$RUNNER_SHA256" in
  *[!a-f0-9]* | "") die "--runner-sha256 must be a lowercase hex digest; got '${RUNNER_SHA256}'." ;;
esac
# ...and the right LENGTH. Checking only the alphabet accepted
# ``--runner-sha256 a``, which a dry run reported as fine although no observed
# SHA-256 can ever equal it -- so the refusal arrived only after downloading the
# archive, which is precisely the ordering this preflight exists to invert
# (round-4 review of hstack#1727).
[ "${#RUNNER_SHA256}" -eq 64 ] \
  || die "--runner-sha256 must be a 64-character SHA-256 digest; got ${#RUNNER_SHA256} characters ('${RUNNER_SHA256}'). No archive can match a digest of another length, so this would fail after the download rather than before it."

# Checked HERE, before anything branches on DRY_RUN, so the preview and the real
# run agree: a preview that reports a success the real run will not have is
# worse than no preview. The --env-file checks and the --consumer-root records
# (hstack#2065) settle into ONE ENV_FILE here; see provision-runner-consumer-lib.sh.
prepare_environment_source

# ---------------------------------------------------------------------------
# The environment the runner will actually run jobs under.
#
# A LOGIN shell is the only place the operator's real PATH exists: package
# managers add themselves to the login profile, and a non-interactive ssh
# command sees none of it. Reading it here, once, is what makes this script
# usable over ssh at all -- which is exactly the situation that produced the
# broken host this guard exists to prevent.
# ---------------------------------------------------------------------------
# Its stderr and its status are both KEPT. ``2>/dev/null || true`` turned three
# different problems -- no such shell, a login profile that dies, a profile that
# prints a warning and a PARTIAL path -- into one empty string and one generic
# error. The third is the dangerous one: a profile that fails halfway still
# writes some of $PATH to stdout, and accepting it would provision a runner with
# a plausible-looking but incomplete environment, which is the exact failure
# this script exists to prevent.
login_path() {
  local shell="${SHELL:-/bin/sh}" out rc=0
  # The single quotes are the point: $PATH must be expanded by the CHILD
  # login shell, whose value is the one being read. A double-quoted form
  # would echo back this session's PATH -- exactly the wrong answer, and the
  # bug this function exists to prevent.
  # shellcheck disable=SC2016
  out="$("$shell" -l -c 'printf %s "$PATH"' 2>"$LOGIN_PATH_ERR_FILE")" || rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  printf '%s' "$out"
}

LOGIN_PATH_ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/hstack-login-path.XXXXXX")" || die "could not create a temp file in ${TMPDIR:-/tmp} to capture the login shell's stderr. Under set -e that killed provisioning with no message at all, which is the one failure the diagnostics below exist to prevent."
RUNNER_PATH=""
login_rc=0
RUNNER_PATH="$(login_path)" || login_rc=$?
login_why="$(tr '\n' ' ' < "$LOGIN_PATH_ERR_FILE" | sed 's/[[:space:]]*$//')"
rm -f "$LOGIN_PATH_ERR_FILE"
[ "$login_rc" -eq 0 ] || die "the login shell '${SHELL:-/bin/sh} -l' exited ${login_rc} while reporting its PATH${login_why:+ (it said: ${login_why})}. Refusing to provision from a PATH that may be partial: a profile that dies halfway still prints what it had, and a runner given that comes online and fails jobs."
[ -z "$login_why" ] || note "the login shell wrote to stderr while reporting PATH (it said: ${login_why}); it exited 0, so the PATH is being used"
RUNNER_PATH="$(drop_safety_hook_dirs "$RUNNER_PATH")"
RUNNER_STATE_ERR_FILE="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-state.XXXXXX")" || die "could not create a temp file in ${TMPDIR:-/tmp} to capture the runner-state query's stderr. Same reason: a full or unwritable temp directory must say so, not end the run silently."
RUNNER_STATE_STATUS_FILE="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-status.XXXXXX")" || die "could not create a temp file in ${TMPDIR:-/tmp} to capture the runner-state query's listener status. Same reason: a full or unwritable temp directory must say so, not end the run silently."
trap 'rm -f "$RUNNER_STATE_ERR_FILE" "$RUNNER_STATE_STATUS_FILE" "$CONSUMER_ENV_FILE"' EXIT
[ -n "$RUNNER_PATH" ] || die "could not read a login-shell PATH from '${SHELL:-/bin/sh} -l'. Without it the runner would inherit this session's PATH, which is how a host ends up online and unable to run any job."

require_directory_or_absent "$BASE_DIR" "the pool root (--base-dir)"
# ``shasum`` is the macOS spelling and ``sha256sum`` the GNU one; this template
# ships to both. Neither being present is a refusal, not a skip.
# The probe and the call must use the SAME PATH: probing the caller's while
# running under the runner's picks the wrong branch exactly when they differ.
_sha256_of() {
  sha256_hex < "$1"
}

# Fetching the runner DISTRIBUTION is a fact about this machine, not about
# any one runner: it is downloaded once into the pool root and every runner
# on the host unpacks the same tarball. That is why it sits on this side of
# the seam while everything that takes a runner NAME sits on the other.
download_runner_tarball() {
  local tarball="$1" cached
  # A cached archive is verified too, and this is the whole guarantee rather
  # than a refinement of it: the check added for fresh downloads is worth
  # nothing if a file already sitting at this path is unpacked and EXECUTED
  # without one. That file may predate the check, or may have been written by
  # something else entirely -- the pool root is a directory on a shared host.
  # BEFORE the cached branch: a symlinked archive used to take it, verify, and
  # be unpacked from outside --base-dir, while the weaker link-only guard meant
  # for exactly that sat below this early return (round-18 of hstack#1727).
  if require_regular_file_or_absent "$tarball" "the cached runner archive"; then
    cached="$(_sha256_of "$tarball")" \
      || die "a runner archive is already cached at ${tarball} but its SHA-256 could not be computed; refusing to unpack and execute it unverified."
    [ "$cached" = "$RUNNER_SHA256" ] \
      || die "the cached runner archive at ${tarball} does not match the expected checksum for ${RUNNER_VERSION} (expected ${RUNNER_SHA256}, got ${cached}). It is NOT being deleted automatically, because a wrong archive at a known path is worth looking at rather than discarding: inspect it, then 'rm ${tarball}' and re-run."
    note "reusing the cached runner ${RUNNER_VERSION} (checksum verified)"
    return 0
  fi
  note "downloading runner ${RUNNER_VERSION}"
  # An ``&&`` list here would be the whole function's exit status under
  # ``set -e``: on the non-dry-run path the test fails, the list returns 1, and
  # the script exits silently in the middle of provisioning. An if-block cannot
  # do that.
  # ``curl -o`` writes THROUGH a symlink, and BLOCKS forever on a FIFO. A
  # pre-existing ``.part`` aimed at a peer runner's ``.path`` was overwritten by
  # a download that then verified and completed normally (round-14 review of
  # hstack#1727). Checked BEFORE the dry-run return so the preview refuses what
  # the applied run refuses (agent-review MEDIUM on hstack#1727); only the fetch
  # itself is gated on DRY_RUN. The archive path itself needs no second guard
  # here: reaching this line means the check above returned 1, which it does
  # only for a path that does not exist at all.
  require_regular_file_or_absent "${tarball}.part" "the partial runner download" || :
  if [ "$DRY_RUN" = "1" ]; then
    return 0
  fi
  PATH="$RUNNER_PATH" curl -fsSL -o "${tarball}.part" \
    "https://github.com/actions/runner/releases/download/v${RUNNER_VERSION}/actions-runner-osx-arm64-${RUNNER_VERSION}.tar.gz" \
    || die "could not download the runner tarball for version ${RUNNER_VERSION}."
  # Verified BEFORE the rename, so a mismatched archive never becomes the
  # cached ``$tarball`` a later run would trust and unpack without re-checking.
  local observed
  observed="$(_sha256_of "${tarball}.part")" \
    || { rm -f "${tarball}.part"; die "could not compute a SHA-256 for the downloaded archive; refusing to unpack and execute it unverified."; }
  if [ "$observed" != "$RUNNER_SHA256" ]; then
    rm -f "${tarball}.part"
    die "the runner archive for ${RUNNER_VERSION} does not match its expected checksum (expected ${RUNNER_SHA256}, got ${observed}). Refusing to unpack it: this archive's config.sh and svc.sh are executed on this host. The partial download has been deleted."
  fi
  mv "${tarball}.part" "$tarball" || die "could not rename the verified archive ${tarball}.part to ${tarball}; it is left as .part, which no later run reuses."
}


write_host_id() {
  [ -n "$HOST_ID" ] || return 0
  local target="${HOME}/.hstack/host-id" declared="" rc=0
  # ``cat``'s status is read, once: ``[ "$(cat "$target")" != "$HOST_ID" ]``
  # turned an unreadable file into '', reporting a permissions fault as a
  # machine changing its identity (round-16 of hstack#1727).
  if require_regular_file_or_absent "$target" "this machine's host-id file"; then
    declared="$(cat "$target")" || rc=$?
    [ "$rc" -eq 0 ] \
      || die "could not read ${target} (cat exited ${rc}); refusing to decide whether this machine may declare host id '${HOST_ID}' against a file this run cannot read."
    [ "$declared" = "$HOST_ID" ] \
      || die "$target already declares '${declared}' but --host-id said '${HOST_ID}'. A machine may not change identity behind a running duty schedule; delete the file deliberately if that is really the intent."
    note "host id '${HOST_ID}' already declared in ${target}; nothing to write"; return 0
  fi
  if [ "$DRY_RUN" = "1" ]; then
    note "would declare host id '${HOST_ID}' in ${target}"
    return 0
  fi
  mkdir -p "$(dirname "$target")" || die "could not create $(dirname "$target") to declare this host's id."
  printf '%s\n' "$HOST_ID" > "$target" || die "could not write ${target}; this host would not know which duty schedule is its own on the next run."
  note "host id '${HOST_ID}' declared in ${target}"
}

main() {
  note "provisioning $(_host_label) for ${REPO}${DRY_RUN:+}"
  [ "$DRY_RUN" = "0" ] || note "DRY RUN — nothing will be created, registered or started"
  check_disk
  check_required_clis
  check_checksum_tool
  check_power
  # A dry run that creates the pool root has already contradicted the line it
  # just printed. Every later step honours DRY_RUN; this one did not.
  [ "$DRY_RUN" = "1" ] || mkdir -p "$BASE_DIR" || die "could not create the pool root ${BASE_DIR}; nothing was provisioned."
  write_host_id
  ensure_action_archive_cache
  # Counted in the shell, not by a substitution around ``seq`` whose status it
  # discards: a missing or failing ``seq`` yielded an empty list, so the loop
  # registered NOTHING while the line below announced the full count and exited
  # 0 (round-14 review of hstack#1727).
  local i=1
  while [ "$i" -le "$COUNT" ]; do
    register_one "${NAME_PREFIX}-${i}"
    i=$((i + 1))
  done
  provision_finish "${COUNT} runner(s) for ${REPO} under ${BASE_DIR}"
}

main "$@"
