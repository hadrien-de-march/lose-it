#!/usr/bin/env bash
# provision-runner-host-lib.sh -- the runner model for provision-runner-host.sh.
#
# SOURCED, never executed. It has no shebang behaviour of its own: the line
# above is there for editors and shellcheck, and this file does nothing if run.
#
# It is deliberately not standalone. It reads the globals its caller established
# -- REPO, RUNNER_PATH, DRY_RUN, BASE_DIR, LABELS, ENV_FILE, RUNNER_VERSION,
# RUNNER_STATE_ERR_FILE -- and calls the caller's ``die`` and ``note``. That
# coupling is stated here rather than discovered: the split exists to keep two
# readable files under the fleet's 400-line cap, not to create a general-purpose
# library, and pretending otherwise would invite a second caller that does not
# set what this needs. The seam it sits on is described where it is sourced.

# refuse_mac_pool_labels: no macOS registration carries a pool-* label (DECIDED on hstack#4715, comment 7259435607).
# shellcheck source=./runner-mac-label-guard-lib.sh
. "$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/runner-mac-label-guard-lib.sh" \
  || die "cannot source runner-mac-label-guard-lib.sh beside provision-runner-host-lib.sh. Restore it with a sync; refusing to register a Mac runner whose labels cannot be checked."

# Write the two files that decide what a job can actually do. ``.path`` is the
# whole point of this script; ``.env`` carries locale, DOCKER_HOST and reviewer
# tokens and is copied verbatim at mode 600 so its contents never reach a log.
#
# Returns 0 when the environment on disk already matched and ``ENV_CHANGED``
# (10) when it did not. A listener reads these files when it STARTS, so
# rewriting them under a running one repairs nothing until it restarts.
#
# ``.env`` is compared as well as ``.path``: an env-file whose CONTENTS changed
# while the PATH did not would otherwise be copied and then reported as needing
# no restart, leaving the listener on the old DOCKER_HOST or reviewer token.
# ``cmp`` on the source rather than a digest, so nothing about a secrets file is
# computed, stored or logged.
#
# Every failure inside DIES here rather than returning non-zero: callers must
# test this function's status to read the changed/unchanged answer, and testing
# a function's status suspends ``set -e`` for its whole body, so a failing
# ``install`` would be skipped over and a runner brought online without the
# environment it was asked for. A status meaning "changed" cannot also mean
# "broken".
ENV_CHANGED=10

# Written when the environment changes, removed only once the listener has
# actually restarted onto it.
#
# Without it the "does this need a restart?" question was answered by comparing
# the files -- which the write had just made current. So a run that rewrote a
# stale PATH and was then REFUSED its restart (the runner went busy, or the API
# went unknown) left the files right and the listener wrong, and every later run
# compared the now-correct files and said "nothing to restart". The listener
# stayed on its old PATH permanently, and the script said so was fine each time.
# A pending repair is state, and state has to be recorded somewhere that
# survives the process that noticed it.
RESTART_MARKER=".hstack-restart-pending"

restart_is_pending() {
  [ -f "${1}/${RESTART_MARKER}" ]
}


# The sibling libraries sourced before this one (service: ``svc.sh``; env:
# ``.path``/``.env``; api; preflight) keep every carrier under the 400-line cap
# along seams that were already there; this file is the lifecycle calling them.

# A runner is PROVISIONED when ``config.sh`` has written its ``.runner`` file,
# not when its directory exists.
#
# The distinction is the difference between a script that can finish what it
# started and one that cannot. A first run that dies after ``mkdir -p`` -- an
# empty token, a failed config.sh, a failed svc.sh -- leaves a directory behind,
# and treating that as "already provisioned" strands the host forever. The
# config.sh failure message even promises the opposite ("left in place so a
# re-run can complete it"), which was a lie until this check existed.
# One field out of ``.runner``, without a JSON parser.
#
# The file is written by ``config.sh`` and carries a UTF-8 BOM (measured on this
# pool), so it is matched on the KEY rather than parsed from the first byte. The
# ``tr`` splits compact JSON onto separate lines so one key per line can be
# matched whether or not the writer pretty-printed it.
runner_field() {
  local file="$1" key="$2"
  LC_ALL=C tr -d '\r' < "$file" | tr ',' '\n' \
    | sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" \
    | head -1
}

