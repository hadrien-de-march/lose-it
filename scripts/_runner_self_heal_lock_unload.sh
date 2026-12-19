#!/usr/bin/env bash
# Sourceable helper for ``install-runner-self-heal-launchd.sh``:
# the host-wide install lock, the checked unload of
# a launchd job, and the pre-existing-plist case analysis install runs before
# it overwrites the plist.
# Split out of the installer to keep every file under the fleet size caps;
# behaviour is unchanged.
#
# Sourced (not exec'd) by the installer after it has set LABEL, PLIST_PATH and
# the rest of its configuration, which these functions read at call time.

# shellcheck shell=bash

# The duplicate-healer guard reads state, then acts on it. Two installs for
# DIFFERENT prefixes resolving to the SAME root can both complete the scan before
# either has written its plist, both conclude "no duplicate", and both load — the
# exact outcome the guard exists to prevent. The check and the act must therefore
# be one critical section, host-wide rather than per-prefix, because the racing
# processes are by definition under different prefixes (hstack#1508 review HIGH).
#
# ``mkdir`` is the lock: atomic on every POSIX filesystem, needs no flock(1)
# (absent on macOS), and leaves a directory whose mtime says when it was taken.
# It is deliberately NOT auto-broken on age — a stale lock is rare and a wrongly
# broken one reintroduces the race, so it names itself and asks.
#
# It lives beside the plists rather than under ``TMPDIR`` on purpose. The scope
# that must be mutually exclusive is exactly the scope these jobs share — this
# user's LaunchAgents — and ``TMPDIR`` is not that: CI isolates it per job, which
# would silently make a "host-wide" lock per-job. ``_healer_plists`` globs
# ``*.plist``, so a dotted directory here is invisible to it.
_HEALER_INSTALL_LOCK="${HOME}/Library/LaunchAgents/.com.hstack.runner-self-heal.install.lock"
_HEALER_LOCK_HELD=0

_release_healer_install_lock() {
  local err
  [[ "${_HEALER_LOCK_HELD}" -eq 1 ]] || return 0
  err="$(mktemp)"
  # A release that FAILS is not a detail to swallow: the directory stays, and
  # every later install and uninstall on this host is refused by a lock nobody
  # is holding. Say so, naming the path and the removal command, instead of
  # reporting success and leaving the host wedged (hstack#1508 review round 10).
  if ! rmdir "${_HEALER_INSTALL_LOCK}" 2>"${err}"; then
    echo "ERROR: could not release the install lock ${_HEALER_INSTALL_LOCK} ($(tr '\n' ' ' <"${err}")). Every later install and uninstall on this host will refuse until it is gone: 'rmdir ${_HEALER_INSTALL_LOCK}'" >&2
    rm -f "${err}"
    # The flag STAYS set and the status is non-zero. Clearing it suppressed the
    # EXIT-trap retry, and returning success let the command print "installed"
    # while leaving a lock nobody holds — a host wedged by its own cleanup
    # (hstack#1508 review round 11).
    return 1
  fi
  rm -f "${err}"
  _HEALER_LOCK_HELD=0
}

_take_healer_install_lock() {
  local lock_dir lock_err
  lock_dir="${HOME}/Library/LaunchAgents"
  # The plist directory may not exist yet on a first install, and `mkdir` without
  # -p fails for a MISSING PARENT exactly as it does for an existing lock. Create
  # it first so the two cannot be confused — reporting "another install is in
  # progress" for a missing directory sends the operator hunting a process that
  # was never there.
  if ! mkdir -p "${lock_dir}"; then
    echo "ERROR: cannot create ${lock_dir}, so the install lock cannot be taken; refusing to install" >&2
    return 1
  fi
  lock_err="$(mktemp)"
  if ! mkdir "${_HEALER_INSTALL_LOCK}" 2>"${lock_err}"; then
    if [[ -d "${_HEALER_INSTALL_LOCK}" ]]; then
      rm -f "${lock_err}"
      echo "ERROR: another self-heal install is in progress on this host (lock: ${_HEALER_INSTALL_LOCK}). Two installs for different pools could otherwise both pass the duplicate check and load two healers over one pool. Wait for it to finish and re-run; if no install is running, remove that directory ('rmdir ${_HEALER_INSTALL_LOCK}') and re-run. Refusing to install" >&2
      return 1
    fi
    # Not a contended lock: something else stopped the directory being created.
    # Say which, rather than blaming a phantom concurrent install.
    echo "ERROR: cannot take the install lock at ${_HEALER_INSTALL_LOCK} ($(tr '\n' ' ' <"${lock_err}")); refusing to install" >&2
    rm -f "${lock_err}"
    return 1
  fi
  rm -f "${lock_err}"
  _HEALER_LOCK_HELD=1
  # Covers every exit path out of the critical section, including the `exit 1`s
  # inside the guard itself.
  trap _release_healer_install_lock EXIT
  return 0
}

