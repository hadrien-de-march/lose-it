# shellcheck shell=bash
# The block ``config.sh`` APPENDS to a runner's ``.env``, and the one question
# that decides whether it can be kept.
#
# ``.env`` on disk is TWO things: the bytes this script wrote, and the variables
# ``config.sh`` appended to them afterwards. The stamp beside it records the
# size of the FIRST part, which is what lets the target be checked at all --
# everything past that offset is a block this provisioner neither wrote nor may
# read as a difference.
#
# Rewriting ``.env`` from the source alone therefore DELETED that block. Change
# ``FOO=1`` to ``FOO=2`` in the source and the runner came back without the
# ``LANG`` (and everything else) it had inherited -- silently, because every
# step succeeded, and lastingly, because only a re-REGISTRATION makes
# ``config.sh`` append its block again and the refresh path merely restarts the
# listener (round-22 review of hstack#1727).
#
# Its own carrier because ``provision-runner-env-lib.sh`` was at its 400-line
# cap, and the round before this one paid for a comment by compressing earlier
# comments of its own. Shaving a fourth time to make room for a behaviour fix
# is how the reasoning in a file gets spent on its line count.

# --- the stamp: reading it back ---------------------------------------------
# Moved from ``provision-runner-env-lib.sh`` when round 34 pushed that carrier
# back to its 400-line cap, along the seam this file already draws: it owns
# every function that WRITES a stamp, the first caller below is its own, and
# the shell resolves calls at runtime so source order is unaffected.

# Read the first ``size`` bytes of ``target`` into ``out``, capturing the
# reason on stderr. ONE reader, because the interesting case is a special one
# and history shows it gets special-cased in one caller and forgotten in the
# next: ``head -c 0`` is not "read nothing" on macOS, it is ``head: illegal
# byte count -- 0``, so an empty ``--env-file`` -- which this script accepts --
# made an unguarded reader refuse a perfectly valid refresh (round-4 review of
# hstack#1727, after round 14 fixed the first instance). Returns head's
# status; the caller phrases its own refusal.
read_env_prefix() {
  local target="$1" size="$2" out="$3" err="$4" rc=0
  if [ "$size" -eq 0 ]; then
    : > "$out"
    : > "$err"
    return 0
  fi
  head -c "$size" -- "$target" > "$out" 2>"$err" || rc=$?
  return "$rc"
}

# Does the target still BEGIN with the exact bytes the stamp describes?
env_target_matches_stamp() {
  local target="$1" digest="$2" size="$3" work="" seen="" rc=0 why=""
  work="$(mktemp -d "${TMPDIR:-/tmp}/hstack-runner-envchk.XXXXXX")" || die "could not create a temp directory in ${TMPDIR:-/tmp} to read ${target}."
  read_env_prefix "$target" "$size" "${work}/prefix" "${work}/err" || rc=$?
  if [ "$rc" -ne 0 ]; then
    why="$(tr '\n' ' ' < "${work}/err" | sed 's/[[:space:]]*$//')"
    rm -rf "$work"
    die "could not read ${target} to check it against the recorded environment (head exited ${rc}${why:+: ${why}}). Refusing to report an unreadable runner environment as current."
  fi
  seen="$(_sha256_of_file "${work}/prefix")" || { rm -rf "$work"; die "could not compute a SHA-256 of the first ${size} bytes of ${target}; refusing to report an environment as current on a checksum this run could not compute."; }
  rm -rf "$work"
  [ "$seen" = "$digest" ]
}