# This machine's short name, or a refusal to pretend it has one.
#
# The old form threw away both the failure and its cause and printed a generic
# identity as ordinary output, so a multi-host provisioning log could not say
# WHICH machine had the problem or why (round-14 review of hstack#1727). Not
# fatal -- the run is still correct without a name -- but it is a warning
# carrying the cause, not a fabricated hostname.
_host_label() {
  local name rc=0
  name="$(hostname -s 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ] || [ -z "$name" ]; then
    note "WARNING: could not read this machine's short hostname (hostname -s exited ${rc}${name:+: ${name}}); the lines below say 'an unnamed host' rather than inventing one."
    printf 'an unnamed host'
    return 0
  fi
  printf '%s' "$name"
}


is_configured() {
  local dir="$1" name="$2" agent="" url=""
  # ``-f`` is FALSE for a dangling link, so a linked ``.runner`` read as "no
  # runner here" and ``config.sh`` saved settings THROUGH it, outside --base-dir.
  # Written by a CHILD, so round 20's write-enumeration could not see it (r21).
  require_regular_file_or_absent "${dir}/.runner" "this runner's configuration file" || return 1
  # WHOSE runner, not merely that one is here. A ``.runner`` file was taken as
  # proof that this directory belongs to the requested name on the requested
  # repository, and it proves neither: a directory configured for another name,
  # or for another repo entirely, read as "already provisioned" and went down
  # the refresh path -- which restarts somebody else's listener, and on the
  # re-registration branch runs ``config.sh remove --local`` inside it (round-12
  # review of hstack#1727).
  agent="$(runner_field "${dir}/.runner" agentName)"
  url="$(runner_field "${dir}/.runner" gitHubUrl)"
  # An identity that cannot be READ is not proof of ownership. Treating an
  # empty field as a match meant a ``.runner`` this parser cannot understand --
  # a corrupt file, a truncated write, a future format -- passed BOTH checks
  # and was declared ours, after which the re-registration branch runs
  # ``config.sh remove --local`` inside a directory whose owner was never
  # established (round-13 review of hstack#1727). Every ``.runner`` the runner
  # itself writes carries both fields; all 20 on the fleet host do, verified
  # before this was made fatal. So an absent one means unreadable, not old.
  { [ -n "$agent" ] && [ -n "$url" ]; } \
    || die "${dir}/.runner exists but its identity could not be read (agentName='${agent}', gitHubUrl='${url}'). Refusing to treat it as this run's runner: acting on it would restart, or de-register, a runner whose owner is unknown. Inspect that file, or move the directory aside."
  [ "$agent" = "$name" ] \
    || die "${dir}/.runner says this directory is configured for runner '${agent}', not '${name}'. Refusing to touch it: refreshing it would restart a listener this run was not asked about, and re-registering would remove its configuration. Point --base-dir or --name-prefix at the right place, or move that directory aside."
  # The HOST is part of the identity. A suffix match on ``/owner/name`` accepts
  # the same repository path on ANY server, so a runner registered against
  # ``https://ghe.example/acme/widgets`` passed ownership validation for
  # ``--repo acme/widgets`` on github.com -- and if github.com then reports that
  # name unregistered, the re-registration path runs ``config.sh remove --local``
  # against the OTHER server's configuration (round-14 review of hstack#1727).
  #
  # Parameterised rather than baked in: ``--github-host`` (default
  # ``github.com``) so this same script serves a GitHub Enterprise host without
  # a fork, which is the fleet rule for anything host-shaped.
  case "$url" in
    "https://${GITHUB_HOST}/${REPO}"|"http://${GITHUB_HOST}/${REPO}") ;;
    *)
      die "${dir}/.runner says this directory is registered against ${url}, but this run targets ${REPO} on ${GITHUB_HOST}. Refusing to touch it: the owner/name matching is not enough, because the same path exists on every server, and acting on it would restart -- or de-register -- another host's runner. Point --base-dir, --repo or --github-host at the right place, or move that directory aside."
      ;;
  esac
  return 0
}

