# shellcheck shell=bash
# worktree-claim-classify.sh helper: the time bound and the bounded stderr of the cleanable-paths `git status`
# probe (hstack#6780). Sourced by worktree-claim-classify-trees.sh; not executable on its own.
#
# The release runs that probe while it holds the GLOBAL worktree mutation lock, which every `claim` on the host
# waits on. On 2026-12-20 an unbounded probe of a 1.9 GB tree held it 19 min, and a failed one then held it with
# no end: its refusal `cat` of git's whole stderr blocked on a caller's pipe that nobody drained. So:
#   - the probe runs under a deadline, `worktrees.cleanable_probe_timeout_seconds` in `${REPO}/.hstack.yaml`
#     (default 120; `<PREFIX>_WORKTREE_CLEANABLE_PROBE_TIMEOUT_SECONDS`, then
#     `HSTACK_WORKTREE_CLEANABLE_PROBE_TIMEOUT_SECONDS`, override it); at the deadline ONLY the git process is
#     killed (its pid: never a process group, which could hold the caller) and the reclaim is refused;
#   - git's stderr goes to a log file that is kept, and the caller gets one line naming it plus at most its first
#     2 KB, never an unbounded copy.

DEFAULT_CLEANABLE_PROBE_TIMEOUT_SECONDS=120
CLEANABLE_PROBE_STDERR_EXCERPT_BYTES=2048
# The status the bounded run returns when the deadline fired (GNU timeout's code).
CLEANABLE_PROBE_TIMEOUT_RC=124

# The scalar `worktrees.cleanable_probe_timeout_seconds` as `=<value>` (comments and quotes stripped), or NOTHING
# when the file or the key is absent; the `=` keeps "absent" apart from "present and empty". An inline mapping
# (`worktrees: {...}`) that names the key, or goes on past its line, is refused: this reader cannot parse it, and
# reading it as absent would silently take the default.
_cleanable_probe_yaml_value() {
  [[ -n "${REPO:-}" && -f "${REPO}/.hstack.yaml" ]] || return 0
  awk '
    /^worktrees:[[:space:]]*(#.*)?$/ { in_block = 1; next }
    /^worktrees:[[:space:]]*\{/ && (/cleanable_probe_timeout_seconds/ || !/\}/) {
      print FILENAME ": unsupported inline worktrees mapping, write it as a block: " $0 > "/dev/stderr"
      exit 1
    }
    in_block && /^[^[:space:]#]/ { exit }
    in_block && /^[[:space:]]+cleanable_probe_timeout_seconds:/ {
      line = $0
      sub(/^[[:space:]]+cleanable_probe_timeout_seconds:[[:space:]]*/, "", line)
      sub(/[[:space:]]+#.*$/, "", line)
      gsub(/[[:space:]]+$/, "", line)
      gsub(/^["'"'"']|["'"'"']$/, "", line)
      print "=" line
      exit
    }
  ' "${REPO}/.hstack.yaml"
}

# Print the probe's bound in whole seconds: the environment override, then the .hstack.yaml knob, then the
# default. A value that is not a positive whole number (or an unreadable file) returns 1, naming its source: the
# caller then refuses the reclaim rather than guess a bound.
_cleanable_probe_timeout() {
  local env_name="${repo_env_prefix:-HSTACK}_WORKTREE_CLEANABLE_PROBE_TIMEOUT_SECONDS" value source raw
  value="${!env_name:-${HSTACK_WORKTREE_CLEANABLE_PROBE_TIMEOUT_SECONDS:-}}"
  source="the environment (${env_name} or HSTACK_WORKTREE_CLEANABLE_PROBE_TIMEOUT_SECONDS)"
  if [[ -z "$value" ]]; then
    source="${REPO:-}/.hstack.yaml: worktrees.cleanable_probe_timeout_seconds"
    if ! raw="$(_cleanable_probe_yaml_value)"; then
      echo "worktree-claim: cannot read ${source} (awk exited non-zero; its message is above)." >&2
      return 1
    fi
    value="${raw#=}"
    [[ -n "$raw" ]] || { value="$DEFAULT_CLEANABLE_PROBE_TIMEOUT_SECONDS"; source="the default"; }
  fi
  if [[ ! "$value" =~ ^[1-9][0-9]{0,5}$ ]]; then
    echo "worktree-claim: ${source} must be a positive whole number of seconds (default ${DEFAULT_CLEANABLE_PROBE_TIMEOUT_SECONDS}); got '${value}'." >&2
    return 1
  fi
  printf '%s\n' "$value"
}

# _bounded_probe_exec <seconds> <stdout file> <stderr file> <command...>: run the command with stdin from /dev/null
# and both streams in files (so no pipe can block it), and return its status; at the deadline send SIGTERM to the
# command's OWN pid, SIGKILL 2 s later if it still runs, and return CLEANABLE_PROBE_TIMEOUT_RC. Only that pid is
# signalled: the command shares the caller's process group, so a group signal would reach the release itself.
_bounded_probe_exec() {
  local secs="$1" out="$2" err="$3"
  shift 3
  perl -e '
    my $secs = shift @ARGV;
    my $pid = fork;
    defined $pid or do { print STDERR "bounded probe: fork failed: $!\n"; exit 127 };
    if ($pid == 0) { exec { $ARGV[0] } @ARGV; print STDERR "bounded probe: cannot run $ARGV[0]: $!\n"; exit 127 }
    my $fired = 0;
    $SIG{ALRM} = sub { $fired++; kill($fired == 1 ? "TERM" : "KILL", $pid); alarm 2 if $fired == 1 };
    alarm $secs;
    waitpid($pid, 0);
    my $status = $?;
    alarm 0;
    exit '"$CLEANABLE_PROBE_TIMEOUT_RC"' if $fired;
    exit(($status & 127) ? 128 + ($status & 127) : $status >> 8);
  ' "$secs" "$@" </dev/null >"$out" 2>"$err"
}

# One line naming git's kept stderr log and its size, then at most its first CLEANABLE_PROBE_STDERR_EXCERPT_BYTES:
# a caller that never drains this stderr cannot hold the global lock on a full pipe.
_cleanable_probe_stderr_excerpt() {
  local log="$1" size
  size="$(wc -c <"$log" | tr -d '[:space:]')" || size="unknown"
  echo "worktree-claim: git stderr (${size} bytes) kept in ${log}; its first ${CLEANABLE_PROBE_STDERR_EXCERPT_BYTES} bytes follow:" >&2
  head -c "$CLEANABLE_PROBE_STDERR_EXCERPT_BYTES" "$log" >&2 || echo "worktree-claim: cannot read ${log}" >&2
  echo >&2
}