# True iff a captured ``launchctl`` stderr names OUR SPECIFIC SERVICE (or an
# equivalent already-not-loaded state) as the reason for its nonzero exit — as
# opposed to a DOMAIN-scope or permission failure that never reached our label.
# A bare ``could not find`` pattern also matched a DOMAIN error ("Could not find
# domain for gui/501"), so a domain-scope failure was wrongly read as
# our-service-absent — reporting a successful unload (and deleting the plist)
# while the job state was actually UNKNOWN (hstack#1471, HIGH). The service-absent
# message ALWAYS names the service ("Could not find service \"X\" in domain for
# …", or the legacy "Could not find specified service" / "not find service"),
# whereas a domain error names only the domain; so require the word ``service`` in
# the not-found message — ``could not find[a-zA-Z ]*service`` matches "… service"
# and "… specified service" but NEVER "… domain" — plus the legacy not-loaded /
# no-such forms. A domain/permission/bootstrap error matches NONE of these and is
# therefore treated as UNKNOWN (fail loud), never as absent.
_launchctl_stderr_says_absent() {   # $1 = file holding launchctl stderr
  grep -qiE "could not find[a-zA-Z ]*service|not find service|no such (process|service|file)|not loaded" "$1"
}

# Refuse an unload handle whose plist declares a label other than the one asked
# about. Args: the label to unload, the plist that would be unloaded through.
_refuse_mismatched_unload_handle() {
  local label="$1" plist="$2" plist_label plist_label_err
  # ``launchctl unload <plist>`` unloads the Label INSIDE the file, which need
  # not be the label we were asked about. After ${PLIST_PATH} was edited to
  # declare a different healer, uninstall unloaded THAT job, confirmed only the
  # requested label absent (it always was), deleted the plist and reported
  # success -- a foreign healer killed and its only on-disk reference removed, on
  # a command that named a different job (hstack#1508 review round 14 HIGH).
  #
  # So the file has to agree before it is used as an unload handle. Install
  # already passes the foreign Label deliberately when it means to unload one;
  # what is refused here is a MISMATCH between the label asked for and the label
  # the file would actually act on.
  if [[ -f "${plist}" ]]; then
    plist_label_err="$(mktemp)"
    if ! plist_label="$(plutil -extract Label raw -o - "${plist}" 2>"${plist_label_err}")"; then
      echo "ERROR: cannot read the launchd Label from ${plist} ($(tr '\n' ' ' <"${plist_label_err}")), so unloading through it could stop a job other than ${label}; refusing" >&2
      rm -f "${plist_label_err}"
      return 1
    fi
    rm -f "${plist_label_err}"
    plist_label="$(printf '%s' "${plist_label}" | tr -d '[:space:]')"
    if [[ -n "${plist_label}" && "${plist_label}" != "${label}" ]]; then
      echo "ERROR: ${plist} declares ${plist_label}, not ${label}. Unloading through it would stop THAT job and then delete the only file that describes it. Uninstall ${plist_label} explicitly, or remove the mismatched plist by hand; refusing" >&2
      return 1
    fi
  fi
}