# Recover the appended block into ``out``, or refuse.
#
# The offset is trustworthy ONLY while the target's first N bytes still hash to
# the recorded digest. That holds in the case this fix is for -- the SOURCE
# changed, so the target still carries the last thing this script wrote.
#
# It does NOT hold when the TARGET was edited, and an edit that changes the
# prefix LENGTH moves the boundary somewhere no computation here can find:
# splitting at N would splice a fragment of the edit into the runner's
# environment. Refusing there is tempting and wrong -- an edited ``.env`` is
# precisely what this provisioner promises to notice and REPAIR, so a refusal
# would strand the repair behind the damage that triggered it. The rewrite
# therefore proceeds without the block, and says so: this is already an
# accepted outcome here, because ``config.sh`` re-appends its own block at the
# next registration, which is the same bargain ``--adopt-env`` makes for an
# unstamped file. What must never happen silently is the deletion, and it no
# longer does.
# A run that had to rewrite an env file WITHOUT the block config.sh appended is
# DEGRADED, not failed. Refusing would strand the repair behind the damage, so
# the rewrite still happens and every later step still runs; but the run then
# says so on stderr and ends with exit 3, so neither a log scraper reading
# stderr nor an automation reading the status can take it for a clean run
# (DESIGN_CONFLICT on the review of hstack#1727 7b320a6f6, decided in-thread).
# Exit 1 stays "stopped before finishing"; 3 means "finished, but degraded".
PROVISION_EXIT_DEGRADED=3
PROVISION_DEGRADED=0
# Why the last _quiet_env_appended_suffix could not locate the boundary.
ENV_SUFFIX_LOST_REASON=""

warn() { echo "provision-runner-host: WARNING: $*" >&2; }

# The last line of every run that reached the end: the summary, then the exit
# status the degradations above decide.
provision_finish() {
  note "done: $*"
  [ "$PROVISION_DEGRADED" = "0" ] && return 0
  warn "finished DEGRADED: at least one runner was rewritten without the environment config.sh had appended (see the warnings above); it is restored at that runner's next registration. Exiting ${PROVISION_EXIT_DEGRADED}."
  exit "$PROVISION_EXIT_DEGRADED"
}

# rc 0 = <out> holds the block (empty when there is none); rc 2 = the boundary
# cannot be located, <out> is empty and ENV_SUFFIX_LOST_REASON says why.
#
# Split from the warning wrapper below because ``plan_runner_path`` asks this
# same question BEFORE anything is written and in BOTH modes: a locator that
# warned and marked the run degraded would fire on a preview that changes
# nothing, and twice on an applied run.
_quiet_env_appended_suffix() {
  local target="$1" digest_file="$2" out="$3" recorded="" digest="" size=""
  ENV_SUFFIX_LOST_REASON=""
  : > "$out" || die "could not create ${out} to hold the block config.sh appended to ${target}."
  # Nothing recorded, or nothing there: a fresh write, with no block to keep.
  [ -f "$digest_file" ] || return 0
  [ -f "$target" ] || return 0
  # No ADOPT_ENV exit: --adopt-env overrides only an UNSTAMPED target, for which
  # the line above already returns. A stamped block is provable, so it is kept
  # (agent-review HIGH on hstack#1727).
  recorded="$(cat "$digest_file")" \
    || die "could not read ${digest_file} to find where this provisioner's own bytes end in ${target}."
  digest="${recorded%% *}"
  size="${recorded##* }"
  # Refused upstream by ``_refuse_malformed_stamp`` under the same rule; asked
  # again because this is the operand ``$(( size + 1 ))`` reads.
  #
  # It is a SEPARATE read, so the two answers can differ: a sidecar rewritten or
  # truncated between the upstream validation and this one arrives here
  # malformed. Returning 0 silently then took the same exit as "there is no
  # block to keep", so an integrity failure in this provisioner OWN record was
  # indistinguishable from a fresh write -- the runner restarted without the
  # environment config.sh had appended, and every step reported success
  # (round-25 review of hstack#1727).
  if ! is_plain_whole_number "$size"; then
    ENV_SUFFIX_LOST_REASON="${digest_file} records a byte count this run cannot read as a whole number (${size}); it was well-formed when this run validated it, so it changed underneath. The boundary between this provisioner bytes and the block config.sh appends cannot be located, so ${target} is being rewritten from the source WITHOUT that block, which config.sh re-appends at the next registration; until then this runner starts without the environment it had inherited."
    return 2
  fi
  if ! env_target_matches_stamp "$target" "$digest" "$size"; then
    ENV_SUFFIX_LOST_REASON="${target} no longer starts with the bytes ${digest_file} records this provisioner writing, so the boundary between them and the block config.sh appends cannot be located. Rewriting it from the source WITHOUT that block, which config.sh re-appends at the next registration; until then this runner starts without the environment it had inherited."
    return 2
  fi
  tail -c "+$(( size + 1 ))" -- "$target" > "$out" \
    || die "could not read the block config.sh appended past byte ${size} of ${target}; refusing to rewrite it without the environment the runner inherited."
}

