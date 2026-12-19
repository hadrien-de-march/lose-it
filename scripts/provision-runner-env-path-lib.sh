# shellcheck shell=bash
# The PATH half of the runner provisioner: what PATH a runner's jobs will
# really be given, and whether every required tool resolves under it.
#
# Its own carrier because the two questions it answers are one subject and the
# two carriers that held them were both at the fleet's 400-line cap. The seam
# is the one the findings kept drawing: everything here READS an environment
# file and refuses, and nothing here writes one. Sourced, not executed -- it
# relies on the caller for ``die``, ``RUNNER_PATH``, ``ENV_FILE``,
# ``REQUIRED_CLIS``, ``MISSING_CLIS`` and ``_require_safe_runner_path``, and on
# the env and suffix carriers for ``env_file_is_current``, ``ENV_DIGEST_FILE``
# and ``_compose_env_file``. Source order does not matter: the shell resolves
# calls at runtime.

# The ONE rule for turning an environment file's bytes into the RECORDS the
# runner sees, shared as an awk function because its consumers are separate awk
# programs and a rule copied into each is the thing that drifts.
#
# ``File.ReadAllLines`` ends a record at CR, LF or CRLF and CONSUMES a leading
# UTF-8 BOM, so a BOM-prefixed ``PATH=`` and a ``PATH=`` after a lone CR are
# assignments the runner applies and a ``^PATH=`` match over LF-split lines
# cannot see (agent-review HIGH on hstack#1727 r35).
#
# Every consumer runs awk under ``LC_ALL=C``, and that is part of the rule
# rather than a flourish: the BOM is matched as the three BYTES the runner
# detects, and under a UTF-8 locale this awk decodes them into one character
# that the byte pattern no longer matches -- so the guard passed while the BOM
# stayed exactly where it was (measured on this host, awk 20200816).
#
# ``bom`` is 0 for a FRAGMENT of a file -- the block ``config.sh`` appended
# starts mid-file, where those three bytes are part of a value and not a mark.
# Empty records are dropped by ``split`` only where they are empty anyway; the
# runner skips them, and so does every consumer here.
ENV_RECORDS_AWK='
function env_records(text, bom, out,   n) {
  if (bom) sub(/^\357\273\277/, "", text)
  gsub(/\r/, "\n", text)
  return split(text, out, "\n")
}'

