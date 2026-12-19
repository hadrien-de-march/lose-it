#!/bin/bash
# The ENVIRONMENT half of the runner provisioner: what a runner's `.path` and
# `.env` must contain, whether what is on disk still matches, and how it is put
# there.
#
# Split out of ``provision-runner-host-lib.sh`` to keep each file under the
# 400-line cap, along a seam that was already there: nothing here talks to the
# GitHub API or drives `svc.sh`. Sourced, not executed -- it defines functions
# and relies on the caller for ``die``, ``note``, ``RUNNER_PATH``, ``ENV_FILE``,
# ``DRY_RUN``, ``ADOPT_ENV``, ``RESTART_MARKER`` and ``ENV_CHANGED``.


# The env file as it must land on disk: the operator's bytes, with a trailing
# NEWLINE guaranteed.
#
# ``config.sh`` APPENDS the variables it inherits to this same ``.env`` after
# this script has written it. A last line with no terminator therefore has the
# first appended variable concatenated onto its VALUE, and the runner starts
# with a corrupted environment rather than the requested one -- silently, since
# both steps succeeded (review of hstack#1727).
#
# ``[ -n "$(tail -c 1 …)" ]`` is exact rather than clever: command substitution
# strips trailing newlines, so the result is EMPTY when the last byte is a
# newline and non-empty for any other byte. The ``-s`` guard keeps an empty env
# file empty instead of giving it a spurious blank line.
# SNAPSHOTTED, because this function asked the source THREE questions -- ``cat``
# for the bytes, ``-s`` for emptiness, ``tail`` for the last byte -- and a file
# rotated between them answers as two different files. Emit an unterminated
# value, have it become empty a moment later, and the ``-s`` guard returns
# before the newline is added: the bytes are already installed, ``config.sh``
# concatenates its first appended variable onto the last value, and the run
# succeeds (round-28 review of hstack#1727). Same shape as the round-27 stamp
# fix and the same remedy -- read once, then answer every question of the copy.
normalised_env_file() {
  local source="$1" copy="" last="" tail_rc=0 rc=0
  copy="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envsnap.XXXXXX")" || {
    printf 'could not create a temp file in %s to read %s once\n' "${TMPDIR:-/tmp}" "$source" >&2
    return 1
  }
  cat -- "$source" > "$copy" || { rm -f "$copy"; return 1; }
  cat -- "$copy" || { rm -f "$copy"; return 1; }
  if [ -s "$copy" ]; then
    # ``tail``'s own status, because inside ``[ -n "$( … )" ]`` it vanished: a
    # failing ``tail`` produced empty output, which reads as "the file already
    # ends in a newline", and provisioning then succeeded without adding one
    # (agent-review MEDIUM on hstack#1727). A byte this function could not read
    # is not a byte it may guess.
    last="$(tail -c 1 -- "$copy")" || tail_rc=$?
  fi
  rm -f "$copy"
  if [ "$tail_rc" -ne 0 ]; then
    printf 'could not read the last byte of %s (tail exited %s), so it is not known whether a terminating newline is needed\n' \
      "$source" "$tail_rc" >&2
    return 1
  fi
  # Empty snapshot -> ``last`` is still "" -> no spurious blank line, which is
  # what the ``-s`` guard used to say.
  [ -z "$last" ] || printf '\n'
  return "$rc"
}


# Is the environment on disk still the one we were asked for?
#
# NOT an equality comparison, and not a prefix one either. ``config.sh``
# APPENDS the variables it inherits to this same ``.env`` after registration,
# so the file on disk is legitimately LONGER than the source: an equality test
# reports a difference on the very next run, rewrites ``.env``, drops
# everything config.sh added, and restarts the listener onto a different
# environment than the one it was running -- every run, forever (round-11
# review of hstack#1727). A bare prefix comparison was tried next and cannot
# see a REMOVAL: delete the last line of the env file and the file on disk
# still begins with the shortened source, so it read as current and the
# deleted variable stayed in the runner's environment forever (round-12 and
# the final agent-review HIGH on hstack#1727 -- which is why no prefix
# fallback exists any more; an unstamped file is adopted explicitly or
# refused).
#
# So the digest of the NORMALISED source -- what was actually written,
# trailing newline included -- goes next to ``.env``, and THAT is compared. It sees additions, edits and removals alike, and it says nothing
# about the block config.sh appends -- which is exactly the split that was
# wanted. Kept out of ``.env`` itself because that file has a format the runner
# parses and this script does not own it.
ENV_DIGEST_FILE=".hstack-env-digest"
# The mode ``install_env_file`` writes and ``env_file_is_current`` requires. ONE
# constant: tightened on one side only, it rewrites every run or never settles.
ENV_FILE_MODE="600"