# After ``launchctl unload``: decide whether the unload is genuinely complete.
# Args: the target label, the unload exit status, the file holding its stderr.
# Removes that file on every path.
_verify_unload_complete() {
  local label="$1" rc="$2" err="$3" print_err
  # NEVER infer the unload is complete from ``launchctl unload``'s exit status —
  # on BOTH the rc=0 and rc!=0 paths. A launchd job STAYS loaded after its backing
  # plist is DELETED **or REPLACED with a different valid Label**: ``launchctl
  # unload <plist>`` then reports rc=0 (it unloaded the REPLACEMENT label, or found
  # nothing in the file to unload) while the TARGET label is STILL loaded — and the
  # previous rc=0 early-return trusted that success and reported the still-loaded
  # job as uninstalled. A plist-file-existence shortcut has the same blind spot. So
  # ALWAYS ask launchd DIRECTLY whether the SPECIFIC target LABEL is loaded —
  # regardless of the unload exit status — before treating the unload as complete.
  print_err="$(mktemp)"
  if launchctl print "gui/$(id -u)/${label}" >/dev/null 2>"${print_err}"; then
    echo "ERROR: failed to unload ${label} (launchctl unload rc=${rc}); the job is STILL LOADED:" >&2
    sed 's/^/  /' "${err}" >&2
    rm -f "${err}" "${print_err}"
    return 1
  fi
  # ``launchctl print`` returned nonzero. That is CONCLUSIVE proof the target label
  # is absent ONLY when launchd says the SERVICE is missing; a permission /
  # bootstrap-domain error (which names only the DOMAIN, not the service) means the
  # loaded state is UNKNOWN.
  if ! _launchctl_stderr_says_absent "${print_err}"; then
    # ``launchctl print`` itself errored (permission / bootstrap-domain): the
    # loaded state is UNKNOWN, so we must not claim the unload succeeded. Fail loud
    # with both captured causes rather than invent a benign outcome.
    echo "ERROR: cannot confirm ${label} is unloaded (launchctl unload rc=${rc}, launchctl print inconclusive):" >&2
    echo "  unload stderr:" >&2
    sed 's/^/    /' "${err}" >&2
    echo "  print stderr:" >&2
    sed 's/^/    /' "${print_err}" >&2
    rm -f "${err}" "${print_err}"
    return 1
  fi
  # The target label is CONFIRMED absent. But "target label absent" is NOT
  # sufficient to call the unload complete: a NONZERO ``launchctl unload`` rc is
  # benign ONLY when it means "there was nothing (of ours) to unload" — a "not
  # loaded / no such service" message. A nonzero rc from ANY OTHER cause
  # (permission, bootstrap-domain) is a REAL unload failure; because ``launchctl
  # unload <plist>`` acts on whatever Label the plist DESCRIBES, that failure may
  # have left a DIFFERENT label the plist named still loaded — which the target-label
  # probe cannot see and which deleting the plist would strand. Fail loud rather
  # than trust a swallowed unload error (hstack#1471).
  if [[ ${rc} -ne 0 ]] \
     && ! _launchctl_stderr_says_absent "${err}"; then
    echo "ERROR: launchctl unload FAILED (rc=${rc}) for a reason other than an already-absent service; ${label} is not loaded, but a different label this plist describes may still be loaded and would be stranded — refusing to treat the unload as complete:" >&2
    echo "  unload stderr:" >&2
    sed 's/^/    /' "${err}" >&2
    rm -f "${err}" "${print_err}"
    return 1
  fi
  # launchd CONFIRMS the target label is absent AND the unload either succeeded
  # (rc=0) or only reported "nothing to unload" — the unload is genuinely complete.
  rm -f "${err}" "${print_err}"
  return 0
}

# Unload the plist, tolerating ONLY a CONFIRMED "not loaded" answer for the
# TARGET LABEL. A real unload failure (permission, bootstrap-domain, launchctl
# error) is surfaced with its captured cause and returns non-zero, so callers
# never proceed on a swallowed error (a stale loaded job left active, or a
# misleading already-loaded on reload). Shared by install and uninstall so the
# failure classification lives in ONE place. ``$1`` is the launchd Label whose
# absence must be confirmed; it defaults to our own ``${LABEL}`` but install
# passes the PRE-EXISTING plist's foreign Label so that foreign job is unloaded
# via the on-disk plist that still describes it, before write_plist overwrites it
# (hstack#1471, HIGH — otherwise overwriting strands the foreign job).
safe_unload() {
  local label="${1:-${LABEL}}"
  # Always OUR plist. The second parameter existed for the legacy-label
  # migration, which this PR removed, and no caller ever supplied it
  # (hstack#1508 review round 12).
  local plist="${PLIST_PATH}"
  local err rc
  _refuse_mismatched_unload_handle "${label}" "${plist}" || return 1
  err="$(mktemp)"
  # Capture launchctl's REAL status HERE, in the same statement — not with a
  # trailing ``rc=$?`` after a completed ``if ...; then ...; fi`` compound, where
  # ``$?`` is the compound's own status (0 when no branch ran) and every real
  # unload failure would be logged as ``rc=0``.
  launchctl unload "${plist}" 2>"${err}"
  rc=$?
  _verify_unload_complete "${label}" "${rc}" "${err}"
}