# The PATH a runner's jobs actually get from an environment file.
#
# Parsed the way the RUNNER parses it -- actions/runner v2.336.0,
# ``src/Runner.Listener/Program.cs``, ``LoadAndSetEnv`` -- because a check that
# reads the file differently from the program that loads it proves nothing
# about that program:
#   * the LAST assignment counts: the runner calls SetEnvironmentVariable once
#     per line, so a later PATH= overwrites an earlier one;
#   * the value is stored VERBATIM -- nothing is unquoted. This used to strip
#     one surrounding pair of quotes, so ``PATH="/opt/homebrew/bin:/usr/bin"``
#     was validated as two directories and INSTALLED as one whose name begins
#     with a quote: preflight passed and the runner's jobs then resolved
#     nothing (agent-review HIGH on hstack#1727 r34);
#   * an EMPTY value is a REMOVAL, not an absence. The runner passes null to
#     SetEnvironmentVariable, which DELETES the variable, so ``PATH=`` leaves a
#     job with no PATH at all -- where this used to substitute the login PATH
#     and report tools that job cannot reach as present;
#   * a line ends at CR, LF or CRLF and a leading UTF-8 BOM is CONSUMED, both
#     of which come from ``File.ReadAllLines``; the records it yields are the
#     ones ``ENV_RECORDS_AWK`` above produces, and nothing here re-derives
#     them (agent-review HIGH on hstack#1727 r35).
#   * the bytes are ones this parser can MODEL at all -- see
#     ``_env_file_unmodelled_encoding`` below; anything else is status 4, never
#     "sets no PATH" (agent-review HIGH on hstack#1727 r50).
# Status: 0 the file sets a PATH (on stdout), 3 it sets none (the login PATH is
# printed instead), 2 it REMOVES PATH (nothing printed), 1 it could not be read
# (why on stdout, when known),
# 4 it is in an encoding this parser cannot model (the encoding on stdout).
# No ``die`` here: every caller runs this in a command substitution, where a
# ``die`` would exit only that SUBSHELL and leave the run going.
# The file reaches awk on stdin, so its name is never an operand. It is always
# a WHOLE file -- the source, the ``.env`` on disk, or the staged planned file
# whose first bytes are the source's -- which is why the BOM argument is 1: a
# BOM is only a BOM at offset 0 of a file.
# Usage: effective_runner_path <env-file or empty>
effective_runner_path() {
  local file="$1" parsed="" state="" enc="" erc=0
  if [ -n "$file" ] && [ -f "$file" ]; then
    enc="$(_env_file_unmodelled_encoding "$file")" || erc=$?
    # The reason is kept: "could not read" alone sent the operator to the
    # file's permissions when it was the tool reading it that failed.
    [ "$erc" -ne 2 ] || { printf '%s\n' "$enc"; return 1; }
    [ "$erc" -eq 0 ] || { printf '%s\n' "$enc"; return 4; }
    parsed="$(LC_ALL=C awk "$ENV_RECORDS_AWK"'
      { body = body $0 "\n" }
      END {
        n = env_records(body, 1, rec)
        for (i = 1; i <= n; i++) if (rec[i] ~ /^PATH=/) { value = substr(rec[i], 6); found = 1 }
        printf "%s%s", (found ? "set " : "none"), value
      }' < "$file")" || return 1
  fi
  state="${parsed%% *}"
  # An absent file and a file with no PATH= record answer alike: the login PATH.
  [ "$state" = "set" ] || { printf '%s\n' "$RUNNER_PATH"; return 3; }
  parsed="${parsed#set }"
  [ -n "$parsed" ] || return 2
  printf '%s\n' "$parsed"
}

# Does this parser model the file's bytes the way the runner DECODES them?
#
# The runner reads ``.env`` through a .NET StreamReader, which honours a UTF-16
# or UTF-32 byte-order mark and otherwise decodes UTF-8, replacing every invalid
# sequence with U+FFFD. The records above are cut from raw BYTES, so the two
# agree only on valid UTF-8 without NUL: a UTF-16 ``PATH=`` was a record the
# runner applied and ``^PATH=`` never saw, and the login PATH was validated in
# its place (agent-review HIGH on hstack#1727 r50). The class is closed rather
# than enumerated -- anything outside valid NUL-free UTF-8 (an optional UTF-8
# BOM included) is refused; the byte-order marks are only NAMED, for the message.
# Status: 0 modelled; 1 not (what it is on stdout); 2 the file could not be read.
#
# Every tool below reads the FILE itself and answers with a status; no byte of
# the file is ever held in a shell variable or passed as an argument. A capture
# of the whole file as hex put every credential in ``.env`` into a ``bash -x``
# trace in reversible form (agent-review HIGH on hstack#1727 r51), and a status
# dropped inside that capture's pipeline let a NUL-bearing file pass (MEDIUM,
# same round). Any tool failure is status 2 -- a refusal, never "modelled".
_env_file_unmodelled_encoding() {
  local file="$1" rc=0
  _env_file_byte_order_mark "$file" || return $?
  _env_file_has_nul "$file" || rc=$?
  [ "$rc" -ne 1 ] || { printf 'a file containing NUL bytes (UTF-16/UTF-32 without a byte-order mark?)'; return 1; }
  [ "$rc" -eq 0 ] || return 2
  # iconv's STATUS is the verdict, so it is a verdict about the FILE only once
  # iconv is known to answer at all: a missing, non-executable or
  # wrong-architecture iconv also exits non-zero, and read as "not UTF-8" it
  # told the operator to re-save a file with nothing wrong in it (agent-review
  # MEDIUM on hstack#1727 r52). Then 1 is iconv's "invalid input" and anything
  # else is iconv failing -- status 2, like its siblings. Its complaint about
  # the FILE is replaced by the refusal the caller words, naming the file.
  utf8_validator_answers || { printf 'iconv, which checks the file is UTF-8, did not run'; return 2; }
  rc=0
  LC_ALL=C iconv -f UTF-8 -t UTF-8 < "$file" > /dev/null 2>&1 || rc=$?
  case "$rc" in
    0) ;;
    1) printf 'not valid UTF-8 (the runner would decode the invalid bytes as U+FFFD)'; return 1 ;;
    *) printf 'iconv exited %s checking whether the file is UTF-8' "$rc"; return 2 ;;
  esac
}

