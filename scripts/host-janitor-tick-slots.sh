# shellcheck shell=bash
# host-janitor-tick.sh, part 4 of 8: runner-directory identity and the scan for a runner's slot directory.
# Sourced by host-janitor-tick.sh at top level, in file order (split for the size cap, #1489), so it runs in
# that script's shell: same variables, options and traps. Not executable on its own.

slot_runner_identity() {
  # Echo the registration one runner directory claims, as TWO lines: the numeric
  # agent id, then the agent name. FAIL (non-zero, reason on stderr) when the
  # config cannot be read OR carries no usable identity. The shape checks are
  # load-bearing: a readable .runner whose agentName or agentId is absent, empty,
  # or of the wrong type identifies NOTHING, so silently substituting a default
  # (the former ``.get("agentName", "")``) would make it compare unequal to every
  # wanted registration and count as a successful non-match. The caller must be
  # able to tell "this candidate is not the runner" apart from "this candidate
  # could not be asked".
  #
  # The id is read ALONGSIDE the name because an Actions runner name is REUSABLE
  # and a runner directory outlives the registration inside it: removing a runner
  # and registering the same host again leaves the old directory in place while
  # GitHub issues a NEW agentId, so two directories can carry the same agentName
  # and only one of them is the registration the hand-off names.
  #
  # A bool is rejected before the int check because Python makes bool a SUBCLASS
  # of int, so a JSON true would otherwise pass as agent id 1.
  python3 -c 'import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8-sig"))
if not isinstance(data, dict):
    raise SystemExit("runner config is a JSON %s, not an object" % type(data).__name__)
name = data.get("agentName")
if not isinstance(name, str):
    raise SystemExit("agentName is %s, not a string" % type(name).__name__)
if not name:
    raise SystemExit("agentName is present but empty")
agent_id = data.get("agentId")
if isinstance(agent_id, bool) or not isinstance(agent_id, int):
    raise SystemExit("agentId is %s, not an integer" % type(agent_id).__name__)
if agent_id <= 0:
    raise SystemExit("agentId %d is not a positive runner id" % agent_id)
print(agent_id)
print(name)' "$1"
}

slot_count_lines() {
  # Count the non-empty lines of one accumulator. A bash-3.2 accumulator holds
  # its entries as text, and an empty one still yields a single empty line
  # through a here-string, so the emptiness test is per line and never on the
  # whole string.
  local text="$1" line count=0
  while IFS= read -r line; do
    [[ -n "${line}" ]] || continue
    count=$(( count + 1 ))
  done <<< "${text}"
  printf '%s\n' "${count}"
}

slot_candidate_state() {
  # Classify ONE direct child of RUNNERS_ROOT, echoing exactly one of:
  #   runner  - a directory holding a regular .runner config
  #   other   - statted successfully and is definitely NOT a runner directory
  #   unknown - could not be statted at all; the reason goes to stderr
  #
  # This exists because bash answers FALSE from ``[[ -d ]]`` and ``[[ -f ]]`` for
  # BOTH a proven absence and an answer it could not obtain at all (an entry
  # whose parent denies search permission), and the two are not interchangeable:
  # the first rules a candidate OUT of the wanted registration, the second cannot
  # rule it out, so it must make the scan PARTIAL instead of being dropped. With
  # the pair collapsed, one unreadable directory plus one readable match read as
  # a UNIQUE owner and a listener that may hold a different registration could be
  # restarted. A stat that reports its errno separates the two cases; a test
  # operator cannot report one at all.
  #
  # Symlinks are followed, exactly as the pair it replaces did, so a runner
  # directory reached through a link keeps being recognised.
  python3 -c 'import errno, os, stat, sys

def probe(target):
    # (stat, "") when the target exists, (None, "") for a PROVEN absence, and
    # (None, reason) when the answer could not be obtained at all.
    try:
        return os.stat(target), ""
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return None, ""
        return None, "cannot stat %s: %s" % (target, exc.strerror)

def classify(path):
    info, failure = probe(path)
    if failure:
        return "unknown", failure
    if info is None or not stat.S_ISDIR(info.st_mode):
        return "other", ""
    info, failure = probe(os.path.join(path, ".runner"))
    if failure:
        return "unknown", failure
    if info is None or not stat.S_ISREG(info.st_mode):
        return "other", ""
    return "runner", ""

state, reason = classify(sys.argv[1])
if reason:
    sys.stderr.write(reason + "\n")
print(state)' "$1"
}