# The same question from the path that REWRITES the file, which is where an
# unlocatable boundary is said out loud and the run is marked degraded. The
# OUTCOME is unchanged, because it is the right one: refusing would strand the
# repair behind the damage, as the header explains for an edited target.
env_appended_suffix() {
  local rc=0
  _quiet_env_appended_suffix "$@" || rc=$?
  [ "$rc" -eq 0 ] || { PROVISION_DEGRADED=1; warn "$ENV_SUFFIX_LOST_REASON"; }
  return 0
}


# Record where this provisioner's own bytes end in the target -- WITHOUT
# destroying the record already there if the new one cannot be produced.
#
# ``env_file_stamp "$src" > "$digest_file"`` truncated the sidecar before
# ``env_file_stamp`` had produced a byte, so a source that became unreadable
# between the comparison and the write, or a signal, left an EMPTY stamp behind.
# An empty stamp is not "no stamp": the next run parses it, finds neither a
# digest nor a byte count, and refuses the runner as malformed -- a healthy
# runner turned unprovisionable by a failure in the step that was only meant to
# describe it (round-24 review of hstack#1727).
#
# Staged beside the target rather than in ``$TMPDIR`` so the replacement is a
# same-directory rename, which is atomic; a cross-device ``mv`` is a copy and
# has the same torn-write window this exists to close. ``mktemp`` makes the
# staging path itself, so unlike a fixed ``.new`` sibling there is nothing an
# operator could have pre-aimed at another file, and no guard is needed for it.
record_environment_stamp() {
  local digest_file="$1" stamp="$2" staged=""
  # BEFORE staging, for the reason install_env_file guards its own target:
  # ``mv src dir/`` moves the file INSIDE the directory and exits 0, so the
  # sidecar would never be written while every step reported success.
  require_regular_file_or_absent "$digest_file" "the environment digest sidecar" || :
  staged="$(mktemp "${digest_file}.XXXXXX")" \
    || die "could not create a temp file beside ${digest_file} to stage the environment stamp."
  # The stamp is HANDED IN, already computed from the bytes the caller staged.
  # It used to be derived here from the source file, which meant the record
  # described whatever the source held at THIS moment rather than what was
  # actually written (round-27 review of hstack#1727).
  printf '%s\n' "$stamp" > "$staged" \
    || { rm -f "$staged"; die "could not write the environment stamp to ${staged}; ${digest_file} still holds the last one this run verified, and is left untouched."; }
  mv "$staged" "$digest_file" \
    || { rm -f "$staged"; die "could not record the environment stamp in ${digest_file}; without it the next run cannot tell an edited env file from an appended one."; }
}


