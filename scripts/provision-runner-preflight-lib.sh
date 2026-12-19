#!/bin/bash
# The PRECONDITIONS: what must already be true before this host is touched.
#
# Split out of ``provision-runner-host.sh`` when that file passed the fleet's
# 400-line cap for a fourth time (round-14 review of hstack#1727). The cap test
# beside these says the third carrier exists "rather than another round of
# comment-shaving"; this is the same reasoning applied once more, along the seam
# the file already drew with a banner of its own: everything here REFUSES, and
# nothing here changes anything.
#
# Sourced, never executed. It relies on the caller for ``die``, ``note``,
# ``BASE_DIR``, ``MIN_FREE_GIB`` and ``RUNNER_PATH``, and says so rather than
# assuming: a missing ``die`` would turn every refusal below into a silent
# fall-through, which is precisely what these functions exist to prevent.

if ! declare -f die >/dev/null 2>&1; then
  printf '\nERROR: provision-runner-preflight-lib.sh sourced without a `die` helper; refusing to load, because its refusals would silently do nothing.\n' >&2
  exit 1
fi

# ---------------------------------------------------------------------------
# Preconditions. Each one exits naming the missing piece; none is a warning.
# ---------------------------------------------------------------------------
# The volume that will actually hold the runners, which is not necessarily the
# one $HOME is on: --base-dir can point at an external or secondary disk, and
# checking $HOME then passes a precondition about a filesystem nothing is
# written to. Walks up to the nearest EXISTING ancestor because the pool root
# usually does not exist yet on a fresh host.
_free_gib_for() {
  local probe="$1"
  while [ ! -d "$probe" ] && [ "$probe" != "/" ]; do probe="$(dirname "$probe")"; done
  df -g "$probe" | awk 'NR==2 {print $4}'
}

check_disk() {
  local free
  free="$(_free_gib_for "$BASE_DIR")" || die "could not read free space for the volume holding ${BASE_DIR}: df or awk exited $?."
  case "$free" in ''|*[!0-9]*) die "could not read free space for the volume holding ${BASE_DIR} (df said '$free')." ;; esac
  [ "$free" -ge "$MIN_FREE_GIB" ] || die "only ${free} GiB free on the volume holding ${BASE_DIR}, below the ${MIN_FREE_GIB} GiB floor. A runner that fills the disk takes every repo on this host down with it."
  note "disk: ${free} GiB free on the volume holding ${BASE_DIR} (floor ${MIN_FREE_GIB})"
}