# One reader for both digests, and it FAILS rather than returning an empty
# string: an empty digest compares equal to another empty digest, which is how
# two unhashable files were reported identical.
_sha256_of_file() {
  local out=""
  # ``sha256_hex`` from the preflight library, which is sourced before this
  # file: hardcoding ``shasum`` here is what let a host with only ``sha256sum``
  # pass preflight and archive verification and then fail while stamping.
  out="$(sha256_hex < "$1")" || return 1
  [ -n "$out" ] || return 1
  printf '%s\n' "$out"
}

# The sidecar records the digest AND the byte length of what was written, and
# BOTH sides are then checked. Recording the digest alone answered only "is the
# source still what we last wrote" -- it never looked at the target, so making
# ${dir}/.env unreadable, or editing it, while leaving the sidecar intact
# reported the environment current and skipped the rewrite and the restart
# (round-14 review of hstack#1727). The length is what lets the target be
# checked at all: everything past it is the block ``config.sh`` appends, which
# this script neither wrote nor may read as a difference.

env_file_is_current() {
  local source="$1" target="$2" digest_file="$3" recorded="" digest="" size=""
  [ -f "$target" ] || return 1
  if [ -f "$digest_file" ]; then
    # An unreadable sidecar is NOT drift. ``|| return 1`` reported "the
    # environment differs", which a dry run then previews as an ordinary
    # rewrite and an applied run performs -- so a permissions problem on this
    # file was indistinguishable from an edited ``.env``, and the preview
    # exited 0 about an integrity failure (round-15 review of hstack#1727).
    # ``2>/dev/null`` threw away the one thing that separates a permissions
    # problem from a vanished sidecar from an I/O error, leaving the refusal to
    # report a bare exit code (round-4 review of hstack#1727). The cause is
    # captured and quoted, exactly as every other refusal in this file does it.
    local read_rc=0 read_why="" read_err=""
    read_err="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-stamp.XXXXXX")" \
      || die "could not create a temp file in ${TMPDIR:-/tmp} to read ${digest_file}."
    recorded="$(cat "$digest_file" 2>"$read_err")" || read_rc=$?
    read_why="$(tr '\n' ' ' < "$read_err" | sed 's/[[:space:]]*$//')"
    rm -f "$read_err"
    [ "$read_rc" -eq 0 ] \
      || die "could not read the environment stamp ${digest_file} (cat exited ${read_rc}${read_why:+: ${read_why}}); refusing to report a runner environment as current or as drifted on a sidecar this run cannot read."
    # SHAPE first, and before anything is compared. A stamp that cannot be
    # parsed records nothing, so it cannot say the environment drifted either.
    _refuse_malformed_stamp "$digest_file" "$target" "$recorded"
    # ``env_file_stamp`` dies on its own failures, but ``die`` inside a command
    # substitution exits only that SUBSHELL, so a stamp that could not be
    # computed came back as an empty string and simply compared unequal --
    # drift again, for the same reason. Computed first, into a variable, where
    # the failure is this shell's.
    local current=""
    current="$(env_file_stamp "$source")"
    [ -n "$current" ] \
      || die "could not compute the environment stamp for ${source}; refusing to decide whether ${target} is current on a stamp this run could not produce."
    # Both halves, because either alone is answerable without looking at the
    # thing being asked about: the first says the SOURCE has not changed since
    # the last write, the second that the TARGET still carries it.
    [ "$recorded" = "$current" ] || return 1
    digest="${recorded%% *}"
    size="${recorded##* }"
    # Bytes AND mode. A ``.env`` chmod'ed to 644 after a valid provision has the
    # same bytes and the same stamp, so it was reported current forever -- and a
    # re-run, the operator's whole remedy, left a file that can hold tokens
    # readable by every local user (round-26 review of hstack#1727). Reported as
    # DRIFT, not repaired: this function only DECIDES, and the applied run's
    # ``install -m "$ENV_FILE_MODE"`` puts the mode back on the same path that
    # rewrites the bytes. Asked only on the STAMPED branch, which is
    # load-bearing: an unstamped file is not this provisioner's to rewrite
    # whatever its mode is, so asking earlier would route a world-readable one
    # PAST the refusal below.
    env_target_matches_stamp "$target" "$digest" "$size" || return 1
    file_mode_is "$target" "$ENV_FILE_MODE"
    return $?
  fi
  # No stamp recorded: this provisioner has NO record of ever writing
  # ${target}, so nothing in it can be attributed. The extra or differing
  # bytes may be the block config.sh appends, an operator edit, or a line
  # since REMOVED from the source -- and no comparison short of a recorded
  # stamp can tell those apart. The retired prefix rule tried anyway and
  # returned success over a removed variable, leaving it active in the
  # runner's environment forever (agent-review HIGH on hstack#1727). The only
  # two honest outcomes for an unstamped file are an explicit forced rewrite
  # or a refusal that names the file.
  if [ "$ADOPT_ENV" = "1" ]; then
    # The operator said so: report drift, which makes the applied run rewrite
    # ${target} from ${source} and record the stamp it was missing.
    return 1
  fi
  die "${target} exists but no ${digest_file} stamp records this provisioner writing it, so its contents cannot be attributed: they may include the block config.sh appends, an operator edit, or a line since removed from ${source}. It is not this provisioner's to rewrite. Pass --adopt-env to force-rewrite it from ${source} (config.sh re-appends its own block at the next registration), or remove ${target} to provision it fresh."
}