# Does ``iconv`` validate UTF-8 on THIS host? Asked of a constant, so its own
# error -- "command not found", "Bad CPU type" -- reaches stderr unfiltered and
# no byte of any env file is involved. Preflight asks it too: a dry run is
# where a missing tool must surface, not the applied run.
utf8_validator_answers() {
  printf 'PATH=/usr/bin\n' | LC_ALL=C iconv -f UTF-8 -t UTF-8 > /dev/null
}

# Does the file open with a UTF-16/UTF-32 byte-order mark? Each mark is
# compared by ``cmp`` against the file's first bytes, so only the MARK (a
# constant) is ever in the trace. UTF-32LE is tried before UTF-16LE because
# its mark begins with UTF-16LE's.
# Status: 0 no mark; 1 a mark (its name on stdout); 2 the file could not be read.
_env_file_byte_order_mark() {
  local file="$1" spec="" count="" mark="" name="" rc=0
  for spec in \
    '4 \0000\0000\0376\0377 UTF-32BE (byte-order mark 00 00 FE FF)' \
    '4 \0377\0376\0000\0000 UTF-32LE (byte-order mark FF FE 00 00)' \
    '2 \0376\0377 UTF-16BE (byte-order mark FE FF)' \
    '2 \0377\0376 UTF-16LE (byte-order mark FF FE)'; do
    read -r count mark name <<< "$spec"
    rc=0
    printf '%b' "$mark" | LC_ALL=C cmp -s -n "$count" - "$file" || rc=$?
    case "$rc" in
      0) printf '%s' "$name"; return 1 ;;
      1) ;;
      *) return 2 ;;
    esac
  done
}

# Does the file contain a NUL byte? The file with its NULs deleted is compared
# with the file itself: equal means none. ``tr`` is killed by SIGPIPE (141)
# when ``cmp`` stops at the first difference, which is still an answer; any
# other ``tr`` failure, or ``cmp`` trouble, is not.
# Status: 0 no NUL; 1 NUL present; 2 the file could not be read.
_env_file_has_nul() {
  local file="$1"
  local -a st=()
  # Both branches copy PIPESTATUS, so each member's status is read whether or
  # not ``pipefail`` is on: without it the pipeline's own status is ``cmp``'s,
  # and a failed ``tr`` beside a matching ``cmp`` would read as "no NUL".
  # shellcheck disable=SC2094 # both members only READ the file
  LC_ALL=C tr -d '\000' < "$file" | LC_ALL=C cmp -s - "$file" \
    && st=("${PIPESTATUS[@]}") || st=("${PIPESTATUS[@]}")
  case "${st[0]}:${st[1]}" in
    0:0) return 0 ;;
    0:1 | 141:1) return 1 ;;
    *) return 2 ;;
  esac
}

# Every required tool that does not resolve under ``$1``, into the global
# MISSING_CLIS, which the callers read in this same shell.
_clis_missing_under() {
  local path="$1" cli=""
  MISSING_CLIS=()
  for cli in ${REQUIRED_CLIS+"${REQUIRED_CLIS[@]}"}; do
    _cli_is_executable_on "$cli" "$path" || MISSING_CLIS+=("$cli")
  done
}

