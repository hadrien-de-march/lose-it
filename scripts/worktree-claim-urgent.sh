# shellcheck shell=bash
# worktree-claim: the --urgent claim (hstack#4582). Sourced by worktree-claim-admission.sh; runs in cmd_claim's
# scope and reads its locals (agent, disk_refusal).
#
# OPERATOR RULING 2026-11-19 (relayed by the QTP Execution session, ~11:25 Paris), verbatim, in order: "have the
# floor lowered for urgent tasks", "urgent is the exception not the rule", "when there is money at risk or my
# approval", and for money at risk "examples: accidental trading or machines spawn without limits".
#
# `claim <agent> --urgent <kind>:<what>` lowers the free-space floor for THAT claim only, to
# <PREFIX>_WORKTREE_URGENT_MIN_FREE_GIB / HSTACK_WORKTREE_URGENT_MIN_FREE_GIB (default 10 GiB: a full checkout
# takes about 1.5 GiB, which leaves room for tests). It never raises a lower ordinary floor. The ruling's two kinds
# are the only reasons accepted:
#   * money-at-risk:<what>: accidental or unintended trading (an unprotected or unbooked position, a leg trading
#     when it should not, a blocked exit), or machines spawning without limits (a CI scaler or cloud provisioning
#     creating servers with no cap, any runaway spend);
#   * operator-approved:<quote or reference>: the operator's explicit approval for that task.
# Every other claim keeps <PREFIX>_WORKTREE_MIN_FREE_GIB (default 20), which may be raised but not lowered (below).
# Each urgent admission appends one JSON line (time, repo, agent, kind, reason, free GiB, floors, admitted) to
# <PREFIX>_WORKTREE_URGENT_LOG / HSTACK_WORKTREE_URGENT_LOG (default ~/.hstack/worktree-claim/urgent-claims.jsonl).
# More distinct urgent claims (repo, agent, reason) in one UTC day than <PREFIX>_WORKTREE_URGENT_DAILY_MAX /
# HSTACK_WORKTREE_URGENT_DAILY_MAX (default 3) print a loud warning, so the exception stays visible. A claim that
# retries after a cleanup logs each admission, and the distinct count keeps a retry from counting twice.

DEFAULT_URGENT_MIN_FREE_GIB=10
DEFAULT_URGENT_DAILY_MAX=3
urgent_min_free_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_URGENT_MIN_FREE_GIB"
urgent_log_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_URGENT_LOG"
urgent_daily_max_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_URGENT_DAILY_MAX"
# A GiB floor or a daily bound: a whole number of at most 6 digits, so bash arithmetic on it never wraps
# (review of 61f946dcf: 18446744073709551616 compared as 0).
URGENT_KNOB_PATTERN='^[0-9]{1,6}$'
URGENT_SETTINGS_LOADED=0

# One urgent setting into the variable named $1: the first non-empty of the variables named $2 and $3, else the
# default $4. ``printf -v`` keeps the EXACT value: a command substitution strips trailing newlines, so ``0\n``
# validated as a 0 GiB floor and a log name ending in a newline changed (review of 28017fcb8).
_urgent_setting() {
  local value="${!2:-}"
  [[ -n "$value" ]] || value="${!3:-}"
  [[ -n "$value" ]] || value="$4"
  printf -v "$1" '%s' "$value"
}

# Resolve the urgent knobs when first needed, not when the module is sourced, so it sources on its own (review of
# 61f946dcf).
_urgent_load_settings() {
  [[ "$URGENT_SETTINGS_LOADED" == 1 ]] && return 0
  _urgent_setting URGENT_MIN_FREE_GIB "$urgent_min_free_env_var_name" HSTACK_WORKTREE_URGENT_MIN_FREE_GIB \
    "$DEFAULT_URGENT_MIN_FREE_GIB"
  _urgent_setting URGENT_LOG "$urgent_log_env_var_name" HSTACK_WORKTREE_URGENT_LOG \
    "${HOME}/.hstack/worktree-claim/urgent-claims.jsonl"
  _urgent_setting URGENT_DAILY_MAX "$urgent_daily_max_env_var_name" HSTACK_WORKTREE_URGENT_DAILY_MAX \
    "$DEFAULT_URGENT_DAILY_MAX"
  URGENT_SETTINGS_LOADED=1
}
URGENT_KINDS_HELP="money-at-risk:<what> (accidental trading, or machines spawning without limits) or operator-approved:<quote or reference>"
# The claim's --urgent reason, set by _claim_parse_args; empty for an ordinary claim.
CLAIM_URGENT_REASON=""
# The ordinary floor THIS run resolved (worktree-claim.sh sets MIN_FREE_GIB before sourcing the modules). Assigned
# here, so an inherited variable of the same name never stands in for it (review of d0f2cca42); a module sourced on
# its own has none yet, and the first attempt takes the floor then.
ORDINARY_MIN_FREE_GIB="${MIN_FREE_GIB:-}"