# What the PREVIEW must say about the block ``config.sh`` appended.
#
# For an edited stamped target the boundary between this provisioner's bytes
# and that block cannot be located, so applying the run rewrites ``.env``
# WITHOUT the inherited variables and finishes degraded. ``--dry-run`` said
# only "would copy ... to .../.env" and exited cleanly, so the operator
# previewed an ordinary copy and applied a degradation (agent-review MEDIUM,
# round 46).
#
# The locator is asked AFRESH rather than reading whatever
# ``ENV_SUFFIX_LOST_REASON`` some earlier call left behind: that global is
# overwritten by every later ask, so a preview reading it could report a
# boundary a different target lost.
#
# Reached only from the ``DRY_RUN`` branch below, so it says this once and
# never marks the run degraded -- a preview changes nothing, so there is
# nothing degraded to report yet, only something that WOULD be.
#
# It lives in this carrier rather than beside ``_quiet_env_appended_suffix``
# because the suffix carrier is at its 400-line cap and this is the preview's
# half of the question, next to the preview that asks it.
_warn_preview_env_suffix_loss() {
  local dir="$1" probe="" rc=0
  probe="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envprev.XXXXXX")" \
    || die "could not create a temp file in ${TMPDIR:-/tmp} to preview the block config.sh appended to ${dir}/.env."
  _quiet_env_appended_suffix "${dir}/.env" "${dir}/${ENV_DIGEST_FILE}" "$probe" || rc=$?
  rm -f "$probe"
  [ "$rc" -eq 2 ] || return 0
  warn "$ENV_SUFFIX_LOST_REASON"
  warn "this is a PREVIEW and nothing has been changed, but applying it would rewrite ${dir}/.env without that block and finish DEGRADED (exit ${PROVISION_EXIT_DEGRADED})."
}