# The check that would have caught the 2026-08-23 breakage: resolve every
# required tool UNDER THE PATH THE RUNNER WILL GET, not under the PATH this
# script happens to be running with. Those differ precisely when it matters.
# EVERY PATH entry must be ABSOLUTE: one that does not begin with "/" is
# resolved against each job's OWN checkout, so under `PATH=tools:/opt/homebrew/bin`
# preflight resolves `gh` from Homebrew and reports it proven while a job holding
# `tools/gh` runs that. An EMPTY entry (leading, trailing or doubled ":") is the
# same hazard spelled differently. Round 32 enumerated the spellings it could
# think of -- ".", "./x", "..", "../x" -- and plain `tools` walked through
# (agent-review HIGH on hstack#1727 r33): enumerating BAD shapes is the wrong
# rule, so this asserts the one good property instead. Refused once here rather
# than at each of the EIGHTEEN by-name executions.
# Optional: the PATH to judge and where it came from; defaults are the login PATH.
_require_safe_runner_path() {
  local path="${1:-$RUNNER_PATH}" origin="${2:-the login-shell PATH}" remainder="" entry=""
  remainder="$path"
  # Walked to exhaustion rather than field-split, so a TRAILING colon -- whose
  # empty final entry a split drops -- is seen like any other.
  while :; do
    entry="${remainder%%:*}"
    case "$entry" in
      /*) ;;
      *)
        die "${origin} contains ${entry:+the relative entry \"${entry}\"}${entry:-an EMPTY entry (a leading, trailing or doubled ':')}, and every job resolves a relative entry against ITS OWN checkout -- the runner would run whatever executable of the right name sits in its working directory. Every entry must be an absolute path. Refusing to provision; fix ${origin} (it is: ${path}) and re-run."
        ;;
    esac
    case "$remainder" in
      *:*) remainder="${remainder#*:}" ;;
      *) break ;;
    esac
  done
}


check_required_clis() {
  local cli
  # First: "these tools resolve" is no fact about the host unless the PATH
  # resolves alike from every directory, and every later check execs by name.
  _require_safe_runner_path
  # gh is required unconditionally -- it fetches the registration token and
  # answers the busy question. Leaving it implicit turned a missing gh into a
  # bare exit 127 with no message, which is the opposite of this script's
  # contract.
  # ``gh`` fetches the registration token and answers the busy question;
  # ``curl`` fetches the runner archive. Both are unconditional and neither is
  # optional, and leaving one implicit is how a dry run exits 0 on a host that
  # cannot possibly finish -- the applied run then creates the pool root and
  # dies at the download (round-4 review of hstack#1727).
  REQUIRED_CLIS+=("gh" "curl")
  for cli in ${REQUIRED_CLIS+"${REQUIRED_CLIS[@]}"}; do
    # A value containing a slash is a path, and ``command -v`` resolves it
    # against the working directory rather than against $PATH at all. So
    # ``--require-cli ./codex`` passed from the directory this script was
    # launched in while the runner PATH had no ``codex`` anywhere -- the precise
    # failure this check exists to catch, let through by the check itself
    # (round-14 review of hstack#1727).
    case "$cli" in
      # A dash-leading value is an OPTION to ``command``, never a name it
      # resolves. ``--require-cli -v`` made ``command -v -v`` return 0 without
      # looking anything up, so preflight reported the requested tool present on
      # a host that has none -- the check answering "yes" to a question it never
      # asked (round-17 review of hstack#1727). A ``--`` separator would not fix
      # it: the value would then be looked up as a FILE named ``-v``, reported
      # missing, and the operator sent to install a tool that does not exist.
      -*)
        die "--require-cli takes a command NAME, not an option; got '${cli}'. A dash-leading value is consumed by 'command' as one of its own flags, so this check would pass without ever resolving a tool."
        ;;
      */*)
        die "--require-cli takes a command NAME, not a path; got '${cli}'. A value with a slash is resolved against the invoking directory and never against the PATH this host gives its runners, so it would report a tool present on a runner that has none."
        ;;
    esac
  done
  # Under the EFFECTIVE PATH: a PATH= line in --env-file is loaded by the runner
  # OVER the login PATH, so a tool found only on the login PATH was missing at
  # job time (agent-review HIGH on hstack#1727). Each runner's own planned
  # environment is asked again in register_one, where it is known, through the
  # SAME refusal -- one implementation, because two drifted (r34).
  # Every env file this run judges -- the source, each runner's ``.env`` -- is
  # checked for UTF-8 by iconv, so an iconv that cannot run is a precondition
  # the dry run must name, not a refusal the applied run words as a bad file
  # (agent-review MEDIUM on hstack#1727 r52).
  utf8_validator_answers || die "iconv did not run (its own error is above), and it is how this provisioner checks that an env file is UTF-8 the way the runner decodes it. Put a working iconv on this shell's PATH, then re-run."
  local effective="" rc=0 origin="the login-shell PATH"
  effective="$(effective_runner_path "$ENV_FILE")" || rc=$?
  # Status 3 is "the file sets no PATH", where the login PATH is the thing the
  # operator has to fix; every other status is about the file itself, so the
  # refusal must name THAT and not send them to the wrong place.
  [ "$rc" -eq 3 ] || origin="$ENV_FILE"
  _refuse_unusable_runner_path "$rc" "$effective" "$origin" \
    "this host would give its runners"
  [ "${#REQUIRED_CLIS[@]}" -eq 0 ] || note "tools resolve under the runner PATH: ${REQUIRED_CLIS[*]}"
}

# The archive is verified before its scripts are executed, so the tool that
# verifies it is a PRECONDITION -- and it was invisible until the download
# finished. On a host whose runner PATH has ``gh`` and ``curl`` but neither
# ``shasum`` nor ``sha256sum``, a dry run reported success and the applied run
# fetched the archive and then refused it, so the rehearsal answered "this will
# work" about a run that cannot (round-15 review of hstack#1727). Here it is
# reached by every invocation, preview included, like every other precondition.
# The hashing half. Sourced HERE rather than by each caller so that
# `sha256_hex`'s existing consumers -- the environment stamp and the archive
# verifier -- keep reaching it through the library they already source.
# shellcheck source=./provision-runner-checksum-lib.sh
. "$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)/provision-runner-checksum-lib.sh" || {
  printf '\nprovision-runner: cannot source provision-runner-checksum-lib.sh, the half that hashes the runner archive. Restore it with a sync; refusing to provision a runner whose archive cannot be verified.\n' >&2
  exit 2
}