# HIGH (hstack#1471): write_plist ATOMICALLY OVERWRITES the target plist. If a
# plist ALREADY exists at that path and describes a DIFFERENT loaded Label,
# overwriting it first DESTROYS the only on-disk reference needed to unload that
# job — stranding the previous job (it stays loaded) while ours loads on top. So
# handle the pre-existing plist with a COMPLETE case analysis BEFORE the
# overwrite (uninstall does not have this hazard: it ``safe_unload``s the file,
# THEN deletes it — identity is captured before removal):
#   1. No file at the path             -> nothing to strand; write ours.
#   2. File present but NOT READABLE    -> its internal Label cannot be read, so
#      whether a foreign job was loaded from it is UNKNOWABLE; a VALID plist that
#      is merely unreadable (wrong perms) may back a loaded job that overwriting
#      would strand. FAIL LOUD: refuse, name the path, exit nonzero. (A bare
#      ``plutil -extract`` failure cannot tell this apart from a malformed file,
#      so the readability test MUST come first.)
#   3. File present + READABLE but ``plutil -extract Label`` FAILS (readable but
#      the Label cannot be parsed) -> the Label is UNKNOWABLE, so as in case 2 we
#      cannot prove no foreign job is still loaded from it. "launchd loads only
#      well-formed plists" does NOT make this safe: a plist that was VALID when
#      launchd loaded it can be CORRUPTED AFTER loading (truncated, hand-edited),
#      leaving its job still loaded while the on-disk bytes no longer parse.
#      Overwriting would strand that job with no file to identify/unload it. FAIL
#      LOUD: refuse, name the path, exit nonzero (same as case 2).
#   4. File present + readable + Label extracted (``plutil -extract``, the same
#      mechanism the healer uses — never assume filename==label):
#        4a. Label == ours -> re-install; proceed.
#        4b. Label != ours -> a FOREIGN loaded job; ``safe_unload`` THAT label
#            first, via the on-disk plist that still describes it, then proceed.
#
# Called by install, inside the critical section, before write_plist.
_unload_foreign_prior_plist() {
  local prior_err prior_label
  if [[ -f "${PLIST_PATH}" ]]; then
    if [[ ! -r "${PLIST_PATH}" ]]; then
      echo "ERROR: existing plist ${PLIST_PATH} is not readable — its launchd Label cannot be determined, so a foreign job loaded from it would be stranded by overwriting it. Fix the file permissions (or remove it if it is known-unused) and re-run; refusing to install" >&2
      exit 1
    fi
    prior_err="$(mktemp)"
    if prior_label="$(plutil -extract Label raw "${PLIST_PATH}" 2>"${prior_err}")"; then
      rm -f "${prior_err}"
      prior_label="$(printf '%s' "${prior_label}" | tr -d '[:space:]')"
      if [[ -n "${prior_label}" && "${prior_label}" != "${LABEL}" ]]; then
        safe_unload "${prior_label}" || exit 1
      fi
    else
      # Readable but the Label cannot be parsed. This does NOT prove no job is
      # loaded from it: a plist valid when launchd loaded it can be corrupted
      # AFTER loading, leaving its job loaded while the bytes no longer parse.
      # Overwriting would strand that foreign job with no file to unload it. Refuse
      # (same fail-loud contract as the unreadable case above).
      echo "ERROR: existing plist ${PLIST_PATH} is readable but its launchd Label could not be extracted ($(tr '\n' ' ' <"${prior_err}")). A plist that was valid when launchd loaded it can be corrupted AFTER loading, so a foreign job may still be loaded from it that overwriting would strand with no way to identify and unload it. Fix or remove the file manually and re-run; refusing to install" >&2
      rm -f "${prior_err}"
      exit 1
    fi
  fi
}