# The bytes this provisioner would leave in <target>: the normalised <source> as
# its own half in <prefix_out> (empty name = a temp of its own), and that half
# plus the block config.sh appended -- minus the keys the source now sets -- in
# <planned_out>. <report> 1 warns and marks the run degraded when the appended
# block cannot be located, which is what the INSTALL path must do; 0 is the
# read-only question ``plan_runner_path`` asks before anything is written.
#
# ONE composer, because the check and the install answering it separately is
# precisely how they came to disagree about what would be on disk (r34/r35).
_compose_env_file() {
  local source="$1" target="$2" digest_file="$3" prefix_out="$4" planned_out="$5" report="$6"
  local kept="" own=""
  if [ -z "$prefix_out" ]; then
    own="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envpre.XXXXXX")" || return 1
    prefix_out="$own"
  fi
  kept="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envkeep.XXXXXX")" \
    || { rm -f "$own"; return 1; }
  normalised_env_file "$source" > "$prefix_out" || { rm -f "$kept" "$own"; return 1; }
  if [ "$report" = "1" ]; then
    env_appended_suffix "$target" "$digest_file" "$kept"
  else
    _quiet_env_appended_suffix "$target" "$digest_file" "$kept" || :
  fi
  _compose_env_write "$prefix_out" "$kept" "$planned_out" || { rm -f "$kept" "$own"; return 1; }
  rm -f "$kept" "$own"
}

# The PATH the staged replacement for <target> would give the runner, judged by
# the SAME rule ``plan_runner_path`` applies -- one implementation, because two
# drifted (r34). In a subshell so ``die`` inside the refusal returns here and
# the caller can remove its temp files before stopping.
#
# Usage: _refuse_unusable_planned_env <planned file> <source> <target>
_refuse_unusable_planned_env() {
  local planned="$1" source="$2" target="$3" path="" rc=0 origin=""
  path="$(effective_runner_path "$planned")" || rc=$?
  origin="the environment ${target} is about to be replaced with (${source}, plus the block config.sh appended to it)"
  [ "$rc" -ne 3 ] || origin="the login-shell PATH"
  ( _refuse_unusable_runner_path "$rc" "$path" "$origin" "this runner would get" )
}

# Put the normalised env file in place, atomically and mode 600, WITH the block
# config.sh appended to whatever was there before.
#
# Staged through a temp file because the normalisation is a transformation, and
# ``install`` is what makes the destination appear complete rather than being
# filled in view of a reader (round-11 review of hstack#1727). It lives beside
# ``env_appended_suffix`` because the two are one operation: this function no
# longer copies a file into place, it replaces THIS script's half of a
# two-part file and carries the other half across.
# Inherited records whose KEY the source now sets are DROPPED: the runner
# applies the LAST assignment, so appended after the requested one a stale
# inherited value won (agent-review HIGH on hstack#1727). Other inherited keys
# are kept as they were, and the stamp still covers the source prefix alone.
#
# Both halves are split into records by ``env_records`` -- the same rule
# ``effective_runner_path`` uses -- so a key the runner reads past a lone CR,
# or past the source's BOM, is a key this drops (r35 HIGH). The block is
# written back record-per-line: the runner ignores the separator it used and
# skips the empty records that a CRLF leaves behind, so its ASSIGNMENTS are
# preserved exactly while their spelling is normalised.
#
# Every retained record stays in a FILE end to end: the keys reach awk as a file
# NAMED through ENVIRON, the block arrives on stdin, the result is redirected.
# So no path is an operand -- and no retained VALUE is expanded by the shell. It
# was, into ``filtered``, and ``set -x`` traces an assignment: a refresh under
# ``bash -x`` printed an appended credential as ``+ filtered=TOKEN=...``
# (agent-review HIGH, round 46). A value that only ever lives in a file cannot
# be traced whatever flags the caller's shell carries -- which is the guarantee,
# rather than turning the operator's tracing off.
install_env_file() {
  local source="$1" target="$2" digest_file="$3" staged="" planned=""
  # BEFORE staging: ``install`` into a DIRECTORY exits 0 (round-18 HIGH).
  require_regular_file_or_absent "$target" "the runner environment file" || :
  staged="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-env.XXXXXX")" \
    || die "could not create a temp file to stage ${source}."
  planned="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envnew.XXXXXX")" \
    || { rm -f "$staged"; die "could not create a temp file to hold the replacement for ${target}."; }
  # The SAME composer ``plan_runner_path`` asked, so the bytes validated before
  # this run began writing are the bytes it writes.
  _compose_env_file "$source" "$target" "$digest_file" "$staged" "$planned" 1 \
    || { rm -f "$staged" "$planned"; die "could not build the replacement for ${target} from ${source}."; }
  # THESE bytes, not the ones ``plan_runner_path`` judged: the source is re-read
  # here, and a GitHub state request sits between that judgement and this
  # install on the refresh path. A source rotated to ``PATH=/usr/bin:/bin`` in
  # that window installed clean, restarted clean, and came up online with no
  # ``gh`` on the PATH its jobs would run under (agent-review HIGH on
  # hstack#1727). The staged bytes are judged again and installed verbatim.
  _refuse_unusable_planned_env "$planned" "$source" "$target" \
    || { rm -f "$staged" "$planned"; die "refusing to install ${target}: the environment it would be replaced with is unusable (see above); the previous environment is unchanged."; }
  # Stamped from the staged SOURCE half, before anything else touches it: these
  # are exactly the bytes about to become this script's half of ``$target``, so
  # the record cannot describe a version of the source that was never installed
  # (round-27 review of hstack#1727 -- no ordering of two reads fixes that, only
  # reading once does). Computed BEFORE the install, so a stamp that cannot be
  # produced stops the run with the previous environment and the previous record
  # both in place.
  local stamp=""
  stamp="$(env_bytes_stamp "$staged")" \
    || { rm -f "$staged" "$planned"; die "could not stamp the normalised ${source}; ${target} is unchanged."; }
  install -m "$ENV_FILE_MODE" "$planned" "$target" \
    || { rm -f "$staged" "$planned"; die "could not copy ${source} to ${target}. Refusing to bring a runner online without the environment it was asked for."; }
  rm -f "$staged" "$planned"
  # AFTER the install, so the sidecar never claims a target that was not
  # written; and from the stamp taken above, so it describes what WAS.
  record_environment_stamp "$digest_file" "$stamp"
}