# Take one --urgent reason into CLAIM_URGENT_REASON; $2, when given, is how many arguments were left at --urgent
# (fewer than 2: no reason followed it). Returns 1 having said why for a missing or second --urgent, a kind other
# than the ruling's two, an empty or blank <what>, or a control character.
_claim_take_urgent() {
  local reason="$1" kind="${1%%:*}" detail="${1#*:}"
  if [[ "${2:-2}" -lt 2 ]]; then
    echo "ERROR: worktree-claim: --urgent needs a reason, ${URGENT_KINDS_HELP} (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2
    return 1
  fi
  if [[ -n "$CLAIM_URGENT_REASON" ]]; then
    echo "ERROR: worktree-claim: --urgent given twice; pass one reason (usage: ${CLAIM_USAGE}). Nothing was claimed." >&2
    return 1
  fi
  if [[ "$reason" != *:* || ( "$kind" != "money-at-risk" && "$kind" != "operator-approved" ) \
        || -z "${detail//[[:space:]]/}" || "$reason" == *[[:cntrl:]]* ]]; then
    echo "ERROR: worktree-claim: --urgent takes ${URGENT_KINDS_HELP}, on one line; got '${reason//[[:cntrl:]]/?}'. Urgent is the exception, not the rule: money at risk or the operator's approval only (hstack#4582). Every other claim keeps the ordinary floor. Nothing was claimed." >&2
    return 1
  fi
  CLAIM_URGENT_REASON="$reason"
}