check_power() {
  [ "$REQUIRE_AC" = "1" ] || return 0
  command -v pmset >/dev/null 2>&1 || die "--require-ac was given but pmset is unavailable, so power state cannot be established. Refusing to guess."
  # Three outcomes, not two. Folding a FAILED query into "on battery" reports a
  # cause that was never observed, and the operator goes looking for a power
  # cable instead of at pmset. Note the pipeline is gone: with ``head`` in it,
  # the status belonged to ``head``, so a pmset that died still produced a
  # confident answer.
  local power_out power_rc=0
  power_out="$(pmset -g ps 2>&1)" || power_rc=$?
  [ "$power_rc" -eq 0 ] || die "--require-ac was given but 'pmset -g ps' exited ${power_rc}, so power state could not be established (it said: ${power_out:-<no output>}). Refusing to guess in either direction."
  printf '%s' "$power_out" | head -1 | grep -q "AC Power" || die "--require-ac was given and this host is on battery (pmset said: $(printf '%s' "$power_out" | head -1)). A 45-minute test lane on battery is how a laptop sleeps mid-job."
  note "power: on AC"
}

# Is a regular file there, is nothing there, or is it something this script must
# refuse? ONE answer, because four callers had each asked a DIFFERENT incomplete
# question and three of them were wrong:
#
#   * ``[ -f ]`` FOLLOWS a symlink. It answers false for a dangling one, so the
#     identity check was skipped and ``>`` CREATED the link's destination; and
#     true for a link to a real file, so the cached-tarball branch returned
#     BEFORE the symlink refusal further down and unpacked an archive from
#     outside --base-dir (rounds 17 and 18 of hstack#1727).
#   * ``install`` handed a DIRECTORY succeeds by copying the file INSIDE it, so
#     provisioning stamped the environment and restarted the listener over a
#     runner that still had no regular ``.env`` (round-18 HIGH).
#
# Returns 0 when a regular file is there and 1 when nothing is. It does not
# return for anything else: a link, a directory, a fifo or a device is a path
# this script did not create and must not write through, and saying so by name
# is the whole point.
# Where a symlink points, for a refusal message -- or WHY that could not be
# read. The one shared reader for every symlink refusal in these libraries:
# each site used to carry its own ``readlink ... 2>/dev/null || printf
# '<unreadable>'``, which discarded the failure cause, so a permissions
# problem, an I/O error and a vanished link all reported the same word
# (agent-review MEDIUM on hstack#1727). ``2>&1`` folds readlink's own errno
# text into the capture, so on failure the label carries both the status and
# the reason.
symlink_target_label() {
  local link="$1" target="" rc=0
  target="$(readlink -- "$link" 2>&1)" || rc=$?
  if [ "$rc" -ne 0 ] || [ -z "$target" ]; then
    printf '<unreadable: readlink exited %s%s>' "$rc" "${target:+ saying: ${target}}"
    return 0
  fi
  printf '%s' "$target"
}

# Is this a whole number that every reader of it would read the SAME way?
#
# Three parsers see these strings and they do not agree. ``sleep`` and ``test``
# read decimal; ``$(( ))`` reads C, where a leading zero means OCTAL. So ``010``
# is ten to the sleep and EIGHT to the arithmetic that advances the clock past
# it, ``08`` is not octal at all and aborts the shell mid-run with ``value too
# great for base``, and ``00`` slips through a rejection spelled ``| 0)`` while
# still being zero. Refusing every leading zero is the only rule under which the
# three readers mean the same number, which is why it is asked here once rather
# than at each site that happens to notice (round-23 review of hstack#1727).
is_plain_whole_number() {
  case "$1" in
    '' | *[!0-9]*) return 1 ;;
    0) return 0 ;;
    0*) return 1 ;;
  esac
  return 0
}

# The same question as a refusal, for an operator-settable knob. ``min`` is the
# smallest value that MEANS anything at the call site, not a type bound: a poll
# interval of zero is a loop that never advances, while a timeout of zero
# legitimately means "ask once".
require_whole_number() {
  local value="$1" min="$2" what="$3" why="$4"
  if ! is_plain_whole_number "$value"; then
    # The rule was applied above; this only says WHICH half of it was broken,
    # because "must be a whole number" is a baffling answer to ``010``.
    case "$value" in
      0*) die "${what} must be a whole number written WITHOUT a leading zero; got '${value}'. \$(( )) reads a leading zero as octal where sleep and test read it as decimal, so the readers of this value would not agree what it says. ${why}" ;;
      *) die "${what} must be a whole number; got '${value}'. ${why}" ;;
    esac
  fi
  [ "$value" -ge "$min" ] \
    || die "${what} must be at least ${min}; got '${value}'. ${why}"
}