# --- the stamp: producing it -----------------------------------------------
# Moved here from ``provision-runner-env-lib.sh`` when that carrier reached the
# 400-line cap for the fourth time. The seam is the one this file already
# declares: it owns ``record_environment_stamp`` and ``install_env_file``, so
# the functions that PRODUCE a stamp belong beside the one that writes it, and
# the alternative was shortening load-bearing history to pay for a fix again.
#
# Source order is unaffected -- the shell resolves calls at runtime, and
# ``install_env_file`` already called ``env_bytes_stamp`` across this boundary
# in the other direction.

# The stamp of bytes that are ALREADY normalised. Split out of
# ``env_file_stamp`` so the installer can stamp exactly what it is about to
# write instead of re-deriving it from the source afterwards; see
# ``install_env_file`` for why that difference is not cosmetic.
env_bytes_stamp() {
  local body="$1" digest="" size=0
  # No pipelines in either half. Every caller runs this inside a command
  # substitution or on the left of an OR-list, so ``errexit`` is suspended and a
  # lost status becomes an EMPTY field -- a blank digest that later compares
  # equal against another unhashable target (round 14), or a blank length that
  # a later run reads as current (round 17).
  digest="$(_sha256_of_file "$body")" || die "could not compute a SHA-256 of ${body} to stamp it; refusing to record a stamp this run could not compute."
  size="$(wc -c < "$body")" || die "could not measure ${body} to stamp it."
  # Native expansion, not ``| tr``: ``wc -c`` emits spaces and digits, which
  # this strips with no subprocess and therefore no status to lose.
  size="${size//[[:space:]]/}"
  printf '%s %s\n' "$digest" "$size"
}