# Set this attempt's floor: the ordinary one, lowered to the urgent floor for an --urgent claim (never raised), and
# say so. Every attempt starts from the ordinary floor, so a retry without the reason cannot keep a lowered one
# (review of d0f2cca42). Returns 1 having said why for a malformed urgent floor or daily bound.
_claim_urgent_floor() {
  ORDINARY_MIN_FREE_GIB="${ORDINARY_MIN_FREE_GIB:-$MIN_FREE_GIB}"
  MIN_FREE_GIB="$ORDINARY_MIN_FREE_GIB"
  [[ -n "$CLAIM_URGENT_REASON" ]] || return 0
  _urgent_load_settings
  if [[ ! "$URGENT_MIN_FREE_GIB" =~ $URGENT_KNOB_PATTERN || ! "$URGENT_DAILY_MAX" =~ $URGENT_KNOB_PATTERN ]]; then
    echo "ERROR: worktree-claim: ${urgent_min_free_env_var_name} and ${urgent_daily_max_env_var_name} (or their HSTACK_ forms) must be whole numbers of at most 6 digits (defaults ${DEFAULT_URGENT_MIN_FREE_GIB} GiB and ${DEFAULT_URGENT_DAILY_MAX} claims a day); got '${URGENT_MIN_FREE_GIB}' and '${URGENT_DAILY_MAX}'. Nothing was claimed." >&2
    return 1
  fi
  if (( 10#$URGENT_MIN_FREE_GIB < 10#$ORDINARY_MIN_FREE_GIB )); then
    MIN_FREE_GIB="$URGENT_MIN_FREE_GIB"
  fi
  URGENT_AUDIT_FLOOR="$MIN_FREE_GIB"  # the floor this attempt selected, for its audit line (review of 00944dc7f)
  echo "worktree-claim: URGENT claim for agent '${agent}' (${CLAIM_URGENT_REASON}): free-space floor $(( 10#$MIN_FREE_GIB )) GiB for this claim only, instead of $(( 10#$ORDINARY_MIN_FREE_GIB )) GiB (hstack#4582)." >&2
}

# The audit line for an urgent admission, then the day's distinct count. Prints "<distinct today> <unreadable lines>".
# It creates the log's directory as configured (a bare file name lives in the current directory; ``..`` is left
# to the filesystem, never collapsed first, review of ceda66be4), ends a last line that lacks its newline first,
# and fails unless it reads its own line back (review of 2dc55d471).
URGENT_APPEND_PY='
import datetime, fcntl, json, os, re, stat, sys, time
log, repo, agent, reason, free_kib, floor, normal, outcome = sys.argv[1:]
os.makedirs(os.path.dirname(log) or os.curdir, exist_ok=True)
now = datetime.datetime.now(datetime.timezone.utc)
row = {"time": now.isoformat(timespec="seconds"), "repo": repo, "agent": agent, "kind": reason.split(":", 1)[0],
       "reason": reason, "free_gib": round(int(free_kib) / 1048576, 1) if free_kib else None,
       "free_kib": int(free_kib) if free_kib else None,
       "floor_gib": int(floor, 10) if re.fullmatch("[0-9]{1,6}", floor) else None,
       "normal_floor_gib": int(normal, 10) if re.fullmatch("[0-9]{1,6}", normal) else None,
       "admitted": outcome == "admitted",
       "outcome": outcome}
# ONE descriptor, opened without blocking and checked to be a regular file, serves the append and the readback:
# a FIFO (or a symlink to one) would block the claim, and a device would swallow the audit (review of ee52ef62d).
# A new log is private to its owner: it holds operator quotes about live financial exposure (review of
# 8b09f8951). An existing log keeps the mode it has.
fd = os.open(log, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o600)
if not stat.S_ISREG(os.fstat(fd).st_mode):
    os.close(fd)
    sys.exit("the urgent-claim log " + log + " is not a regular file")
# Repos share the default log: an exclusive lock covers the tail check, the append and the readback, so two
# writers never both repair a missing final newline (review of 1f22f06d4). Closing the descriptor releases it.
# The wait is bounded: a peer that holds the lock and never releases it (suspended, say) refuses this claim with
# the log named, it never hangs it (review of 843d6173d).
LOCK_WAIT_SECONDS = 10
deadline = time.monotonic() + LOCK_WAIT_SECONDS
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        if time.monotonic() >= deadline:
            os.close(fd)
            sys.exit(f"the urgent-claim log {log} stayed locked by another claim for {LOCK_WAIT_SECONDS} s; nothing was claimed")
        time.sleep(0.05)
class NotAClaim(Exception):
    pass


def claim_of(raw):
    """(the row, its UTC day, (repo, agent, reason)) of one claim row; raises when the row is not one."""
    entry = json.loads(raw.decode("utf-8"))
    # A claim names all four; any other row is damage, never a claim of "None" (review of 6f287ff28).
    fields = [entry.get(key) for key in ("time", "repo", "agent", "reason")] if isinstance(entry, dict) else []
    if len(fields) != 4 or not all(isinstance(value, str) and value for value in fields):
        raise NotAClaim("incomplete row")
    # A claim time is an ISO-8601 instant with its zone that has a UTC day (reviews of ee52ef62d, 2a7e7a3f1).
    try:
        when = datetime.datetime.fromisoformat(fields[0])
        utc_day = when.astimezone(datetime.timezone.utc).date().isoformat() if when.tzinfo else None
    except (ValueError, OverflowError):
        utc_day = None
    if utc_day is None:
        raise NotAClaim("bad time")
    return entry, utc_day, tuple(fields[1:])


day, seen, ours, damaged, first = now.date().isoformat(), set(), False, 0, []
with os.fdopen(fd, "r+b") as handle:
    handle.seek(0, os.SEEK_END)
    if handle.tell() and (handle.seek(-1, os.SEEK_END) or True) and handle.read(1) != b"\n":
        handle.write(b"\n")
    handle.write((json.dumps(row) + "\n").encode("utf-8"))
    handle.flush()
    handle.seek(0)
    # The rows are STREAMED: only the distinct keys of today, the damage count and the first three diagnostics are
    # kept, so the size of the shared history never decides whether a claim completes (review of 8b09f8951).
    for number, raw in enumerate(handle, 1):
        # Damage of ANY kind in one historical row belongs to that row, named in the warning, never to the claim: a
        # RecursionError, a malformed time and an OverflowError each escaped a narrower catch (reviews of 5cf44baaa,
        # ee52ef62d, 2a7e7a3f1). The catch spans the reading of one row only, never the append or the readback check.
        try:
            entry, utc_day, key = claim_of(raw)
        except Exception as error:
            damaged += 1
            first = first if len(first) >= 3 else first + [
                f"line {number}: {error if isinstance(error, NotAClaim) else type(error).__name__}"]
            continue
        ours = ours or entry == row
        if utc_day == day:
            seen.add(key)
if not ours:
    sys.exit("the line just appended does not read back from " + log)
print(len(seen), damaged, "; ".join(first) or "-")
'
_claim_urgent_append() {
  python3 -c "$URGENT_APPEND_PY" "$URGENT_LOG" "$REPO" "$agent" "$CLAIM_URGENT_REASON" "$1" "${URGENT_AUDIT_FLOOR:-}" \
    "$ORDINARY_MIN_FREE_GIB" "$2"
}

# Record an urgent attempt whatever stopped it ($1: the config checks' return code, nonzero = misconfigured, review
# of 61f946dcf; $2: the disk check's, nonzero = unreadable, review of d0f2cca42), and warn past the daily bound.
# Returns 1 having said why when the log cannot be written: the urgent floor is the AUDITED exception; the
# operator's floor override (below) is the only other way to lower it.
_claim_urgent_record() {
  [[ -n "$CLAIM_URGENT_REASON" ]] || return 0
  _urgent_load_settings
  local out count bad outcome=admitted
  if [[ "$1" -ne 0 ]]; then outcome=misconfigured; elif [[ "$2" -ne 0 ]]; then outcome=unreadable
  elif [[ -n "$disk_refusal" ]]; then outcome=refused; fi
  # The free space the admission decision itself read (review of 2dc55d471), never a second reading.
  if ! out="$(_claim_urgent_append "${ADMISSION_FREE_KIB:-}" "$outcome")"; then
    echo "ERROR: worktree-claim: cannot append the urgent claim to the audit log '${URGENT_LOG}' (${urgent_log_env_var_name} moves it). An urgent claim is the audited exception, so nothing was claimed; only the operator lowers the floor otherwise (${floor_override_env_var_name})." >&2
    return 1
  fi
  local where
  read -r count bad where <<< "$out"
  if [[ "$bad" != 0 ]]; then
    echo "WARNING: worktree-claim: ${bad} unreadable line(s) in the urgent-claim log '${URGENT_LOG}' were not counted (${where})." >&2
  fi
  if [[ "$URGENT_DAILY_MAX" =~ $URGENT_KNOB_PATTERN ]] && (( count > 10#$URGENT_DAILY_MAX )); then
    echo "WARNING: worktree-claim: ${count} distinct urgent claims today (UTC) on this host, over ${urgent_daily_max_env_var_name}=$(( 10#$URGENT_DAILY_MAX )). Urgent is the exception, not the rule (hstack#4582): free disk instead (bash ${_wc_entry} clean --auto-safe). Log: ${URGENT_LOG}" >&2
  fi
  return 0
}

# The refusal line that names the flag: the ways an urgent claim lowers the floor, or the floor this one had.
_claim_urgent_refusal_hint() {
  _urgent_load_settings
  if [[ -n "$CLAIM_URGENT_REASON" ]]; then
    echo "  * This was an URGENT claim; its floor was $(( 10#$MIN_FREE_GIB )) GiB (${urgent_min_free_env_var_name}, default ${DEFAULT_URGENT_MIN_FREE_GIB})." >&2
    return 0
  fi
  local effect=""
  # An ordinary claim never validated the urgent knobs: name EVERY malformed one, never evaluate it (reviews of
  # 2dc55d471 and 00944dc7f); and say so when an urgent claim would not lower the floor at all (review of d0f2cca42).
  [[ "$URGENT_MIN_FREE_GIB" =~ $URGENT_KNOB_PATTERN ]] || effect="${urgent_min_free_env_var_name} is malformed as '${URGENT_MIN_FREE_GIB}'"
  [[ "$URGENT_DAILY_MAX" =~ $URGENT_KNOB_PATTERN ]] \
    || effect="${effect:+${effect}, }${urgent_daily_max_env_var_name} is malformed as '${URGENT_DAILY_MAX}'"
  if [[ -n "$effect" ]]; then
    effect="would be refused: ${effect} (each a whole number of at most 6 digits)"
  elif (( 10#$URGENT_MIN_FREE_GIB < 10#$ORDINARY_MIN_FREE_GIB )); then
    effect="lowers the floor to $(( 10#$URGENT_MIN_FREE_GIB )) GiB for that claim"
  else
    effect="would NOT lower the floor: the ordinary one, $(( 10#$ORDINARY_MIN_FREE_GIB )) GiB, is already at or below the urgent one"
  fi
  echo "  * Money at risk or the operator's approval ONLY: claim ${agent} --urgent ${URGENT_KINDS_HELP} ${effect}; every urgent claim is audited in ${URGENT_LOG}. Urgent is the exception, not the rule (hstack#4582)." >&2
}

# A LOWERED ordinary floor is refused (QTP retro F6, QTP#21389): on 2026-11-19 an agent refused for low disk set the
# floor variable to 16 GiB and went on, instead of freeing disk. <PREFIX>_WORKTREE_MIN_FREE_GIB and
# HSTACK_WORKTREE_MIN_FREE_GIB may RAISE the floor; below DEFAULT_MIN_FREE_GIB a claim is refused unless the
# operator's override <PREFIX>_WORKTREE_FLOOR_OVERRIDE / HSTACK_WORKTREE_FLOOR_OVERRIDE reads
# 'operator-approved:<quote or reference>', and each claim that uses it appends one JSON line to
# <PREFIX>_WORKTREE_FLOOR_OVERRIDE_LOG / HSTACK_WORKTREE_FLOOR_OVERRIDE_LOG (default
# ~/.hstack/worktree-claim/floor-overrides.jsonl). Money at risk keeps its own audited route, --urgent.
floor_override_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_FLOOR_OVERRIDE"
floor_override_log_env_var_name="${repo_env_prefix:-HSTACK}_WORKTREE_FLOOR_OVERRIDE_LOG"
FLOOR_OVERRIDE_LOGGED=0
FLOOR_OVERRIDE_APPEND_PY='
import datetime, fcntl, json, os, stat, sys, time
log, repo, agent, variable, floor, configured, reason, claim_id = sys.argv[1:]
os.makedirs(os.path.dirname(log) or os.curdir, exist_ok=True)
row = {"time": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "repo": repo,
       "agent": agent, "variable": variable, "floor_gib": int(floor, 10), "configured_floor_gib": int(configured, 10),
       "reason": reason}
if claim_id:
    row["claim_id"] = claim_id
line = (json.dumps(row) + "\n").encode("utf-8")
# Opened without blocking and checked to be a regular file: a FIFO would hang the claim, a device swallow the line.
# The operator quote is private: a log others can read is refused, never chmod-ed (the caller chose that file).
fd = os.open(log, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NONBLOCK, 0o600)
try:
    mode = os.fstat(fd).st_mode
    if not stat.S_ISREG(mode):
        sys.exit("the floor-override log " + log + " is not a regular file")
    if stat.S_IMODE(mode) != 0o600:
        sys.exit(f"the floor-override log {log} has mode {stat.S_IMODE(mode):04o}, expected 0600; nothing was appended")
    for _attempt in range(50):
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(0.1)
    else:
        sys.exit(f"the floor-override log {log} stayed locked by another writer for 5 s; nothing was appended")
    size = os.fstat(fd).st_size
    if size and os.pread(fd, 1, size - 1) != b"\n":
        sys.exit(f"the floor-override log {log} ends in an unterminated record at byte {size}; nothing was appended")
    # One record per top-level claim: its locked children (a retry after the cleanup, the walk resumed at the next
    # slot) share the claim id, and each would otherwise append the same approval again. Lines are parsed only when
    # the id occurs at all: the log only grows, and every claim with the override reads it.
    history = os.pread(fd, size, 0) if claim_id else b""
    for number, previous in enumerate(history.splitlines(), 1) if json.dumps(claim_id).encode() in history else ():
        try:
            if json.loads(previous).get("claim_id") == claim_id:
                sys.exit(0)
        except (ValueError, AttributeError) as error:
            sys.exit(f"the floor-override log {log} has an invalid record at line {number}: {error}")
    if os.write(fd, line) != len(line):
        sys.exit("a short write to the floor-override log " + log)
finally:
    os.close(fd)
'

# The refusal of a lowered floor: $1 the variable that lowered it, $2 its value, $3 why the override did not pass.
_claim_floor_refusal() {
  echo "ERROR: worktree-claim: $1=$2 lowers the free-space floor below the configured ${DEFAULT_MIN_FREE_GIB} GiB, and $3. A lowered floor is refused (QTP retro F6, QTP#21389). Nothing was claimed." >&2
  local floor_names="$min_free_env_var_name"
  [[ "$floor_names" == HSTACK_WORKTREE_MIN_FREE_GIB ]] || floor_names+=" HSTACK_WORKTREE_MIN_FREE_GIB"
  # Both names: with only the prefixed one unset, a lowered generic one becomes the floor and refuses again.
  echo "  * Before retrying either claim below, restore the configured floor in this shell: unset ${floor_names}" >&2
  echo "  * Free disk instead, per the clean-disk procedure (.claude/commands/clean-disk.md): bash ${_wc_entry:-scripts/worktree-claim.sh} clean --auto-safe, reap merged worktrees, then claim again." >&2
  echo "  * Money at risk or the operator's approval for this task: claim ${agent:-<agent>} --urgent ${URGENT_KINDS_HELP} (audited)." >&2
  echo "  * Only the operator lowers the floor itself: ${floor_override_env_var_name}='operator-approved:<quote or reference>', logged to the floor-override log (${floor_override_log_env_var_name})." >&2
}

# Refuse an ordinary floor below DEFAULT_MIN_FREE_GIB without the operator's override; pass and log it with one.
# Runs after the floor's format check. Checks the ORDINARY floor, so an --urgent attempt's retry is never mistaken
# for a lowered floor. Returns 1 having said why.
_claim_floor_guard() {
  local floor="${ORDINARY_MIN_FREE_GIB:-$MIN_FREE_GIB}" variable="$min_free_env_var_name" override="" log="" detail
  local claim_id
  (( 10#$floor >= 10#${DEFAULT_MIN_FREE_GIB:?} )) && return 0
  [[ -n "${!min_free_env_var_name:-}" ]] || variable="HSTACK_WORKTREE_MIN_FREE_GIB"
  _urgent_setting override "$floor_override_env_var_name" HSTACK_WORKTREE_FLOOR_OVERRIDE ""
  detail="${override#operator-approved:}"
  if [[ -z "$override" ]]; then
    _claim_floor_refusal "$variable" "$floor" "${floor_override_env_var_name} is not set"
    return 1
  fi
  if [[ "$override" != operator-approved:* || -z "${detail//[[:space:]]/}" || "$override" == *[[:cntrl:]]* ]]; then
    _claim_floor_refusal "$variable" "$floor" \
      "${floor_override_env_var_name} must read 'operator-approved:<quote or reference>' on one line, got '${override//[[:cntrl:]]/?}'"
    return 1
  fi
  [[ "$FLOOR_OVERRIDE_LOGGED" == 1 ]] && return 0
  _urgent_setting log "$floor_override_log_env_var_name" HSTACK_WORKTREE_FLOOR_OVERRIDE_LOG \
    "${HOME}/.hstack/worktree-claim/floor-overrides.jsonl"
  # The claim id: the top-level claim's pid and hand-off file, both shared by all its locked children.
  claim_id="${CLAIM_SPLIT_HANDOFF:+${CLAIM_SPLIT_POPULATOR_PID:-}:${CLAIM_SPLIT_HANDOFF}}"
  if ! python3 -c "$FLOOR_OVERRIDE_APPEND_PY" "$log" "${REPO:-}" "${agent:-}" "$variable" "$(( 10#$floor ))" \
      "$(( 10#$DEFAULT_MIN_FREE_GIB ))" "$override" "$claim_id"; then
    echo "ERROR: worktree-claim: cannot append the operator's floor override to '${log}' (${floor_override_log_env_var_name} moves it). A lowered floor is the logged exception, so nothing was claimed." >&2
    return 1
  fi
  FLOOR_OVERRIDE_LOGGED=1
  echo "worktree-claim: OPERATOR FLOOR OVERRIDE for agent '${agent:-}' (${override}): free-space floor $(( 10#$floor )) GiB from ${variable}, instead of ${DEFAULT_MIN_FREE_GIB} GiB; logged to ${log}." >&2
}