# The already-provisioned path: verify the runner is safe to touch, refresh its
# environment, and restart it only if that environment actually changed.
# A local ``.runner`` with no runner of that name on the server.
#
# GitHub PRUNES registrations, and this is not hypothetical: the Air kept four
# runner directories on disk whose registrations had been reaped, and the plan
# this script serves re-registers exactly those. Reporting "already provisioned"
# here is a lie that strands the host forever -- the file says provisioned, the
# server has never heard of it, and no job will ever arrive.
#
# Its own function so ``refresh_existing`` stays under the 30-executable-line
# cap; the seam is the state, which is what that ``case`` dispatches on anyway
# (round-11 review of hstack#1727).
# Re-registering DELETES .env below, so it must be rebuildable first. With no
# --env-file nothing rebuilds it, and a setting kept only there was lost; an
# unstamped one cannot be attributed (agent-review HIGH on hstack#1727). Both
# are refused while the file is intact, and the preview asks the same.
_refuse_unrebuildable_environment() {
  local name="$1" dir="$2"
  [ -f "${dir}/.env" ] || return 0
  [ -n "$ENV_FILE" ] \
    || die "runner '${name}' must be re-registered, which replaces ${dir}/.env, but no --env-file was given to rebuild it: anything kept only in that file would be lost. Pass --env-file with the environment this runner should have, or move ${dir}/.env aside deliberately, then re-run."
  # By IDENTITY, not name: a source that is this .env, or links to it, is
  # deleted below before the copy that needs it (agent-review HIGH on hstack#1727).
  if [ "$ENV_FILE" -ef "${dir}/.env" ] || [ "$ENV_FILE" -ef "${dir}/${ENV_DIGEST_FILE}" ]; then
    die "--env-file ${ENV_FILE} is the environment file of runner '${name}' itself (${dir}/.env, compared by device and inode): re-registration deletes that file before it copies the source, which would destroy the only copy. Copy it elsewhere, pass the copy, then re-run."
  fi
  env_file_is_current "$ENV_FILE" "${dir}/.env" "${dir}/${ENV_DIGEST_FILE}" || :
}

reregister_pruned_runner() {
  local name="$1" dir="$2" env_rc=0
  note "re-registering: ${name} (${dir} has a .runner file but ${REPO} has no runner by that name)"
  _refuse_unrebuildable_environment "$name" "$dir"
  if [ "$DRY_RUN" = "1" ]; then
    note "  would clear the stale local configuration and re-register it against ${REPO}"
    write_runner_environment "$dir" 1 || env_rc=$?
    return 0
  fi
  # The stale ``.runner`` must GO first: with it present, config.sh 2.336.0
  # refuses before any network call ("Cannot configure the runner because it
  # is already configured"), so a re-register skipping this never worked.
  # ``remove --local`` clears the local files WITHOUT contacting the server,
  # which has already pruned the registration. Bounded by RUNNER_CONFIG_TIMEOUT
  # in the bounded library, which also says why its stdout goes to stderr.
  config_sh_remove_local "$dir" \
    || die "runner '${name}' has a stale ${dir}/.runner that ${REPO} no longer knows, and './config.sh remove --local' could not clear it (exit $?; 124 is the RUNNER_CONFIG_TIMEOUT deadline). config.sh refuses to configure while that file exists, so the re-registration cannot proceed; remove it by hand and re-run."
  note "  cleared the stale local configuration"
  # config.sh's APPEND-ONLY block goes with the registration it belonged to:
  # left in place, config.sh sees each key present at re-registration and keeps
  # the stale value (agent-review HIGH on hstack#1727). Safe only here, after
  # the check at the top: the server pruned it and ``remove --local`` discarded
  # the rest. The digest goes too, so the target reads as absent.
  rm -f "${dir}/.env" "${dir}/${ENV_DIGEST_FILE}" \
    || die "could not clear the stale environment of runner '${name}' at ${dir}/.env; re-registering over it would leave config.sh's append-only block naming values this host no longer has."
  write_runner_environment "$dir" || env_rc=$?
  configure_and_start "$name" "$dir"
}

# A registered runner whose listener is not running: refresh its environment and
# start its service. Split out of refresh_existing.
_refresh_offline_runner() {
  local name="$1" dir="$2" env_rc=0
  note "registered but OFFLINE: ${name} (its listener is not running)"
  write_runner_environment "$dir" || env_rc=$?
  # SAID, not merely skipped. Starting the listener is the whole repair on
  # this path, and a dry run that omits it prints "a real run would change
  # nothing" whenever .path already matches -- which is exactly backwards
  # for a runner that is offline (round-11 review of hstack#1727).
  if [ "$DRY_RUN" = "1" ]; then
    note "  would start its service, which is the repair this state needs -- regardless of whether its environment files change"
  else
    ensure_service_running "$name" "$dir"
  fi
}