# Is <cli> an executable regular FILE in one of <path>'s absolute entries?
#
# The launchd listener execs its jobs with that PATH and nothing else from this
# shell, so ``command -v`` was the wrong oracle: it also answers for functions
# (an exported ``codex`` function passed ``--require-cli codex`` with no codex
# anywhere on the runner's PATH), aliases, keywords and builtins, none of which
# a job inherits (agent-review HIGH on hstack#1727 r50). A relative or empty
# entry names the job's working directory, which is not known here, so it
# resolves nothing.
_cli_is_executable_on() {
  local cli="$1" dir="" candidate=""
  local -a dirs=()
  case "$cli" in "" | */*) return 1 ;; esac
  IFS=: read -r -a dirs <<< "$2"
  for dir in ${dirs[@]+"${dirs[@]}"}; do
    case "$dir" in /*) ;; *) continue ;; esac
    candidate="${dir%/}/${cli}"
    [ -f "$candidate" ] && [ -x "$candidate" ] && return 0
  done
  return 1
}

# Refuse a PATH a runner would really be given and cannot work under.
#
# ONE implementation for the two sites that ask: preflight, about the supplied
# ``--env-file``, and ``register_one``, about the environment this run would
# LEAVE on a runner's disk. They were separate code and they drifted -- the
# per-runner one stopped asking the moment a source was supplied, and neither
# could tell an empty assignment from an absent one (agent-review HIGH on
# hstack#1727 r34).
# Usage: _refuse_unusable_runner_path <effective_runner_path status> <path>
#        <what sets it> <whose PATH it is>
_refuse_unusable_runner_path() {
  local rc="$1" path="$2" origin="$3" subject="$4" where=""
  [ "$rc" -ne 2 ] || die "${origin} sets an EMPTY PATH=, which the runner applies by REMOVING PATH from the environment it hands each job rather than by falling back to the login PATH -- so no job would resolve any tool by name. Give PATH a value, or delete the line so the login PATH stands, then re-run."
  [ "$rc" -ne 4 ] || die "${origin} is ${path}, which the runner decodes and this provisioner cannot model -- so the PATH its jobs would get cannot be checked, and treating the file as setting none would validate the login PATH in its place. Re-save it as UTF-8 (a UTF-8 BOM is fine) and re-run."
  [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || die "could not read the PATH ${origin} sets${path:+ (${path})}."
  # Named here rather than left to the absolute-entry rule below, which would
  # report a quoted PATH as a RELATIVE entry and send the operator looking for
  # a defect that is not the one in the file.
  case "$path" in
    \"*\" | \'*\')
      die "${origin} sets PATH=${path}, and the runner stores that value VERBATIM -- it removes no quotes. The runner's PATH would be a single directory whose name begins with a quote, and no tool would resolve under it. Remove the quotes and re-run."
      ;;
  esac
  if [ "$path" != "$RUNNER_PATH" ]; then
    _require_safe_runner_path "$path" "$origin"
    where=" (PATH=${path}, as ${origin} sets it)"
  fi
  _clis_missing_under "$path"
  [ "${#MISSING_CLIS[@]}" -eq 0 ] \
    || die "these tools do not resolve under the PATH ${subject}${where}: ${MISSING_CLIS[*]}. Install them, or fix ${origin}, then re-run. Registering anyway would produce a runner that reports online and fails every job it accepts."
}

# Will this run REPLACE ${1}/.env?
#
# ONE predicate, read by the PATH check below and by ``write_runner_environment``
# in the env carrier. They used to answer it separately, and the PATH check did
# not answer it at all: with an unchanged, mode-600, correctly stamped ``.env``
# the prefix still matches, so nothing is installed -- and the file the runner
# actually loads is the one ALREADY on disk, appended block included. Judging
# the source's PATH there approved a runner whose effective PATH had no ``gh``
# (agent-review HIGH on hstack#1727 r35).
#
# Evaluated afresh at each site rather than cached in a global, because the
# answer legitimately CHANGES within one run: ``reregister_pruned_runner``
# deletes ``.env`` and its sidecar, after which a rewrite is certain -- and
# BEFORE that deletion the caller says so with <cleared>=1 (review r49).
env_rewrite_is_planned() {
  local dir="$1" cleared="${2:-0}"
  [ -n "$ENV_FILE" ] || return 1
  [ "$cleared" != "1" ] || return 0
  ! env_file_is_current "$ENV_FILE" "${dir}/.env" "${dir}/${ENV_DIGEST_FILE}"
}

# The PATH the environment this run would LEAVE on <dir> sets, and WHAT sets
# it, into PLANNED_RUNNER_PATH and PLANNED_RUNNER_PATH_ORIGIN. The status is
# ``effective_runner_path``'s, so an empty assignment stays distinguishable
# from an absent one all the way to the refusal that names it.
#
# Two cases, and the rewrite decision is what separates them. No rewrite: the
# file the runner loads is the one already on disk, so THAT is what is judged,
# whole -- including the block ``config.sh`` appended, whose later ``PATH=``
# wins over the source's. A rewrite: the planned bytes are staged by the SAME
# composer the installer uses, so the check and the install cannot disagree
# about what will be on disk.
#
# <cleared>=1 is the THIRD case: ``reregister_pruned_runner`` deletes ``.env``
# and its sidecar before rebuilding, so neither the file on disk nor its
# appended block survives. The plan is composed against an ABSENT target --
# exactly what that path installs -- instead of refusing a PATH the
# re-registration was about to discard (agent-review HIGH on hstack#1727 r49).
PLANNED_RUNNER_PATH=""
PLANNED_RUNNER_PATH_ORIGIN=""
plan_runner_path() {
  local dir="$1" cleared="${2:-0}" rc=0 planned="" target="${1}/.env" digest="${1}/${ENV_DIGEST_FILE}"
  local kept="plus the block config.sh appended to it"
  PLANNED_RUNNER_PATH=""
  PLANNED_RUNNER_PATH_ORIGIN="${dir}/.env"
  if [ "$cleared" = "1" ]; then
    target="" digest="" kept="alone: re-registration deletes the block config.sh appended"
    PLANNED_RUNNER_PATH_ORIGIN="the environment ${dir}/.env is rebuilt with at re-registration"
  fi
  if env_rewrite_is_planned "$dir" "$cleared"; then
    planned="$(mktemp "${TMPDIR:-/tmp}/hstack-runner-envplan.XXXXXX")" \
      || die "could not create a temp file in ${TMPDIR:-/tmp} to stage the environment runner at ${dir} would be left with."
    _compose_env_file "$ENV_FILE" "$target" "$digest" "" "$planned" 0 \
      || { rm -f "$planned"; die "could not work out the environment ${dir}/.env would be replaced with."; }
    PLANNED_RUNNER_PATH_ORIGIN="the environment ${dir}/.env would be replaced with (${ENV_FILE}, ${kept})"
    PLANNED_RUNNER_PATH="$(effective_runner_path "$planned")" || rc=$?
    rm -f "$planned"
  else
    PLANNED_RUNNER_PATH="$(effective_runner_path "$target")" || rc=$?
  fi
  [ "$rc" -ne 3 ] || PLANNED_RUNNER_PATH_ORIGIN="the login-shell PATH"
  return "$rc"
}

# The environment this run would LEAVE on one runner's disk, judged before
# anything is written and in BOTH modes.
#
# It used to ask only when NO --env-file was supplied, and only of the ``.env``
# already on disk; then only of the source whenever one was supplied. Both
# halves were wrong for the same reason -- what the runner loads is decided by
# whether this run replaces that file (agent-review HIGHs on hstack#1727 r34
# and r35) -- and ``plan_runner_path`` is the one place that now decides it.
_refuse_clis_missing_under_env() {
  local name="$1" dir="$2" cleared="${3:-0}" rc=0
  plan_runner_path "$dir" "$cleared" || rc=$?
  _refuse_unusable_runner_path "$rc" "$PLANNED_RUNNER_PATH" "$PLANNED_RUNNER_PATH_ORIGIN" \
    "runner '${name}' would get"
}

# The KEY of every record a whole env file on stdin assigns, one per line, read
# by the runner's own record rule. Shared by ``_drop_keys_the_source_sets`` and
# the consumer-root composer (hstack#2065), so "which keys does this file set"
# has one answer however many places ask it.
env_record_keys() {
  LC_ALL=C awk "$ENV_RECORDS_AWK"'
    { body = body $0 "\n" }
    END {
      n = env_records(body, 1, rec)
      for (i = 1; i <= n; i++) { j = index(rec[i], "="); if (j > 1) print substr(rec[i], 1, j - 1) }
    }'
}

# --- dropping the keys the source sets -------------------------------------
# Moved here from ``provision-runner-env-suffix-lib.sh`` when that carrier
# crossed the 400-line cap (round 47 of hstack#1727). The seam is the one
# this file already declares: it OWNS ``ENV_RECORDS_AWK`` and ``env_records``,
# and this function is two ``env_records`` passes over two files -- it decides
# nothing about suffixes or stamps. ``_compose_env_file`` still calls it across
# the carrier boundary; the shell resolves that at runtime, as it already does
# for ``effective_runner_path`` in the other direction.
# Records of $2 whose key the source key list $1 does NOT set, into $3; awk's status
# (2 = the key list could not be read). Split out of _drop_keys_the_source_sets.
# ``getline`` answers -1 for a file it could not READ, and ``> 0`` reads that
# exactly like end-of-file: an unreadable key list left ``seen`` empty or
# partial while awk exited 0, so inherited assignments the source was meant
# to replace survived, and a requested value could be overridden by the one
# it should have displaced (agent-review MEDIUM on hstack#1727). The status
# is kept and a read error is a refusal that names the file. ``exit`` in a
# BEGIN rule still runs END, so the flag is checked there too.
_filter_out_source_keys() {
  local keys="$1" kept="$2" filtered="$3"
  HSTACK_SOURCE_KEY_FILE="$keys" LC_ALL=C awk "$ENV_RECORDS_AWK"'
    BEGIN {
      while ((status = (getline key < ENVIRON["HSTACK_SOURCE_KEY_FILE"])) > 0) seen[key] = 1
      if (status < 0) { unreadable = 1; exit 2 }
    }
    { body = body $0 "\n" }
    END {
      if (unreadable) exit 2
      m = env_records(body, 0, rec)
      for (i = 1; i <= m; i++) {
        j = index(rec[i], "=")
        if (rec[i] != "" && (j < 2 || !(substr(rec[i], 1, j - 1) in seen))) print rec[i]
      }
    }' < "$kept" > "$filtered"
}

_drop_keys_the_source_sets() {
  local staged="$1" kept="$2" keys="" filtered="" rc=0
  keys="$(mktemp "${kept}.keys.XXXXXX")" || return 1
  filtered="$(mktemp "${kept}.new.XXXXXX")" || { rm -f "$keys"; return 1; }
  env_record_keys < "$staged" > "$keys" || { rm -f "$keys" "$filtered"; return 1; }
  _filter_out_source_keys "$keys" "$kept" "$filtered" || rc=$?
  # awk answers 2 for the one failure it can name -- the key list it was handed
  # could not be read -- and the refusal is worded HERE, so the message names
  # the file without awk opening a second output stream of its own.
  if [ "$rc" -eq 2 ]; then
    warn "could not read the source key list ${keys} while dropping the keys the source sets; refusing to plan an environment from a partial key set."
  fi
  [ "$rc" -eq 0 ] || { rm -f "$keys" "$filtered"; return 1; }
  rm -f "$keys"
  mv "$filtered" "$kept" || { rm -f "$filtered"; return 1; }
}