# How many names this file has -- or a refusal, because a count that could not
# be taken is not a count of one.
#
# BSD and GNU spell it differently and this fleet runs both, so the fallback is
# the shape ``runner-self-heal.sh`` and ``host-janitor-tick.sh`` already use.
# Each attempt folds stderr into the capture, so a refusal can quote what BOTH
# said rather than reporting the same word for a missing tool, a permissions
# error and a vanished file. The answer is validated as a plain whole number by
# the same rule every other number here goes through: an unparseable count is a
# failure wearing a number's clothes.
# Hands its answer back through a GLOBAL, for the reason `_file_permission_bits`
# below does: ``die`` inside a command substitution exits only that subshell, so
# `links="$(_hard_link_count "$path")"` turned a refusal into an EMPTY string --
# which the `-gt 1` test below then reads as an integer error and reports as a
# false HARD-LINKED diagnosis, instead of stopping with the link-count failure
# that actually happened (round-30 review of hstack#1727).
#
# Round 27 fixed this shape for the permission probe and left the probe it had
# been copied FROM untouched. Both sites now follow the one rule.
HARD_LINK_COUNT=""
_read_hard_link_count_or_die() {
  local path="$1" bsd="" gnu=""
  HARD_LINK_COUNT=""
  bsd="$(stat -f '%l' -- "$path" 2>&1)" || bsd="${bsd:-<no output>}"
  if is_plain_whole_number "$bsd"; then
    HARD_LINK_COUNT="$bsd"
    return 0
  fi
  gnu="$(stat -c '%h' -- "$path" 2>&1)" || gnu="${gnu:-<no output>}"
  if is_plain_whole_number "$gnu"; then
    HARD_LINK_COUNT="$gnu"
    return 0
  fi
  die "could not count the names for ${path} (BSD 'stat -f %l' said: ${bsd}; GNU 'stat -c %h' said: ${gnu}). A file whose links this run cannot count is a file it cannot prove it owns, and every write below truncates in place."
}

# The permission bits on this file, as the digits ``chmod`` takes -- or a
# refusal, because a mode that could not be read is not a mode of 600.
#
# Same shape and the same reason as ``_hard_link_count`` directly above: BSD and
# GNU spell the format differently, this fleet runs both, and each attempt folds
# stderr into its capture so a refusal can quote what BOTH said rather than
# reporting one word for a missing tool, a permissions error and a vanished
# file. ``%Lp`` and ``%a`` are the permission bits WITHOUT the file type, which
# is what makes the two spellings comparable to one literal.
#
# Hands the answer back through a GLOBAL rather than printing it, because
# ``die`` inside a command substitution exits only that subshell -- the trap
# three of this script's siblings already document. Written as
# ``have="$(_file_permission_bits "$path")" || return 1`` the refusal became an
# ordinary "the mode differs": the caller rewrote the file, restarted the
# listener and could exit 0 having logged that the mode was never established
# (round-27 review of hstack#1727). Unset FIRST, so a stale value from an
# earlier call can never be read as this one's answer.
FILE_MODE_BITS=""
_read_file_permission_bits_or_die() {
  local path="$1" bsd="" gnu=""
  FILE_MODE_BITS=""
  bsd="$(stat -f '%Lp' -- "$path" 2>&1)" || bsd="${bsd:-<no output>}"
  if is_plain_whole_number "$bsd"; then
    FILE_MODE_BITS="$bsd"
    return 0
  fi
  gnu="$(stat -c '%a' -- "$path" 2>&1)" || gnu="${gnu:-<no output>}"
  if is_plain_whole_number "$gnu"; then
    FILE_MODE_BITS="$gnu"
    return 0
  fi
  die "could not read the permission bits of ${path} (BSD 'stat -f %Lp' said: ${bsd}; GNU 'stat -c %a' said: ${gnu}). A mode this run cannot read is not a mode it may report as private, and rewriting the file on the strength of an unread mode would restart the listener for a difference nobody observed."
}

# Does this file carry exactly ``$2``? A probe that could not answer does not
# return here at all -- it exits the run, in the CALLER's shell, which is the
# whole point of the global above.
file_mode_is() {
  _read_file_permission_bits_or_die "$1"
  [ "$FILE_MODE_BITS" = "$2" ]
}

