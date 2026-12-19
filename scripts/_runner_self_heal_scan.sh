#!/usr/bin/env bash
# Sourceable helper for ``install-runner-self-heal-launchd.sh``:
# enumerating every runner-self-heal job on this host
# (installed plists and loaded launchd jobs), reporting the other ones, and
# the install-time refusals beside them.
# Split out of the installer to keep every file under the fleet size caps;
# behaviour is unchanged.
#
# Sourced (not exec'd) by the installer after it has set LABEL, PLIST_PATH and
# the rest of its configuration, which these functions read at call time.

# shellcheck shell=bash

# Every installed healer plist, ours included, one per line as
# ``<label><TAB><path>`` — identified by the Label INSIDE the file, never by its
# filename.
#
# The Label is EMITTED, not just used to filter, because every consumer has to
# answer "is this one ours?" and a path cannot answer it: a plist sitting at our
# own canonical filename may declare a DIFFERENT healer Label, and exempting it
# by path let it through the one-healer guard to be overwritten (hstack#1508
# review round 13). Callers read the same pair this function verified.
#
# A filename glob assumed the two always agree. They need not: a dormant healer
# plist renamed to `custom.plist` still declares our Label, so the glob missed it,
# install succeeded, and the next login loaded both healers (hstack#1508 review
# round 11). Reading the Label is the same mechanism the pre-existing-plist check
# already used, applied one level earlier.
#
# Returns NON-ZERO when any plist in the directory could not be read. That is not
# pedantry: an unreadable file may declare our Label, so "is another healer
# installed?" becomes unanswerable and the install guard must refuse rather than
# proceed on a partial list.
_healer_plists() {
  local dir="${HOME}/Library/LaunchAgents" f label err unreadable=0
  [[ -d "${dir}" ]] || return 0
  for f in "${dir}"/*.plist; do
    [[ -f "${f}" ]] || continue
    err="$(mktemp)"
    if ! label="$(plutil -extract Label raw -o - "${f}" 2>"${err}")"; then
      # Keep plutil's reason: "cannot read" with no cause leaves an operator
      # guessing between a permission problem and a corrupt file.
      echo "WARNING: cannot read the launchd Label from ${f} ($(tr '\n' ' ' <"${err}")), so whether it is a runner-self-heal job is UNKNOWN" >&2
      rm -f "${err}"
      unreadable=1
      continue
    fi
    rm -f "${err}"
    case "${label}" in
      com.hstack.runner-self-heal|com.hstack.runner-self-heal.*)
        printf '%s\t%s\n' "${label}" "${f}"
        ;;
    esac
  done
  return "${unreadable}"
}

# The pool root a healer plist watches. Every version of this installer has
# written HSTACK_RUNNERS_ROOT, including the ones that predate pool-scoped labels,
# so this reads jobs installed before this change too. Returns non-zero (and says
# why) when the plist cannot be read, rather than pretending it watches nothing.
_healer_plist_root() {
  local err root
  err="$(mktemp)"
  if ! root="$(plutil -extract EnvironmentVariables.HSTACK_RUNNERS_ROOT raw -o - "$1" 2>"${err}")"; then
    echo "WARNING: cannot read the pool root from $1 ($(tr '\n' ' ' <"${err}")); it is NOT being compared against this install" >&2
    rm -f "${err}"
    return 1
  fi
  rm -f "${err}"
  printf '%s' "${root}"
}

# Name every OTHER healer job on this host. A job under the historical fixed label
# is otherwise invisible to a pool-scoped `status`/`uninstall`, so an operator
# could remove "the" healer and leave a second one running (hstack#1508 review
# MEDIUM).
# The Labels the disk scan read, published by the installed-plist pass for the
# loaded-job pass that follows it. A pass that PRINTS notes cannot also return
# them on stdout.
_HEALER_PLIST_LABELS=""

# How many healer plists the disk scan read, ours included — published by pass 1
# for the caller's one-healer-per-host check, exactly as _HEALER_LOADED_COUNT is
# published by pass 2. Meaningful only for the plists that scan could read; the
# scan's own failure is reported separately by ${plist_scan_rc}.
_HEALER_PLIST_COUNT=0

# Pass 1: every OTHER healer plist on disk. Returns 1 when one of them cannot say
# which pool it heals.
_report_installed_healers() {
  local plist_scan="$1" other other_label other_root degraded=0
  _HEALER_PLIST_LABELS=""
  _HEALER_PLIST_COUNT=0
  while IFS=$'\t' read -r other_label other; do
    [[ -n "${other}" ]] || continue
    _HEALER_PLIST_LABELS+="${other_label}"$'\n'
    _HEALER_PLIST_COUNT=$((_HEALER_PLIST_COUNT + 1))
    # Ours is the canonical path declaring OUR Label — BOTH, not either. A path
    # test alone reported nothing about a plist at ${PLIST_PATH} that declares a
    # different healer Label, which is precisely the file the install guard was
    # also letting through (hstack#1508 review round 13).
    # shellcheck disable=SC2153  # LABEL is set by the installer that sources this file
    if [[ "${other}" == "${PLIST_PATH}" && "${other_label}" == "${LABEL}" ]]; then
      continue
    fi
    if other_root="$(_healer_plist_root "${other}")"; then
      echo "note: another runner-self-heal job (${other_label}) is installed at ${other} (pool root: ${other_root}); this command did not touch it"
    else
      echo "note: another runner-self-heal job (${other_label}) is installed at ${other} (pool root unreadable); this command did not touch it"
      # A healer whose pool cannot be read is not a note to exit 0 on: which
      # pool it heals is exactly what an operator needs before deciding whether
      # it collides with this one (hstack#1508 review round 13 MEDIUM).
      degraded=1
    fi
  done <<<"${plist_scan}"
  return "${degraded}"
}

# How many healer labels launchd has loaded, ours included — published by pass 2
# for the caller's one-healer-per-host check. Meaningful ONLY after that pass
# returned 0 or 1; on rc 2 the enumeration failed and the count means nothing.
_HEALER_LOADED_COUNT=0

# Pass 2: every OTHER healer launchd is RUNNING. Plists alone are not the whole
# picture — a launchd job outlives the file it was loaded from, so `status` could
# report OUR label not loaded while an orphaned healer was still relaunching
# runners, and say nothing about it (hstack#1508 review round 10).
#
# BACKED loaded healers are reported too, not just orphans. Whether a plist
# happens to describe a second RUNNING healer changes nothing about the hazard:
# two loaded healers race each other's relaunches over this host either way. The
# pass reported only the unbacked ones, so a second healer with a readable plist
# fell straight through and `status` exited 0 while the one-healer invariant was
# already broken (hstack#1508 review round 14b MEDIUM). Pass 1 says a plist for it
# EXISTS; only launchd says it is RUNNING, so the two notes are not duplicates.
#
# Returns 1 when a running healer has no plist that declares it, and 2 when the
# enumeration itself failed — a DETECTED inability to see what is running is not
# a note to print on the way to exit 0 (round 11), and the caller must tell the
# two apart to say which one it is reporting. The count of loaded healers is a
# SEPARATE signal, published rather than folded into this status, because "two are
# loaded" and "one cannot be reconciled" need different messages and can co-occur.
_report_orphan_loaded_healers() {
  local loaded loaded_labels degraded=0
  _HEALER_LOADED_COUNT=0
  if ! loaded_labels="$(_loaded_healer_labels)"; then
    echo "ERROR: could not enumerate loaded launchd jobs, so another RUNNING healer cannot be ruled out" >&2
    return 2
  fi
  while IFS= read -r loaded; do
    [[ -n "${loaded}" ]] || continue
    _HEALER_LOADED_COUNT=$((_HEALER_LOADED_COUNT + 1))
    # OUR label is reconciled too. Skipping it meant that deleting the active
    # healer's plist left `status` printing "loaded" and exiting 0, while the job
    # had no backing file: it cannot be cleanly uninstalled and disappears at the
    # next logout (hstack#1508 review round 14 MEDIUM). Whether the job is ours
    # changes the WORDING, never whether it is reported.
    # Whether a plist still DESCRIBES this loaded job is decided by the LABELS
    # the scan above read out of the files, never by the existence of a
    # canonically-named file. A plist replaced or edited to declare some other
    # Label leaves the filename in place while no longer backing the job, and
    # testing `-f` on it suppressed the running healer from the report entirely
    # (hstack#1508 review round 12). Reconstructing `<label>.plist` and matching
    # that PATH repeated the same assumption one step along: a job whose plist
    # was renamed is backed, and would have been reported as unbacked.
    if ! grep -qxF "${loaded}" <<<"${_HEALER_PLIST_LABELS}"; then
      if [[ "${loaded}" == "${LABEL}" ]]; then
        echo "note: launchd is RUNNING ${loaded} — THIS command's job — with no plist that declares it; it cannot be cleanly uninstalled and will not come back after logout. Re-run install to restore its plist"
      else
        echo "note: launchd is RUNNING ${loaded} with no plist that declares it (its pool cannot be read); this command did not touch it"
      fi
      # An orphan healer is relaunching runners under a pool NOBODY can read,
      # and it cannot be unloaded by any file on this host. Reporting that as
      # success let `status` and the post-uninstall report exit 0 on a host that
      # needs hands (hstack#1508 review round 13 MEDIUM).
      degraded=1
    elif [[ "${loaded}" != "${LABEL}" ]]; then
      # BACKED and RUNNING. Pass 1 already said its plist is on disk; what only
      # launchd can say is that the job is live, and a live second healer is the
      # racing pair the one-per-host invariant forbids.
      echo "note: launchd is RUNNING ${loaded}, another healer whose plist is named above; this command did not touch it"
    fi
  done <<<"${loaded_labels}"
  return "${degraded}"
}

# Name every OTHER healer job on this host, from disk and from launchd, and fail
# when either is present in a shape that cannot be reconciled with this install.
# A job under the historical fixed label is otherwise invisible to a pool-scoped
# `status`/`uninstall`, so an operator could remove "the" healer and leave a
# second one running (hstack#1508 review MEDIUM).
_report_other_healers() {
  local plist_scan plist_scan_rc=0 degraded=0 loaded_rc=0 duplicate=0
  # The scan's non-zero is DELIBERATE — it means a plist could not be read, so
  # "is another healer installed?" is unanswered. `|| true` turned that into
  # success and let the report exit 0 after a partial scan (hstack#1508 review
  # round 12). Captured, remembered, and propagated at the end.
  plist_scan="$(_healer_plists)" || plist_scan_rc=$?
  _report_installed_healers "${plist_scan}" || degraded=1
  _report_orphan_loaded_healers || loaded_rc=$?
  # The same invariant on DISK, which the loaded count cannot see. A second
  # readable plist was only ever a note, so `status` and the post-command report
  # exited 0 on a host carrying two healers whenever fewer than two happened to
  # be loaded right now — and an installed healer comes back at the next login or
  # `launchctl load`, so "not loaded yet" is a delay, not a healthy host
  # (hstack#1508 review round 17 MEDIUM).
  #
  # Its OWN message, not folded into the loaded-duplicate one below: an extra
  # PLIST is removed with `rm`, an extra LOADED job needs `launchctl remove`
  # first, and both are routinely true at once — a single indistinguishable
  # failure would send the operator to do one of the two and re-run into the
  # other.
  #
  # Checked BEFORE the enumeration-failure return below: this count comes from
  # the disk scan, which answered, so a launchd that cannot be listed must not
  # also suppress what IS known about the plists.
  if [[ "${_HEALER_PLIST_COUNT}" -gt 1 ]]; then
    echo "ERROR: ${_HEALER_PLIST_COUNT} runner-self-heal plists are installed under ${HOME}/Library/LaunchAgents (named in the notes above). This host installs ONE healer; the others load again at the next login and race this one's relaunches over the same pool. Delete all but one ('launchctl remove <label>' first for any that is loaded)" >&2
    duplicate=1
  fi
  # 2 is "cannot see what is running", already reported on stderr by the pass.
  [[ "${loaded_rc}" -ne 2 ]] || return 1
  [[ "${loaded_rc}" -eq 0 ]] || degraded=1
  # ONE healer per host, and this is the only check that sees it. The pass above
  # fails on a healer that cannot be RECONCILED; two perfectly readable healers
  # both loaded reconcile fine and are still the racing pair the invariant
  # forbids, so `status` exited 0 on a host running two (hstack#1508 review round
  # 14b MEDIUM). Counted rather than compared against ${LABEL}: two OTHER healers
  # loaded while ours is not is the same hazard. Exactly one loaded — ours or a
  # single other — is the healthy shape and stays a 0, which is what keeps
  # `uninstall` (it unloads ours first) succeeding beside a surviving sibling.
  if [[ "${_HEALER_LOADED_COUNT}" -gt 1 ]]; then
    echo "ERROR: launchd has ${_HEALER_LOADED_COUNT} runner-self-heal jobs loaded at once (named in the notes above). This host runs ONE healer; two race each other's relaunches over the same pool. Unload all but one ('launchctl remove <label>') and remove its plist under ${HOME}/Library/LaunchAgents" >&2
    duplicate=1
  fi
  # Surfaced LAST so every other note is printed first; the caller still fails.
  if [[ "${degraded}" -ne 0 ]]; then
    echo "ERROR: this host has a runner-self-heal job whose pool cannot be determined (see the notes above): either launchd is running one with no plist that declares it, or an installed plist does not state its pool. Neither can be reconciled against this install, so whether two healers are racing over one pool is UNKNOWN" >&2
    return 1
  fi
  if [[ "${plist_scan_rc}" -ne 0 ]]; then
    echo "ERROR: at least one plist in ${HOME}/Library/LaunchAgents could not be read, so another INSTALLED healer cannot be ruled out" >&2
    return 1
  fi
  # Last, so an unreadable plist still gets its own line when both are true.
  [[ "${duplicate}" -eq 0 ]] || return 1
}

# Every self-heal label launchd currently has loaded, ours included. The plist
# scan alone is not a complete picture: a job stays loaded after its plist is
# deleted or replaced, so an orphaned healer is invisible on disk while it is
# still relaunching runners (hstack#1508 review HIGH).
_loaded_healer_labels() {
  local listing labels matches grep_rc
  # The enumeration itself must be able to FAIL. Hiding it behind `2>/dev/null`
  # and `|| true` made an unreachable launchd indistinguishable from an empty
  # one, so a healer that could not be listed read as no healer at all — the
  # direction that loads a second one (hstack#1508 review round 9). Stderr is
  # deliberately not redirected here; the caller captures and quotes it.
  listing="$(launchctl list)" || return 1
  # `awk` and `grep` run as SEPARATE commands, each with its own status.
  #
  # Round 9 hid both behind `|| true` on the pipeline. Round 10 kept the pipeline
  # and read `$?` from it, which under `pipefail` is indistinguishable between
  # "awk failed (rc 2) and grep found nothing (rc 1)" and "grep found nothing" —
  # `pipefail` reports the LAST non-zero, so both surface as 1 and the failure was
  # still read as an empty result (hstack#1508 review round 11). Two rounds of
  # trying to recover one command's status out of a pipeline; splitting them is
  # what makes the question answerable at all.
  #
  # `grep` rc 1 is genuinely "no match" and the ONLY tolerated non-zero.
  if ! labels="$(printf '%s\n' "${listing}" | awk '{ print $3 }')"; then
    echo "ERROR: could not extract labels from the launchd listing" >&2
    return 1
  fi
  matches="$(printf '%s\n' "${labels}" | grep -E '^com\.hstack\.runner-self-heal(\.|$)')"
  grep_rc=$?
  if [[ "${grep_rc}" -gt 1 ]]; then
    echo "ERROR: scanning the launchd listing for self-heal jobs failed (grep rc=${grep_rc})" >&2
    return 1
  fi
  printf '%s' "${matches}"
}

# ONE healer per host, full stop.
#
# Rounds 3-9 all asked the same question -- "is that OTHER healer already
# covering MY root?" -- and every round found one more way the answer could
# not be trusted: an unreadable sibling plist, two spellings of one
# directory, a plist that predates the namespace key, a job whose plist was
# deleted, replaced or edited after launchd loaded it, a `launchctl list`
# that can itself fail. A loaded job's configuration lives in launchd, not on
# disk, so install-time state cannot answer it.
#
# So the question is no longer asked. If ANY other self-heal healer is
# present -- loaded, or backed by a plist -- install refuses and names it.
# No root comparison, no canonicalization, no ownership proof. The operator
# uninstalls the other one first, which is an explicit act with a visible
# result, instead of this script guessing and sometimes leaving two healers
# racing each other's relaunches over one directory (hstack#1508 DECIDED
# option A).
#
# Install refuses beside ANY other healer: the loaded-job half. Loaded jobs are
# checked first: `launchctl list` failing is itself a refusal, because a healer
# we cannot enumerate is a healer we cannot rule out.
_refuse_if_other_healer_loaded() {
  local _loaded_err _loaded_labels _loaded
  _loaded_err="$(mktemp)"
  if ! _loaded_labels="$(_loaded_healer_labels 2>"${_loaded_err}")"; then
    echo "ERROR: cannot enumerate loaded launchd jobs ($(tr '\n' ' ' <"${_loaded_err}")), so whether a self-heal job is already running is UNKNOWN. Installing now could load a SECOND healer over this pool; refusing to install" >&2
    rm -f "${_loaded_err}"
    exit 1
  fi
  rm -f "${_loaded_err}"
  while IFS= read -r _loaded; do
    [[ -n "${_loaded}" ]] || continue
    # Our own label is not a duplicate of itself: a reinstall unloads it below.
    [[ "${_loaded}" != "${LABEL}" ]] || continue
    # NO exemption for the historical label. Round 9 skipped it on a positive
    # ownership proof, but that proof reads a DISK plist to decide about a
    # LOADED job, and launchd keeps the configuration it loaded even after the
    # file is replaced or edited. So the exemption could unload another pool's
    # healer without the explicit uninstall this design promises -- the last
    # place the guard still tried to answer "whose job is that?" from state
    # that cannot answer it (hstack#1508 review round 10).
    #
    # A DEFAULT-pool reinstall is unaffected: its LABEL *is* the legacy label,
    # so the check above already skipped it as our own. What this refuses is a
    # NON-default pool whose predecessor still runs under the old fixed label,
    # and that is now an operator action -- uninstall it, then install.
    echo "ERROR: launchd already has ${_loaded} loaded. This host runs ONE runner-self-heal job; a second would race the first's relaunches over the same pool. Uninstall it first ('launchctl remove ${_loaded}', and remove its plist under ${HOME}/Library/LaunchAgents), then re-run; refusing to install" >&2
    exit 1
  done <<<"${_loaded_labels}"
}

# The plist half: backing plists catch a healer that is installed but not
# currently loaded.
_refuse_if_other_healer_plist() {
  local _other_plists _other_label _other
  # Captured rather than piped: process substitution discards the exit status,
  # and an unreadable plist has to REFUSE rather than be silently skipped.
  if ! _other_plists="$(_healer_plists)"; then
    echo "ERROR: at least one plist in ${HOME}/Library/LaunchAgents could not be read, so whether another healer is installed is UNKNOWN. Fix or remove it and re-run; refusing to install" >&2
    exit 1
  fi
  while IFS=$'\t' read -r _other_label _other; do
    [[ -n "${_other}" ]] || continue
    # Ours is the canonical path declaring OUR Label — BOTH, not either.
    # Exempting ${PLIST_PATH} by PATH alone waved through a plist sitting at
    # our filename while declaring a DIFFERENT healer Label: the guard skipped
    # it, `write_plist` then overwrote it, and the healer it described was
    # stranded with no file left to identify it by. Classifying every OTHER
    # plist by its internal Label and then exempting this one by name was the
    # single remaining place identity came from a filename (hstack#1508 review
    # round 13). A foreign NON-healer label at that path is still handled below
    # by the pre-existing-plist case analysis, which unloads it first.
    if [[ "${_other}" == "${PLIST_PATH}" && "${_other_label}" == "${LABEL}" ]]; then
      continue
    fi
    # Same rule as the loaded-label scan: no legacy exemption. A plist on disk
    # cannot speak for a job launchd already loaded.
    echo "ERROR: ${_other} is another runner-self-heal job's plist. This host runs ONE healer; installing ${LABEL} beside it would run two over the same pool. Uninstall that job first, then re-run; refusing to install" >&2
    exit 1
  done <<<"${_other_plists}"
}