# What an APPLIED run would do to this runner's environment files.
#
# A dry run COMPARES and reports; it just does not write. Returning early before
# the comparison made the preview useless exactly where it matters -- it could
# not tell an operator whether the repair they are previewing is needed at all,
# which is the question a dry run is for.
#
# Its own function so ``write_runner_environment`` stays under the fleet's
# 30-executable-line cap, along the seam that was already there: nothing here
# writes anything (round-11 review of hstack#1727).
report_environment_preview() {
  local dir="$1" path_changed="$2" env_changed="$3"
  if [ "$path_changed" -eq 0 ] && [ "$env_changed" -eq 0 ]; then
    note "  environment on disk is already correct; a real run would change nothing"
    return 0
  fi
  # Each line names a file the applied run actually writes, from the SAME flag
  # that decides the write. Announcing ``.path`` whenever anything differed
  # described a write that a run changing only ``.env`` does not perform
  # (round-23 review of hstack#1727).
  [ "$path_changed" -eq 0 ] || note "  would write ${dir}/.path (login-shell PATH, ${#RUNNER_PATH} chars)"
  [ "$env_changed" -eq 0 ] || note "  would copy ${ENV_FILE} to ${dir}/.env (mode 600, contents never logged)"
  [ "$env_changed" -eq 0 ] || _warn_preview_env_suffix_loss "$dir"
  note "  the environment on disk DIFFERS, so a real run would restart the listener onto it"
  return "$ENV_CHANGED"
}


# The writing half. Split from ``write_runner_environment``, which reached 33
# executable lines against the fleet's 30-line cap once the symlink refusals
# were added, along the seam it already had: everything above it DECIDES and
# nothing here does (round-14 review of hstack#1727).
_write_environment_files() {
  local dir="$1" path_changed="$2" env_changed="$3"
  # Each file is written only when THAT file differs, because the dry run
  # promises exactly this: a preview reporting "a real run would change
  # nothing" was followed by an applied run that rewrote ``.path`` regardless,
  # so an already-correct but unwritable ``.path`` previewed clean and then
  # failed (round-23 review of hstack#1727). Owning every byte of a file is a
  # reason to overwrite it when it is WRONG, not a reason to touch it when it
  # is right.
  if [ "$path_changed" -eq 1 ]; then
    printf '%s' "$RUNNER_PATH" > "${dir}/.path" \
      || die "could not write ${dir}/.path, so this runner's PATH is not the one it was told to have."
  fi
  # Only when the ENV file itself changed. Writing it whenever anything changed
  # discards the block ``config.sh`` appends to it -- so a run that merely
  # refreshed ``.path`` would still strip the runner of its inherited variables
  # (round-11 review of hstack#1727).
  [ "$env_changed" -eq 1 ] || return 0
  install_env_file "$ENV_FILE" "${dir}/.env" "${dir}/${ENV_DIGEST_FILE}"
}

# Every file this provisioner writes into a runner directory, refused when it is
# anything other than a regular file or absent.
#
# Called from BOTH modes so the preview refuses what the applied run refuses
# (agent-review MEDIUM on hstack#1727). These asked ``[ -L ]`` alone, a NARROWER
# question than the writes need: ``> "${dir}/.path"`` on a FIFO does not fail,
# it BLOCKS forever. The link-only guard is deleted rather than left beside this
# one, so no later site can reach for it (round-19 review). Absent is the
# ordinary case and returns 1, which is why each call ends in ``|| :``.
_refuse_non_regular_environment_files() {
  local dir="$1"
  require_regular_file_or_absent "${dir}/.path" "this runner's PATH file" || :
  require_regular_file_or_absent "${dir}/.env" "the runner environment file" || :
  require_regular_file_or_absent "${dir}/${RESTART_MARKER}" "the pending-restart marker" || :
  [ -z "$ENV_FILE" ] \
    || require_regular_file_or_absent "${dir}/${ENV_DIGEST_FILE}" "the environment digest sidecar" || :
}