refresh_existing() {
  local name="$1" dir="$2" state cleared=0
  state="$(runner_state "$name")"
  case "$state" in
    busy) die "runner '${name}' is BUSY. It is serving somebody's job right now, and stopping it would record that job as a failure on a pull request head. Re-run when it is idle." ;;
    unknown) die "could not establish whether runner '${name}' is busy -- the GitHub API call failed. gh said: $(runner_state_why). Refusing to touch a runner whose state is unknown, because the wrong guess costs somebody a red check on a pull request. Fix gh authentication for ${REPO} and re-run." ;;
  esac
  # After the state: a pruned runner's .env is rebuilt, not kept (r49 HIGH).
  [ "$state" != "unregistered" ] || cleared=1
  _refuse_clis_missing_under_env "$name" "$dir" "$cleared"
  case "$state" in
    unregistered)
      reregister_pruned_runner "$name" "$dir"
      return 0
      ;;
    offline)
      _refresh_offline_runner "$name" "$dir"
      return 0
      ;;
  esac
  refresh_provisioned_runner "$name" "$dir" "$state"
}


# The runner is registered, idle and online: only its FILES may be stale.
#
# Split out for the line cap, on the same seam as the other branches: this is
# one state of the ``case`` above, written after it because it is the fallthrough
# (round-11 review of hstack#1727).
refresh_provisioned_runner() {
  local name="$1" dir="$2" state="$3" env_rc=0
  note "already provisioned: ${name} (${state})"
  write_runner_environment "$dir" || env_rc=$?
  if [ "$env_rc" -eq 0 ] && ! restart_is_pending "$dir"; then
    note "  environment already correct; nothing to restart"
    return 0
  fi
  if [ "$env_rc" -eq 0 ]; then
    note "  the environment on disk is correct but a previous run could not restart the listener onto it; that restart is still pending"
  elif [ "$DRY_RUN" = "1" ]; then
    note "  the environment on disk is stale and WOULD be rewritten"
  else
    note "  the environment on disk was stale and has been rewritten"
  fi
  [ "$DRY_RUN" = "1" ] || restart_runner_service "$name" "$dir"
}

# The configure-and-start half, run only for a directory that is not yet
# configured -- whether it was just created or left behind by a failed run.
#
# ``fetch_registration_token`` lives in the API library, whose comment says why
# xtrace is suppressed for ``token``'s whole life (round-16 review, hstack#1727).
configure_and_start() {
  local name="$1" dir="$2" token err_file trace
  err_file="$(mktemp "${TMPDIR:-/tmp}/hstack-token-err.XXXXXX")" || die "could not create a temp file in ${TMPDIR:-/tmp} to capture the registration-token request's stderr. Refusing to ask for a token whose failure could not be reported."
  # Off BEFORE the substitution that lands the token in THIS shell: however
  # carefully the callee guards its own copy, ``set -x`` prints
  # ``+ token=<the token>`` for the assignment performed here. Restored below.
  trace="$(_trace_state)"
  set +x
  if ! token="$(fetch_registration_token "$err_file")"; then
    # ``|| true``: this runs on the failure path, and a command substitution
    # that exits non-zero under ``set -e`` would kill the script BEFORE it could
    # print why the token could not be obtained -- losing the diagnostic to a
    # failure in the code that exists to report it.
    local why="" why_rc=0 why_err=""
    # ``cat``'s OWN stderr is kept: "exited 1" does not distinguish a file that
    # vanished from one this user cannot read, and those need different fixes.
    # Two reads rather than one clever one: the first takes the diagnostic, the
    # second the content, and neither can be mistaken for the other.
    why_err="$(cat "$err_file" 2>&1 >/dev/null)" || true
    why="$(cat "$err_file" 2>/dev/null)" || why_rc=$?
    [ "$why_rc" -eq 0 ] || why="the captured stderr at ${err_file} could not be read (cat exited ${why_rc}${why_err:+: ${why_err}}), so gh's own message is lost"
    rm -f "$err_file"
    die "could not obtain a registration token for ${REPO}. gh said: ${why:-<no stderr>}"
  fi
  rm -f "$err_file"
  # Re-asked AFTER the token, and the placement is the whole point: this used to
  # run before the request, which is itself a network round trip of tens of
  # seconds, so an idle runner could accept a job inside THAT window and
  # ``--replace`` would record it as a failure on somebody's PR (round-29 review
  # of hstack#1727). Nothing slow now sits between the question and its use. The
  # residual -- ``config.sh`` is next, and a job can still arrive -- is stated
  # rather than hidden, as ``restart_runner_service`` does for the same problem.
  name_is_free_to_claim "$name"
  # Bounded, token-in-environment and stdout-to-stderr: each is explained where
  # it is done, in ``_config_sh_configure`` in the bounded library (hstack#1894).
  config_sh_configure "$dir" "$name" \
    || die "config.sh failed for ${name} (its own output is above); ${dir} is left in place and a re-run will resume from here (a directory without a .runner file is treated as unconfigured, not as done). The token is handed to config.sh through ACTIONS_RUNNER_INPUT_TOKEN rather than on its command line, so a runner distribution too old to read that variable reports 'Invalid configuration provided for token' above."
  # shellcheck disable=SC2034 # read by _config_sh_configure, in the bounded library
  token=""
  unset token
  _restore_trace "$trace"
  # NOT an unconditional install: ``config.sh remove --local`` leaves the
  # installed SERVICE behind, so on the re-registration path installing again
  # fails and abandons a just-registered runner, offline and half-provisioned.
  # ``ensure_service_running`` starts what is there, installs only if that
  # fails, and clears the restart marker once the listener is up.
  ensure_service_running "$name" "$dir"
}