env_file_stamp() {
  local source="$1" work="" stamp=""
  # STAGED, not captured. ``$(...)`` strips trailing newlines, and the
  # normalised form ends in exactly one -- so the recorded size was one byte
  # short and the digest was of a different string. A target edited to
  # ``FOO=barX`` still matched the seven-byte prefix of ``FOO=bar\n``, so a
  # corrupted runner environment was reported current and never repaired
  # (round-14 review of hstack#1727).
  work="$(mktemp -d "${TMPDIR:-/tmp}/hstack-runner-envstamp.XXXXXX")" || die "could not create a temp directory in ${TMPDIR:-/tmp} to stamp ${source}."
  normalised_env_file "$source" > "${work}/body" || { rm -rf "$work"; die "could not read ${source} to stamp it."; }
  stamp="$(env_bytes_stamp "${work}/body")" || { rm -rf "$work"; die "could not stamp the normalised ${source}."; }
  rm -rf "$work"
  printf '%s\n' "$stamp"
}

# A stamp this run cannot PARSE is not drift, and must not be answered as if
# it were.
#
# ``[ "$recorded" = "$current" ] || return 1`` said "the environment differs"
# for every unequal sidecar -- and a truncated or garbled stamp is unequal to
# everything. So a corrupted integrity record made an applied run rewrite
# ``.env`` and restart the listener, reporting success, on the strength of a
# file it could not read as a stamp at all (round-16 review of hstack#1727).
# "Cannot establish" is a refusal that names the file, exactly as an UNREADABLE
# sidecar and an UNSTAMPED ``.env`` already are; the three states now give the
# same kind of answer instead of two refusals and one guess.
#
# ``--adopt-env`` is deliberately NOT an escape here. It is defined as adopting
# an env file this provisioner has no record of, and a malformed stamp is a
# record that is damaged rather than absent -- the difference is worth an
# operator's eye, so the remedy named below is to remove the sidecar, which
# turns the file into the unstamped case the flag already covers.
_refuse_malformed_stamp() {
  local file="$1" target="$2" recorded="$3" digest="${3%% *}" size="${3##* }"
  # Exactly two space-separated fields: a value with an embedded space is not a
  # stamp this provisioner wrote, whatever its halves look like.
  case "$recorded" in
    *' '*' '* | *' ' | ' '*) _die_malformed_stamp "$file" "$target" "$recorded" ;;
    *' '*) ;;
    *) _die_malformed_stamp "$file" "$target" "$recorded" ;;
  esac
  case "$digest" in
    '' | *[!0-9a-f]*) _die_malformed_stamp "$file" "$target" "$recorded" ;;
  esac
  [ "${#digest}" -eq 64 ] || _die_malformed_stamp "$file" "$target" "$recorded"
  # ``env_file_stamp`` writes ``wc -c``, which never zero-pads, so a padded
  # count is not a stamp this provisioner wrote -- and it is the operand of
  # ``$(( size + 1 ))`` where the suffix is split off, so ``010`` would splice
  # two of THIS script's bytes into the block config.sh appended, and ``08``
  # would abort the shell (round-23 review of hstack#1727).
  is_plain_whole_number "$size" || _die_malformed_stamp "$file" "$target" "$recorded"
}

# One message, so the four malformed shapes cannot drift into four wordings.
_die_malformed_stamp() {
  # Quoted back BOUNDED: an unparseable stamp is diagnosed from its opening
  # bytes, and echoing the rest turns a diagnostic into an exfiltration channel.
  # Second layer -- the symlink itself is refused before the read (round-20).
  local shown="${3:0:120}"
  [ "${#3}" -le 120 ] || shown="${shown}... (truncated; ${#3} bytes total)"
  die "the environment stamp ${1} is malformed: it reads '${shown}', not the '<64 hex digits> <byte count>' that env_file_stamp writes. A stamp this run cannot parse records nothing, so it can report ${2} neither as current NOR as drifted -- and treating it as drift would rewrite ${2} and restart the listener on the strength of an unreadable integrity record. Remove ${1} and re-run with --adopt-env to force-rewrite ${2} from the source, or remove ${2} to provision the environment fresh."
}