write_runner_environment() {
  local dir="$1" cleared="${2:-0}" previous="" changed=0 path_changed=0 env_changed=0 path_rc=0
  # FIRST, before anything below READS one of these paths. Sitting after the
  # comparisons made it a guard in name only: ``cat`` on ``.path`` and on the
  # digest sidecar had already followed whatever link was there, and a
  # malformed-stamp refusal QUOTES what it read -- so a sidecar aimed at a
  # credentials file printed it into the provisioning log (round-20 review).
  # A guard placed after the use it protects is not early enough to be one.
  _refuse_non_regular_environment_files "$dir"
  # Every caller captures this function's status with an OR-list, so ``set -e``
  # never fires inside it and a failed read here was simply an empty string --
  # an ordinary difference, overwritten, with the run still exiting 0. A
  # ``.path`` this user cannot read is not a ``.path`` that differs
  # (round-14 review of hstack#1727).
  if [ -f "${dir}/.path" ]; then
    previous="$(cat "${dir}/.path")" || path_rc=$?
    [ "$path_rc" -eq 0 ] \
      || die "could not read ${dir}/.path (cat exited ${path_rc}); refusing to overwrite a runner PATH this run cannot even compare against."
  fi
  [ "$previous" = "$RUNNER_PATH" ] || path_changed=1
  # The SAME predicate the PATH check asks, so the environment that check
  # judged is the environment this function writes (r35 HIGH).
  if env_rewrite_is_planned "$dir" "$cleared"; then
    env_changed=1
  fi
  # ONE derived answer, from the two per-file flags, so "anything differs" --
  # which decides the restart marker and this function's status -- can never
  # disagree with the per-file flags that decide the writes themselves.
  if [ "$path_changed" -eq 1 ] || [ "$env_changed" -eq 1 ]; then
    changed=1
  fi
  if [ "$DRY_RUN" = "1" ]; then
    report_environment_preview "$dir" "$path_changed" "$env_changed"
    return $?
  fi
  if [ "$changed" -eq 1 ]; then
    # Marked BEFORE the write, so a process killed between the two is
    # remembered as needing a restart rather than forgotten as done.
    : > "${dir}/${RESTART_MARKER}" \
      || die "could not record a pending restart in ${dir}/${RESTART_MARKER}; refusing to rewrite an environment whose restart could then be forgotten."
  fi
  _write_environment_files "$dir" "$path_changed" "$env_changed"
  # No stamp is recorded HERE any more, and its absence IS the round-27 fix;
  # ``install_env_file`` stamps the bytes it stages, and says why there.
  [ "$changed" -eq 0 ] || return "$ENV_CHANGED"
  return 0
}

# What the environment SOURCE is -- the --env-file, plus the consumer checkout
# the managed-drift guard attests (hstack#2065) -- lives in its own carrier;
# this file only ever consumes the ENV_FILE it settles on.
# shellcheck source=./provision-runner-consumer-lib.sh
. "$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/provision-runner-consumer-lib.sh" || {
  printf '\nprovision-runner: cannot source provision-runner-consumer-lib.sh, the half that decides which environment a runner is given. Restore it with a sync; refusing to provision a runner whose environment source is unknown.\n' >&2
  exit 2
}

# Kept here, not beside _compose_env_file in provision-runner-env-suffix-lib.sh,
# which is at the 400-line file cap; every provision-runner library is sourced
# before any of them runs.
# The planned file $3: the source prefix $1, then the kept suffix $2 with every
# key the source sets dropped. 1 on any failure (the caller cleans up). Split out
# of _compose_env_file.
_compose_env_write() {
  local prefix_out="$1" kept="$2" planned_out="$3"
  _drop_keys_the_source_sets "$prefix_out" "$kept" || return 1
  cat -- "$prefix_out" > "$planned_out" || return 1
  cat -- "$kept" >> "$planned_out" || return 1
}

# Kept here, not beside service_start_reports_started in provision-runner-service-lib.sh,
# which is at the 400-line file cap; every provision-runner library is sourced
# before any of them runs.
# 0 when the captured start output names a live listener PID (SERVICE_START_PID
# is set), 1 otherwise. Split out of service_start_reports_started.
_service_start_confirmed() {
  case "$SERVICE_START_OUT" in
    *"Started:"*) ;;
    # Exit 0 and no Started: the launchd job loaded and its process is not there.
    *) return 1 ;;
  esac
  # ``Started:`` alone is the job being LOADED, not the listener running.
  # ``svc.sh start`` ends by calling ``status``, which prints the launchctl row
  # under that heading -- and a listener that exited the instant it came up
  # leaves a row whose PID column is ``-``. Accepting the heading therefore
  # cleared the restart marker and reported a healthy provision over a runner
  # that is offline (round-13 review of hstack#1727).
  SERVICE_START_PID="$(service_start_pid "$SERVICE_START_OUT")"
  case "$SERVICE_START_PID" in
    ""|*[!0-9]*) return 1 ;;
  esac
  return 0
}