# The distribution half of first-time provisioning, split out of
# ``register_one`` for the fleet's 30-executable-line cap (agent-review MEDIUM
# on hstack#1727). Its GUARDS run in BOTH modes and only the extraction is
# gated on DRY_RUN: the preview used to return before any of this, so a
# symlinked extraction marker passed preview while the applied run refused it
# (same review, second MEDIUM). The completion marker is written only AFTER tar
# returns and carries the version, because ``config.sh`` present is not proof
# the archive finished unpacking.
ensure_runner_distribution() {
  local dir="$1" tarball="$2" extracted="$3"
  # ``-f`` FOLLOWS a symlink, so a linked marker read as "already extracted" and
  # ran whatever ``config.sh`` sat there; ``[ -L ]`` beside it caught only the
  # link, and a FIFO is neither, so it passed BOTH and ``: >`` blocked (r18-20).
  if require_regular_file_or_absent "$extracted" "the extraction marker"; then
    return 0
  fi
  # Verifies a cached archive and refuses symlinked download targets in both modes.
  download_runner_tarball "$tarball"
  [ "$DRY_RUN" != "1" ] || return 0
  mkdir -p "$dir"
  tar xzf "$tarball" -C "$dir" \
    || die "could not unpack ${tarball} into ${dir}. The directory is left as-is; the next run re-extracts it because no completion marker was written."
  : > "$extracted" \
    || die "unpacked ${tarball} but could not record completion in ${extracted}; refusing to continue, because the next run would not know the distribution is complete."
}

register_one() {
  local name="$1" dir="${BASE_DIR}/${1}" env_rc=0
  refuse_symlinked_runner_dir "$name" "$dir"
  # BEFORE any lifecycle step: config.sh writes the environment even on
  # `remove --local`, so a linked or FIFO .path was followed, or blocked on,
  # before the writer's own guard ran (agent-review HIGH on hstack#1727).
  _refuse_non_regular_environment_files "$dir"
  if is_configured "$dir" "$name"; then
    refresh_existing "$name" "$dir"
    return 0
  fi
  _refuse_clis_missing_under_env "$name" "$dir" 0
  if [ -d "$dir" ]; then
    note "resuming: ${name} (directory exists but was never configured)"
  else
    note "registering: ${name} (labels: ${LABELS:-<defaults only>})"
  fi
  name_is_free_to_claim "$name"
  # Before either mode branches: ``mkdir -p`` was the first thing establishing
  # this is a directory and the dry run never runs it, so a preview over a
  # regular file or FIFO reported success (round-29 review of hstack#1727).
  require_directory_or_absent "$dir" "the runner directory"
  ensure_runner_distribution "$dir" "${BASE_DIR}/actions-runner-osx-arm64-${RUNNER_VERSION}.tar.gz" \
    "${dir}/.hstack-extracted-${RUNNER_VERSION}"
  if [ "$DRY_RUN" = "1" ]; then
    note "  would create ${dir}, configure it against ${REPO}, and install its service"
    write_runner_environment "$dir" || env_rc=$?
    return 0
  fi
  write_runner_environment "$dir" || env_rc=$?
  configure_and_start "$name" "$dir"
}