slot_direct_child_matches() {
  # Print the BASENAME of every DIRECT child of RUNNERS_ROOT whose .runner claims
  # exactly this registration (name AND id), one per line — the basename is what
  # runner-maintain.sh takes.
  #
  # EVERY candidate is read, with no early return on the first hit: the contract
  # is a UNIQUE owner, and stopping at the first match would hand runner-maintain
  # whichever directory the glob happened to reach first out of several claiming
  # the same registration.
  #
  # Returns 2 when at least one candidate could not be READ, could not even be
  # STATTED, or carried no usable identity: the scan is then PARTIAL, and the
  # matches printed so far cannot be claimed to be all of them. Any match found is
  # still printed, so the caller can name it while refusing.
  #
  # The enumeration is THREE patterns, not one, because a plain ``*`` never
  # matches a name beginning with a dot: a real registration installed at
  # ``.actions-runner-1/.runner`` was invisible to this scan, and the DEEP scan
  # filters direct-depth configs out by design, so it was invisible to both and
  # the host was reported not to own a runner it does in fact register. ``.[!.]*``
  # takes the ordinary dot names and ``..?*`` the ones beginning with two dots,
  # while neither can match ``.`` or ``..`` themselves. This is deliberately NOT
  # ``shopt -s dotglob``: that option is process-wide and would also change the
  # globs over the janitor STATE directory, which must keep ignoring dot names —
  # the sweeps stage each hand-off through a dot-prefixed temporary and key their
  # provenance marker on a leading dot precisely so those globs cannot see them.
  # A pattern matching nothing stays literal here (nullglob is off) and is dropped
  # by the classification below as a proven absence, exactly as before.
  local wanted_name="$1" wanted_id="$2" candidate candidate_state identity agent agent_id
  local parse_err rc=0
  parse_err="$(mktemp)"
  for candidate in "${RUNNERS_ROOT}"/* "${RUNNERS_ROOT}"/.[!.]* "${RUNNERS_ROOT}"/..?*; do
    _slot_candidate_match
  done
  rm -f "${parse_err}"
  return "${rc}"
}

# Print the candidate's name when it is a readable runner directory registered as the wanted runner; an
# undecidable one marks the scan partial
# Split out of slot_direct_child_matches for the size cap (#1489) and called in place, so it runs in
# slot_direct_child_matches's scope (one iteration of its loop).
_slot_candidate_match() {
  # An entry PROVEN not to be a runner directory is dropped. One whose state
  # could not be obtained is not: dropping it would let a scan that never saw
  # part of the pool be read as a complete one.
  candidate_state="$(slot_candidate_state "${candidate}" 2>"${parse_err}")" || candidate_state=""
  case "${candidate_state}" in
    other) return 0 ;;
    runner) ;;
    *)
      echo "host-janitor-tick: cannot determine whether ${candidate} is a runner directory ($(tr '\n' ' ' < "${parse_err}")) — it can neither be matched to nor ruled out for runner ${wanted_name} (id ${wanted_id}), so the scan of ${RUNNERS_ROOT} is PARTIAL" >&2
      rc=2
      return 0
      ;;
  esac
  if ! identity="$(slot_runner_identity "${candidate}/.runner" 2>"${parse_err}")"; then
    echo "host-janitor-tick: cannot read a usable identity from ${candidate}/.runner ($(tr '\n' ' ' < "${parse_err}")) — this candidate is UNREADABLE, so it can neither be matched to nor ruled out for runner ${wanted_name} (id ${wanted_id})" >&2
    rc=2
    return 0
  fi
  agent_id="${identity%%$'\n'*}"
  agent="${identity#*$'\n'}"
  [[ "${agent}" == "${wanted_name}" && "${agent_id}" == "${wanted_id}" ]] || return 0
  basename "${candidate}"
  return 0
}


slot_nested_config_paths() {
  # Print the path of every .runner config under RUNNERS_ROOT that lives DEEPER
  # than a direct child, one per line. Returns 2 when the tree could not be
  # walked in full.
  local wanted_name="$1" wanted_id="$2" rc=0
  local deep_configs deep_find_err deep_config deep_rel
  deep_configs="$(mktemp)"
  deep_find_err="$(mktemp)"
  # _work is pruned because it holds the checkouts of every repository the runner
  # has built, and a repository carrying a file named .runner would otherwise be
  # read as a registration of this host. A find that could not read part of the
  # tree exits non-zero, and that is UNDETERMINED ownership, never an absence: a
  # missing or unreadable pool root used to expand to an unmatched glob and read
  # as a clean no-match.
  #
  # This scan needs no per-candidate stat classification of its own: it has no
  # ``[[ -d ]]``/``[[ -f ]]`` prefilter that could collapse a proven absence onto
  # an answer it could not obtain, because every path it considers was PRODUCED
  # by find, and a subtree find could not stat is already reported by the
  # non-zero exit handled right here rather than going silently absent.
  if ! find "${RUNNERS_ROOT}" -name _work -prune -o -name .runner -type f -print \
      >"${deep_configs}" 2>"${deep_find_err}"; then
    echo "host-janitor-tick: cannot scan ${RUNNERS_ROOT} for runner registrations ($(tr '\n' ' ' < "${deep_find_err}")) — whether this host owns runner ${wanted_name} (id ${wanted_id}) is UNDETERMINED, not disproved" >&2
    rc=2
  fi
  while IFS= read -r deep_config; do
    [[ -n "${deep_config}" ]] || continue
    # Path depth relative to the root, taken from the prefix find was given so a
    # trailing slash on the root cannot shift it. One component before the config
    # is a direct child, which the other scan owns; anything with more is out of
    # the remedy address space.
    deep_rel="${deep_config#"${RUNNERS_ROOT}"}"
    deep_rel="${deep_rel#/}"
    case "${deep_rel}" in
      */*/*) printf '%s\n' "${deep_config}" ;;
    esac
  done < "${deep_configs}"
  rm -f "${deep_configs}" "${deep_find_err}"
  return "${rc}"
}

slot_nested_matches() {
  # Print the FULL PATH of every registration claiming this exact name and id
  # that lives DEEPER than a direct child of RUNNERS_ROOT, one per line. Returns
  # 2 when the tree could not be walked in full or a candidate carried no usable
  # identity, exactly as the direct-child scan does.
  #
  # This runs UNCONDITIONALLY, not merely as a fallback when the addressable
  # level came up empty. Two distinct questions are being answered and only the
  # first is about reach: which directory can be handed over (direct children
  # only — runner-maintain.sh rejects an argument carrying a path separator and
  # proves the resolved parent IS the pool root, so one level is its entire
  # address space), and how many directories on this host claim the registration
  # at all. A nested DUPLICATE of a direct child makes the hand-off ambiguous
  # just as a second direct child does, and an ambiguity only looked for when
  # depth one found nothing is an ambiguity never seen on the one path where a
  # listener would actually be restarted.
  local wanted_name="$1" wanted_id="$2" identity agent agent_id candidate rc=0
  local deep_configs deep_config parse_err configs_rc=0
  parse_err="$(mktemp)"
  deep_configs="$(slot_nested_config_paths "${wanted_name}" "${wanted_id}")" || configs_rc=$?
  if [[ "${configs_rc}" -ne 0 ]]; then
    rc=2
  fi
  while IFS= read -r deep_config; do
    [[ -n "${deep_config}" ]] || continue
    candidate="$(dirname "${deep_config}")"
    if ! identity="$(slot_runner_identity "${deep_config}" 2>"${parse_err}")"; then
      echo "host-janitor-tick: cannot read a usable identity from ${deep_config} ($(tr '\n' ' ' < "${parse_err}")) — this candidate is UNREADABLE, so it can neither be matched to nor ruled out for runner ${wanted_name} (id ${wanted_id})" >&2
      rc=2
      continue
    fi
    agent_id="${identity%%$'\n'*}"
    agent="${identity#*$'\n'}"
    [[ "${agent}" == "${wanted_name}" && "${agent_id}" == "${wanted_id}" ]] || continue
    printf '%s\n' "${candidate}"
  done <<< "${deep_configs}"
  rm -f "${parse_err}"
  return "${rc}"
}