# A runner directory that is a SYMLINK is refused, before anything is read from
# it or removed inside it.
#
# ``config.sh remove --local`` runs after a ``cd`` into the computed directory,
# and a symlink there points the whole re-registration path at whatever it
# targets: a peer runner's configuration is then removed without its name or
# its busy state ever being consulted (review of hstack#1727). The same is true
# of ``is_configured`` and the environment write -- they would all report on,
# and act on, a directory this script was not asked about.
#
# Refusing rather than resolving: a symlinked runner directory is not a shape
# this script creates, so it is somebody's deliberate arrangement, and the
# right answer is to say what was found and let them decide.
refuse_symlinked_runner_dir() {
  local name="$1" dir="$2" target=""
  [ -L "$dir" ] || return 0
  # The shared label (env lib) carries readlink's status and errno text,
  # unlike the ``readlink ... 2>/dev/null`` it replaces (agent-review MEDIUM).
  target="$(symlink_target_label "$dir")"
  die "runner directory ${dir} for '${name}' is a SYMLINK to ${target}. Everything below -- reading its .runner, rewriting its environment, and 'config.sh remove --local' on the re-registration path -- would act on the target instead, which may be another runner's directory and is not the one this run was asked about. Replace the symlink with a real directory, or point --base-dir at where the runners actually live."
}


# A path this provisioner will create things inside must be a DIRECTORY, or
# absent so it can be created.
#
# Only emptiness was checked, so ``--base-dir`` naming an existing regular file
# previewed CLEAN -- a dry run finds every child path absent and reports a run
# that would work -- and the applied run then died at ``mkdir -p`` (round-28
# review of hstack#1727). Round 29 found the identical hole one level down, at
# ``${BASE_DIR}/${name}``, which is why this takes the path and its NAME rather
# than being written twice: two sites of one rule drift, and the second one took
# a round to notice.
#
# Lives here, with the other refusals, and is therefore asked in BOTH modes.
# That is the whole point: the checks a dry run skips are exactly the ones it
# must not skip, which is the argument this file exists to make.
require_directory_or_absent() {
  local path="$1" what="$2"
  # -e FOLLOWS the link, so a dangling symlink reads as absent, and absent is
  # the branch that passes. A --base-dir pointing at one therefore cleared
  # this check and every child check below it, and the applied run then died
  # at mkdir -p because the link still occupies the path. Absent has to mean
  # nothing is there under EITHER test (agent-review MEDIUM on hstack#1727).
  { [ ! -e "$path" ] && [ ! -L "$path" ]; } || [ -d "$path" ] \
    || die "${what} at ${path} exists and is not a directory, so nothing could be created inside it. Without this check a dry run reports success, because every path it looks for below this one is absent."
}

require_regular_file_or_absent() {
  local path="$1" what="$2" kind="something that is not a regular file" links=""
  if [ -L "$path" ]; then
    die "${what} at ${path} is a SYMLINK, pointing at $(symlink_target_label "$path"). This script owns every byte of that path and writes it in place, so following the link would read or overwrite a file that is not its own. Remove the link deliberately and re-run."
  fi
  [ -e "$path" ] || return 1
  if [ -f "$path" ]; then
    # A regular file is not proof of OWNERSHIP. A hard link is not a pointer to
    # the file the way a symlink is -- it IS the file, under a second name, and
    # ``[ -f ]``, ``[ -L ]`` and ``stat`` on the type all answer exactly as they
    # do for a file this script created. Every write here truncates in place
    # (``printf >``, ``: >``, ``curl -o``), so writing through the second name
    # rewrites the bytes behind the first: a peer runner's ``.path`` linked into
    # this runner's directory is overwritten while provisioning reports success,
    # which is the promise not to touch a peer, broken (round-24 review of
    # hstack#1727). ``install`` replaces the inode instead and would break the
    # link rather than follow it, but the guard cannot know which writer its
    # caller is, so it refuses for all of them.
    _read_hard_link_count_or_die "$path"
  links="$HARD_LINK_COUNT"
    [ "$links" -le 1 ] \
      || die "${what} at ${path} has ${links} names -- it is HARD-LINKED to at least one other path. This script writes that file IN PLACE, so truncating it here would rewrite every other name for the same bytes, including a peer runner's own file if the link was planted. Remove the extra link deliberately and re-run."
    return 0
  fi
  [ ! -d "$path" ] || kind="a DIRECTORY"
  [ ! -p "$path" ] || kind="a FIFO"
  die "${what} at ${path} is ${kind}. Provisioning writes a regular file there; every tool that could be pointed at this path instead reports success having done something else entirely, so this is refused rather than worked around."
}
