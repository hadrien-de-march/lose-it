#!/usr/bin/env bash
#
# ci-preflight-sweep.sh — kill stale CI worker subprocesses on the self-
# hosted runner before a fresh job starts.
#
# Surface that triggered this script: hstack#641 — concurrent CI jobs on
# the same Mac were leaking ``codex_own_pr`` worker subprocesses and
# ``bash scripts/codex-own-pr.sh`` invocations from earlier subprocess
# tests, accumulating thousands of orphans that pressured the OS process
# table and the OOM killer SIGKILL'd unrelated bash subprocesses with
# ``-9``. A manual ``ps -ef | grep codex_own_pr | xargs kill`` recovered
# one cycle but the pattern recurred immediately on the next SHA.
#
# Three design rules:
#
#   1. **Conservative.** Only sweep processes:
#         * owned by the current numeric UID (``id -u``),
#         * matching one of a SHORT, NAMED allowlist (codex_own_pr
#           workers, ``codex-own-pr.sh`` wrapper, claude daemon
#           workers),
#         * AND older than ``CI_PREFLIGHT_SWEEP_MIN_AGE_SECONDS``
#           (default: 1800s == 30min).
#
#      The age threshold is intentionally generous — short-lived test
#      subprocesses complete in seconds, the daemon's per-PR child
#      runtime caps below 30min, so anything older is by definition a
#      leak. Increasing the cap costs little; lowering it risks killing
#      a still-running test.
#
#   2. **Argv-positional matching, not joined-cmdline regex.** Earlier
#      versions matched ``ps -o args`` against extended-regex patterns
#      like ``( |^)-m codex_own_pr (run|batch|probe-engine)( |$)``.
#      That regex shape was bypassable: a wrapper such as
#      ``bash -c '... -m codex_own_pr run ...'`` has the literal
#      worker tokens inside its ``-c`` body, so the leading ``( |^)``
#      anchor matched on the space inside the body and the wrapper
#      was wrongly classified as a worker. We now split the ``args``
#      column on whitespace and check the FIRST few argv positions
#      explicitly:
#        * codex_own_pr worker:   argv[0]=python(3.x), argv[1]==``-m``,
#                                 argv[2]==``codex_own_pr``, argv[3]
#                                 in {run, batch, probe-engine}.
#        * codex_own_pr daemon:   argv[3]==``daemon``, argv[4]
#                                 in {start, stop, status, watch, restart}.
#        * codex-own-pr.sh wrap:  argv[0]==bash (basename), argv[1]
#                                 ENDS WITH ``/codex-own-pr.sh``.
#        * claude daemon worker:  argv[0]==claude (basename),
#                                 argv[1]==``--dangerously-skip-permissions``,
#                                 argv[2]==``-p``, and the prompt starts
#                                 with either the claude-daemon slash
#                                 commands (``/own-pr``, ``/own-pr-ci-failed``)
#                                 OR the legacy codex ``--engine claude``
#                                 opener ``Take ownership of PR #... through
#                                 merge.``.
#      A ``bash -c "..."`` invocation has argv[1]==``-c`` and therefore
#      cannot satisfy any of the above checks (which all require
#      argv[1]==``-m`` or argv[1]==a path ending in ``/codex-own-pr.sh``
#      or argv[1]==``--dangerously-skip-permissions``).
#
#   3. **Never kill the long-lived supervisor.** The codex own-pr
#      daemon runs as ``python -m codex_own_pr _daemon-loop --state-dir
#      ...`` and is supposed to live for hours/days. The argv check
#      already excludes it (``_daemon-loop`` is not in the worker
#      subcommand list). Defense in depth: a final ``case`` switch in
#      the kill loop double-checks the joined args and skips anything
#      containing ``_daemon-loop``, ``codex-own-pr-daemon.sh``, or
#      ``claude-own-pr-daemon.sh``.
#
# Output: one ``swept:`` line per killed PID for grep-friendly logs.
# Exit 0 unless the script itself is misconfigured (e.g.
# CI_PREFLIGHT_SWEEP_MIN_AGE_SECONDS not a positive integer) — a failure
# to kill an individual PID (already gone, permission, etc.) is logged
# but not fatal because the goal is harm-reduction, not perfect kill.
#
# Configurable via environment variables:
#
#   CI_PREFLIGHT_SWEEP_MIN_AGE_SECONDS  (default: 1800)
#       Minimum elapsed time before a matched process is killed.
#       Lowering this in tests is the supported way to exercise the
#       script without waiting 30min for a real orphan to age.
#
#   CI_PREFLIGHT_SWEEP_DRY_RUN  (default: empty)
#       When set to ``1``, log "would-sweep:" lines but do not kill.
#
#   CI_PREFLIGHT_SWEEP_LIMIT_TO_PIDS  (default: empty)
#       When set to a comma-separated list of PIDs, ONLY those PIDs are
#       eligible to be killed. Any process whose PID is not in the list
#       is treated as a non-match and silently skipped. Production
#       callers MUST leave this unset (sweeping the whole runner table
#       is the entire point in CI). The tests use this to spawn decoy
#       processes and verify the sweeper kills exactly those decoys
#       without touching same-user codex/claude workers from another
#       agent's PR running concurrently on the shared self-hosted pool.
#       Origin: agent-review HIGH on PR #645 — the test harness was
#       previously running ``threshold=0`` against the whole table.
#
#   CI_PREFLIGHT_JOB_TMPDIR_ROOT  (default: ``$RUNNER_TEMP``)
#       The per-job temp root swept for leaked job TMPDIRs (hstack#1550).
#       Unset with no RUNNER_TEMP (off-runner) skips that sweep visibly; set
#       to a path that is not a directory, or to a SYMLINK, is a loud exit 2,
#       never a clean pass over nothing.
#
#   CI_PREFLIGHT_JOB_TMPDIR_PREFIX  (default: ``hstack-job-``)
#       Name filter for that sweep. Empty is REFUSED — it would match every
#       entry under the root, including the runner's own files.
#
#   CI_PREFLIGHT_JOB_TMPDIR_MIN_AGE_MINUTES  (default: 120)
#       Age floor for that sweep. This is what protects OTHER jobs running
#       concurrently on this shared host, whose directories are minutes old.
#       It may only be RAISED: a value below the hard 60-minute safe floor is
#       refused with exit 2, because ``-mmin +0`` selects anything older than
#       about a minute and would put live scratch directories in the deletion
#       set. Re-asserted at the deletion site, so it holds even if the scan
#       stops applying it. It does NOT protect a job that has been running
#       LONGER than the floor without writing to its TMPDIR; the separate
#       own-TMPDIR exclusion below covers this process's own live directory.
#
#   CI_PREFLIGHT_SWEEP_BUDGET_SECONDS  (default: 300)
#       Wall-clock budget for the two reclaim loops, checked once per row
#       with a bash arithmetic test (no fork). When it runs out the loop
#       STOPS, says exactly how many rows or directories it did not reach,
#       and the script continues to its summary and exits 0. It is a bound,
#       not a wait: on 2026-08-31 this step consumed 2365-2639s of a
#       45-minute lane (hstack#1778), and a sweep that cannot finish inside
#       the lane protects nothing -- the job is killed before a test runs,
#       repeatedly, and the PR that fixes the process leak cannot land
#       because the leak stops every lane. Cutting off and PROCEEDING breaks
#       that circle; failing the step instead would only make the same
#       outage cheaper. The unscanned count is the diagnosis: a healthy host
#       carries about 1,100 rows, the storm carried 10,939. ``0`` is legal
#       and means "reach nothing" -- it is the deterministic way to exercise
#       the cut-off path in tests; production callers MUST leave the default.
#
#   A leaked directory that cannot be removed is reported AND makes the
#   script exit non-zero: a diagnostic alone, under a green exit status, is
#   how the leak stayed invisible in the first place. The same holds one step
#   earlier: a scan whose ``find`` writes to stderr while still exiting 0
#   enumerated an unknown subset of the root, so the sweep was PARTIAL — the
#   summary says so and the script exits 1, because "swept=N failed=0" over an
#   unknown total is the green-over-a-leak shape, not a success.
#
# Tested by ``tests/test_ci_preflight_sweep.py``.

set -euo pipefail

# Bash 4+ floor: ``declare -A`` (associative arrays) used below for the
# ``CI_PREFLIGHT_SWEEP_LIMIT_TO_PIDS`` allowlist needs bash 4. Stock
# macOS ships ``/bin/bash`` 3.2 (frozen on the GPLv2-era release); a
# self-hosted runner whose ``$PATH`` resolves ``bash`` to ``/bin/bash``
# instead of Homebrew's ``/opt/homebrew/bin/bash`` would otherwise hit
# a syntax error AFTER ``set -e`` had armed but BEFORE any process was
# scanned, and the workflow's ``|| true`` (now removed) would silently
# turn that into a green step. Fail loudly with exit 2 so the workflow
# misconfiguration is visible. Origin: agent-review MEDIUM on PR #645.
if (( BASH_VERSINFO[0] < 4 )); then
  echo "ci-preflight-sweep: error: bash 4+ required (current: ${BASH_VERSION}); on macOS install Homebrew bash and ensure /opt/homebrew/bin (or /usr/local/bin on Intel) precedes /bin in PATH" >&2
  exit 2
fi

_min_age_seconds="${CI_PREFLIGHT_SWEEP_MIN_AGE_SECONDS:-1800}"
if [[ ! "$_min_age_seconds" =~ ^[0-9]+$ ]]; then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_SWEEP_MIN_AGE_SECONDS='${_min_age_seconds}' is not a non-negative integer" >&2
  exit 2
fi

_t_start=$SECONDS
_budget_seconds="${CI_PREFLIGHT_SWEEP_BUDGET_SECONDS:-300}"
# The length bound matters for the same reason it does on the tmpdir age knob:
# Bash arithmetic WRAPS, so a digit string past 2^63 would evaluate to a small
# budget and cut the sweep off on its first row.
if [[ ! "$_budget_seconds" =~ ^[0-9]+$ ]] || (( ${#_budget_seconds} > 7 )); then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_SWEEP_BUDGET_SECONDS='${_budget_seconds}' is not a non-negative integer of at most 7 digits" >&2
  exit 2
fi
_budget_seconds=$(( 10#$_budget_seconds ))
_budget_exhausted=0
# The deadline test is pure arithmetic on the SECONDS builtin, so it costs
# nothing per row. A forking check here (date, a python call) would put back
# the per-row fork that hstack#1779 removed, at the exact table size where
# forks fail.
_budget_exhausted_now() {
  (( SECONDS - _t_start >= _budget_seconds ))
}
_report_budget_exhausted() {
  local _what="$1"
  _budget_exhausted=1
  echo "ci-preflight-sweep: warning: BUDGET EXHAUSTED after $(( SECONDS - _t_start ))s (budget=${_budget_seconds}s): ${_what}" >&2
  # A step log line alone is how a leak stays invisible under a green job;
  # the workflow annotation puts it on the run page.
  if [[ -n "${GITHUB_ACTIONS:-}" ]]; then
    echo "::warning title=ci-preflight-sweep budget exhausted::${_what}"
  fi
}

_dry_run="${CI_PREFLIGHT_SWEEP_DRY_RUN:-}"
_user="$(id -u)"

# Optional PID allowlist (test-only). Empty string = no restriction
# (production sweep over the full process table). Non-empty = comma-
# separated list of decimal PIDs; only PIDs in this set are eligible
# to be killed. The sweeper still walks the entire ``ps`` table so the
# regex-bypass tests can prove a hostile pattern would be classified as
# a non-match — but no kill ever lands on a PID outside the allowlist.
_limit_to_pids="${CI_PREFLIGHT_SWEEP_LIMIT_TO_PIDS:-}"
declare -A _allowed_pids=()
if [[ -n "$_limit_to_pids" ]]; then
  IFS=',' read -ra _allowed_pid_list <<<"$_limit_to_pids"
  for _allowed_pid in "${_allowed_pid_list[@]}"; do
    if [[ ! "$_allowed_pid" =~ ^[0-9]+$ ]]; then
      echo "ci-preflight-sweep: error: CI_PREFLIGHT_SWEEP_LIMIT_TO_PIDS contains non-integer entry '${_allowed_pid}'" >&2
      exit 2
    fi
    _allowed_pids[$_allowed_pid]=1
  done
fi

# ---------------------------------------------------------------------------
# Allowlist matcher: positional-argv check (not regex on joined cmdline)
# ---------------------------------------------------------------------------
#
# Match decisions live in this single function so the kill loop stays a
# straight pipeline. Returns 0 (matched) or 1 (no match). On match,
# echoes a short ``kind=...`` token to stdout that the caller logs.
#
# The function takes the FULL args string and re-splits it into a
# positional array. ``read -ra`` splits on default IFS (space/tab),
# which is what ``ps -o args`` gives us — there's no shell quoting to
# worry about because ``args`` is the kernel-stored argv joined with
# spaces, NOT a shell command line. (A ``bash -c "echo hi"`` process
# stores argv as ``['bash', '-c', 'echo hi']``, and ps prints them
# space-joined as ``bash -c echo hi``. Splitting on whitespace gives
# back the original argv positions for the leading entries we care
# about — argv[0..3] — even if the body of ``-c`` contains internal
# whitespace, because we never look past argv[4].)
# The classifier answers in a VARIABLE, not on stdout, because the caller runs
# it once per process-table row.
#
# It used to be `_match_kind="$(_classify_args "$_args")"`, and a command
# substitution forks a subshell. That is one fork PER PROCESS on the runner --
# fine at the ~1,100 processes a healthy host carries, ruinous at the ~11,000 a
# fork storm leaves behind, which is exactly the state this sweep exists to
# clean up. Measured on the shared Mac: the sweep step ran 155-181s at a normal
# table and 2365-2639s (39-44 min) at an inflated one, against a 45-minute job
# ceiling -- so the lane was killed before a single test ran, repeatedly, and
# the PR fixing the process leak could not land because the leak stopped every
# lane (hstack#1778).
#
# The same `ps` call is 0.22-0.42s at ~1,100 processes and 5.18-15.17s at
# ~10,900, so the table read is ~25x; the per-row forking is what turns that
# into a 45-minute step. At the inflated table the host cannot fork at all --
# plain `wc` returns "resource temporarily unavailable" -- so the sweep is
# competing for the very resource it is trying to reclaim.
#
# Nothing about WHICH processes match changes here. The function body is
# untouched except that each answer is assigned rather than echoed.
_CLASSIFY_KIND=""
_classify_args() {
  _CLASSIFY_KIND=""
  local _args="$1"
  local -a _argv
  read -ra _argv <<<"$_args"
  local _arg0="${_argv[0]:-}"
  # Strip the directory part from argv[0] for interpreter matching:
  # ``/opt/homebrew/bin/python3.12`` --> ``python3.12``,
  # ``/usr/local/bin/Python``       --> ``Python``.
  local _arg0_basename="${_arg0##*/}"

  # Each family classifier is called directly (never through a command
  # substitution) and answers in _CLASSIFY_KIND, so the hot loop stays fork-free.
  case "$_arg0_basename" in
    python|python2|python3|python3.[0-9]|python3.[0-9][0-9]|Python|python.exe)
      _classify_python_argv "${_argv[@]}"
      return
      ;;
    bash|sh|zsh)
      _classify_shell_argv "${_argv[@]}"
      return
      ;;
    claude)
      _classify_claude_argv "${_argv[@]}"
      return
      ;;
  esac
  return 1
}

_classify_python_argv() {
  # Python interpreter family. Linux runners: ``python3``,
  # ``python3.12``. macOS Python.app launcher: ``Python``. Consumer
  # venvs: ``python`` (bare). The check requires argv[1]==``-m`` AND
  # argv[2]==``codex_own_pr`` AND argv[3] in the named worker set —
  # so a ``python -c '... -m codex_own_pr run ...'`` invocation
  # cannot match (its argv[1] is ``-c``, not ``-m``).
  local _arg1="${2:-}" _arg2="${3:-}" _arg3="${4:-}" _arg4="${5:-}"
  if [[ "$_arg1" == "-m" ]] && [[ "$_arg2" == "codex_own_pr" ]]; then
    case "$_arg3" in
      run|batch|probe-engine)
        _CLASSIFY_KIND="codex_own_pr_worker"
        return 0
        ;;
      daemon)
        case "$_arg4" in
          start|stop|status|watch|restart)
            _CLASSIFY_KIND="codex_own_pr_daemon_cmd"
            return 0
            ;;
        esac
        ;;
    esac
  fi
  return 1
}

_classify_shell_argv() {
  # ``bash <path>/codex-own-pr.sh ...`` — the wrapper invocation.
  # Reject ``bash -c <body>``: argv[1]==``-c`` (or any other flag)
  # is not the wrapper invocation. The wrapper has argv[1] equal
  # to the script path, which must end in ``/codex-own-pr.sh``
  # (NOT ``/codex-own-pr-daemon.sh`` — the supervisor wrapper).
  case "${2:-}" in
    */codex-own-pr.sh)
      _CLASSIFY_KIND="codex_own_pr_wrapper"
      return 0
      ;;
    # Bare relative form: the supervisor and tests usually pass
    # an absolute path so this branch is mostly defensive.
    codex-own-pr.sh)
      _CLASSIFY_KIND="codex_own_pr_wrapper"
      return 0
      ;;
  esac
  return 1
}

_classify_claude_argv() {
  # ``claude --dangerously-skip-permissions -p ...`` has TWO
  # supported own-pr worker prompt families:
  #
  #   1. Claude daemon slash-commands:
  #        ``/own-pr <pr>``
  #        ``/own-pr-ci-failed <pr> ...``
  #   2. Legacy codex ``--engine claude`` opener rendered by
  #      ``templates/scripts/legacy/codex-own-pr.sh.bak``:
  #        ``Take ownership of PR #<n> through merge.``
  #
  # Argv[1] MUST be the literal flag, so a parent shell whose body
  # merely contains the flag string cannot match (that shell has
  # argv[0]==bash, not claude). For slash-commands we require exact
  # equality on argv[3] to avoid the prior false positive where the
  # prefix match ``/own-pr*`` swept unrelated prompts like
  # ``/own-private cleanup``. For the legacy codex path we match the
  # full leading token sequence through ``merge.`` and require the
  # PR token to be ``#[0-9]+`` so an unrelated natural-language
  # prompt starting with ``Take`` does not get swept. Multi-line
  # legacy prompts stay on the same path: macOS ``ps`` renders the
  # newline after ``merge.`` as the literal token suffix
  # ``\012...``, so argv[9] is either exactly ``merge.`` (single
  # line) OR starts ``merge.\012`` (multi-line prompt body). Origin:
  # agent-review MEDIUM on PR #645, PR #648 round-3, PR #648 head
  # 99417c2, and PR #648 head 4e02b48.
  local _arg1="${2:-}" _arg2="${3:-}" _arg3="${4:-}" _arg4="${5:-}" _arg5="${6:-}"
  local _arg6="${7:-}" _arg7="${8:-}" _arg8="${9:-}" _arg9="${10:-}"
  if [[ "$_arg1" == "--dangerously-skip-permissions" ]] \
     && [[ "$_arg2" == "-p" ]] \
     && {
          [[ "$_arg3" == "/own-pr" ]] \
          || [[ "$_arg3" == "/own-pr-ci-failed" ]] \
          || {
               [[ "$_arg3" == "Take" ]] \
               && [[ "$_arg4" == "ownership" ]] \
               && [[ "$_arg5" == "of" ]] \
               && [[ "$_arg6" == "PR" ]] \
               && [[ "$_arg7" =~ ^#[0-9]+$ ]] \
               && [[ "$_arg8" == "through" ]] \
               && [[ "$_arg9" == "merge." || "$_arg9" == 'merge.\012'* ]]
             }
        }; then
    _CLASSIFY_KIND="claude_daemon_worker"
    return 0
  fi
  return 1
}

# ---------------------------------------------------------------------------
# Match + kill loop
# ---------------------------------------------------------------------------

_swept_count=0
_skipped_too_young=0
_skipped_supervisor=0
_skipped_not_in_allowlist=0

# ``ps -axwwo etime=,pid=,uid=,args=`` on macOS prints elapsed-time
# (``[[dd-]hh:]mm:ss``), PID, numeric UID, and the FULL command line with no
# header row. ``-axww`` = all processes, wide+wide format so the args
# column doesn't truncate (default truncates at terminal width, which on
# a CI runner can be 80 cols and would silently miss long worker
# invocations). The ``-o ...=`` syntax (trailing ``=``) suppresses
# column headers — important because the loop below treats every line as
# data.
#
# We capture ps output to a variable (with stderr merged into stdout)
# BEFORE the loop runs, so a non-zero ps exit code propagates as a
# fatal preflight error instead of being silently swallowed by the
# now-removed ``2>/dev/null || true`` on the process substitution.
# Origin: agent-review MEDIUM on PR #648 — if ``ps`` was option-
# incompatible (e.g. a runner whose ``ps`` is procps-style instead of
# BSD-style) or transiently failed (e.g. /proc unmounted), the sweep
# emitted a happy-path ``swept=0`` summary and the workflow stayed
# green without ever scanning the process table.
_ps_stderr_tmp="$(mktemp)" || {
  echo "ci-preflight-sweep: error: mktemp failed; cannot capture ps stderr" >&2
  exit 2
}
_ps_rc=0
_t_ps_start=$SECONDS
_ps_output="$(ps -axwwo "etime=,pid=,uid=,args=" 2>"$_ps_stderr_tmp")" || _ps_rc=$?
_t_ps=$(( SECONDS - _t_ps_start ))
# Read the captured ps stderr LOUDLY: a tempfile-read failure here means
# we cannot tell the operator what ps actually said, which defeats the
# whole "fail-loud on ps trouble" guarantee. Capture cat's own rc and
# diagnostic stderr into a sibling tempfile, then surface explicitly
# instead of swallowing via ``2>/dev/null || true`` (round-2 MEDIUM on
# PR #648).
_ps_stderr_err_tmp="$(mktemp)" || {
  echo "ci-preflight-sweep: error: mktemp failed; cannot capture ps stderr-read diagnostics" >&2
  exit 2
}
_ps_stderr_read_rc=0
_ps_stderr="$(cat "$_ps_stderr_tmp" 2>"$_ps_stderr_err_tmp")" || _ps_stderr_read_rc=$?
_ps_stderr_read_err="$(cat "$_ps_stderr_err_tmp" 2>/dev/null || printf '<unreadable diagnostic file>')"
rm -f "$_ps_stderr_tmp" "$_ps_stderr_err_tmp"
if [[ "$_ps_stderr_read_rc" -ne 0 ]]; then
  echo "ci-preflight-sweep: error: failed to read captured ps stderr from tempfile (rc=${_ps_stderr_read_rc}): ${_ps_stderr_read_err:-no diagnostic emitted}. Refusing to proceed without a complete diagnostic chain — operator must inspect runner /tmp filesystem permissions before re-running." >&2
  exit 2
fi
if [[ "$_ps_rc" -ne 0 ]]; then
  echo "ci-preflight-sweep: error: 'ps -axwwo etime=,pid=,uid=,args=' exited rc=${_ps_rc}; refusing to emit a happy-path summary without having scanned the process table" >&2
  if [[ -n "$_ps_stderr" ]]; then
    echo "ci-preflight-sweep: ps stderr was:" >&2
    printf '%s\n' "$_ps_stderr" >&2
  else
    echo "ci-preflight-sweep: ps stderr was empty (probably option incompatibility — BSD vs procps; this script targets macOS BSD ps)" >&2
  fi
  exit 2
fi
# A successful ps with empty output is impossible on a healthy runner
# — the sweep script's own bash + ps + python subprocess must appear
# in the table. An empty stdout with rc=0 means ps was shadowed by a
# stub, the runner has a /proc-style filter inverted, or some other
# misconfiguration that defeats the whole "fail-loud on ps trouble"
# guarantee. Exit 2 so CI fails loud (round-3 MEDIUM on PR #648).
if [[ -z "$_ps_output" ]]; then
  echo "ci-preflight-sweep: error: ps returned 0 lines (rc=0 but empty stdout). A valid process table MUST contain at least the sweep's own bash/ps/python subprocesses; an empty result means ps is shadowed, broken, or filtered. Refusing to emit a happy-path swept=0 summary." >&2
  exit 2
fi

# The row count is reported whether or not the budget runs out: it is the one
# number that distinguishes a slow sweep from an inflated table.
mapfile -t _ps_lines <<<"$_ps_output"
_ps_rows=${#_ps_lines[@]}
_rows_scanned=0
_t_loop_start=$SECONDS

while IFS= read -r _line; do
  if _budget_exhausted_now; then
    _report_budget_exhausted "the process-table loop stopped having scanned ${_rows_scanned} of ${_ps_rows} rows; $(( _ps_rows - _rows_scanned )) rows were NOT scanned and any leaked worker among them is still running. The row count is the diagnosis: a healthy host carries about 1,100, the 2026-08-31 storm carried 10,939 (hstack#1778)"
    break
  fi
  _rows_scanned=$((_rows_scanned + 1))
  # Parse the line: ``etime pid uid args...``.
  # ``etime`` formats: ``ss``, ``mm:ss``, ``hh:mm:ss``, ``dd-hh:mm:ss``.
  # Use ``read -r`` with field splitting on whitespace.
  read -r _etime _pid _puser _args <<<"$_line"
  if [[ -z "${_pid:-}" || -z "${_args:-}" ]]; then
    continue
  fi
  # Numeric ownership avoids truncated ps usernames and stale inherited USER.
  # Every foreign UID remains excluded before argv matching or signalling.
  if [[ "$_puser" != "$_user" ]]; then
    continue
  fi
  # PID sanity: must be a positive integer.
  if [[ ! "$_pid" =~ ^[0-9]+$ ]] || [[ "$_pid" -le 1 ]]; then
    continue
  fi

  # Match against the allowlist via positional-argv classifier.
  if ! _classify_args "$_args"; then
    continue
  fi
  _match_kind="$_CLASSIFY_KIND"

  # Defense in depth: even if a future allowlist entry accidentally
  # matches the supervisor, refuse to kill it. ``_daemon-loop`` is the
  # canonical long-lived process name; ``-daemon.sh`` wrappers are the
  # bash supervisors. (Both are NEVER ephemeral CI test artifacts.)
  case "$_args" in
    *"_daemon-loop"*|*"codex-own-pr-daemon.sh"*|*"claude-own-pr-daemon.sh"*)
      _skipped_supervisor=$((_skipped_supervisor + 1))
      continue
      ;;
  esac

  # Convert etime to seconds. macOS ``ps`` formats:
  #   ``ss``           --> 0:0:ss
  #   ``mm:ss``        --> 0:mm:ss
  #   ``hh:mm:ss``     --> hh:mm:ss
  #   ``dd-hh:mm:ss``  --> days*86400 + hh:mm:ss
  #
  # The ``... || { warn; continue }`` BELOW is a PER-PID skip inside
  # the process-table loop: if etime for ONE pid can't be parsed (e.g.
  # a transient ``ps`` truncation race), the sweep logs a warning to
  # stderr and moves to the next pid. It is NOT a sweep-level failure
  # mask — that path is at L268-281 above, where a non-zero ``ps``
  # exit captures stderr and ``exit 2``s loudly without falling
  # through. Both behaviors are deliberate and tested.
  age_seconds="$(python3 - "$_etime" <<'PY'
import sys
raw = sys.argv[1].strip()
days = 0
if "-" in raw:
    days_str, raw = raw.split("-", 1)
    days = int(days_str)
parts = raw.split(":")
h = m = s = 0
if len(parts) == 1:
    s = int(parts[0])
elif len(parts) == 2:
    m = int(parts[0]); s = int(parts[1])
elif len(parts) == 3:
    h = int(parts[0]); m = int(parts[1]); s = int(parts[2])
else:
    sys.exit(99)
print(days * 86400 + h * 3600 + m * 60 + s)
PY
  )" || {
    echo "ci-preflight-sweep: warning: failed to parse etime='${_etime}' for pid=${_pid}; skipping" >&2
    continue
  }
  if [[ ! "$age_seconds" =~ ^[0-9]+$ ]]; then
    continue
  fi
  if [[ "$age_seconds" -lt "$_min_age_seconds" ]]; then
    _skipped_too_young=$((_skipped_too_young + 1))
    continue
  fi

  # PID-allowlist guard (test hermeticity). When the operator/test set
  # ``CI_PREFLIGHT_SWEEP_LIMIT_TO_PIDS``, every match that isn't in
  # that set is silently skipped — no kill, no log line that would
  # leak a sibling PID through. This keeps the test deterministic on
  # the shared self-hosted pool: only the test's own decoys are ever
  # signaled, even if a same-user codex/claude worker from another
  # PR's CI is older than the threshold and matches the allowlist.
  if [[ -n "$_limit_to_pids" ]] && [[ -z "${_allowed_pids[$_pid]:-}" ]]; then
    _skipped_not_in_allowlist=$((_skipped_not_in_allowlist + 1))
    continue
  fi

  # All guards passed — sweep.
  if [[ -n "$_dry_run" ]]; then
    echo "ci-preflight-sweep: would-sweep: pid=${_pid} age=${age_seconds}s kind=${_match_kind} args='${_args}'"
    continue
  fi
  if kill "$_pid" 2>/dev/null; then
    echo "ci-preflight-sweep: swept: pid=${_pid} age=${age_seconds}s kind=${_match_kind} args='${_args}'"
    _swept_count=$((_swept_count + 1))
  else
    # Couldn't signal — process exited between ps and kill, or we lack
    # permission. Either way, not a fatal preflight error.
    echo "ci-preflight-sweep: warning: kill failed for pid=${_pid} (already exited or no permission)" >&2
  fi
done <<<"$_ps_output"
_t_loop=$(( SECONDS - _t_loop_start ))

echo "ci-preflight-sweep: summary: swept=${_swept_count} skipped_too_young=${_skipped_too_young} skipped_supervisor=${_skipped_supervisor} skipped_not_in_allowlist=${_skipped_not_in_allowlist} threshold=${_min_age_seconds}s process_table_rows=${_ps_rows} rows_scanned=${_rows_scanned}"

# ── Leaked per-job TMPDIR directories (hstack#1550) ─────────────────────
#
# ci.yml gives every job an isolated TMPDIR at
# ``${RUNNER_TEMP}/<prefix>-<run_id>-<attempt>-<lane>`` so a bare ``mktemp``
# cannot escape the job scope (hstack#1463). Nothing removed it afterwards.
#
# This sweep is the whole cleanup, deliberately, and NOT an ``if: always()``
# teardown step in the workflow. A teardown is tied to the job, which sounds
# stronger and is weaker where it matters: it does not run when the runner
# process is killed or the job is SIGKILLed — the exact case that leaks — and
# it can never reclaim what has ALREADY leaked. A host-side age-gated sweep
# covers both, and bounds accumulation at one age window instead of letting it
# grow without limit. Measured on 2026-07-28: 1038 such
# directories on one runner, 17.4 GB, oldest 13 days, on a data volume at
# 100% with 4.2 GiB free. The failure does not announce itself as "disk
# full" — it presents as `git clone: No space left on device` inside
# unrelated tests, an ENOTEMPTY npm install, and a lane that sits 24 minutes
# at 17%, all of which re-run green in isolation and read as flakiness.
#
# The sweep is NAME-scoped and AGE-scoped, and must stay both. A blanket
# ``_work/_temp`` wipe would delete the live job's own scratch plus
# ``_runner_file_commands`` and the per-step ``*.sh`` files the runner itself
# owns. The age floor is what protects CONCURRENT jobs: their directories are
# minutes old, the default floor is two hours, and jobs here finish well under
# 45 minutes. The floor may only be raised — a value below the hard 60-minute
# safe floor is refused, because at ``-mmin +0`` the live scratch of every job
# older than about a minute enters the deletion set. Age is an INFERENCE about
# liveness, though, and it is wrong in one direction that matters: a job
# running longer than the floor without writing to its TMPDIR looks leaked. So
# this process's OWN TMPDIR is excluded by identity at the deletion site,
# independently of any age reasoning.
# ``${VAR-default}``, NOT ``${VAR:-default}``: with the colon an
# explicitly-EMPTY prefix falls back to the default, so the emptiness
# refusal below could never fire and the knob would silently ignore what
# the operator set. Without it, unset takes the default and set-but-empty
# survives to be refused.
_job_tmp_prefix="${CI_PREFLIGHT_JOB_TMPDIR_PREFIX-hstack-job-}"
_job_tmp_min_age_minutes="${CI_PREFLIGHT_JOB_TMPDIR_MIN_AGE_MINUTES:-120}"
_job_tmp_root="${CI_PREFLIGHT_JOB_TMPDIR_ROOT:-${RUNNER_TEMP:-}}"
# Normalise trailing slashes ONCE so the deletion-site parent comparison below
# can be an exact string equality against dirname output rather than a glob.
while [[ "$_job_tmp_root" == */ && "$_job_tmp_root" != "/" ]]; do
  _job_tmp_root="${_job_tmp_root%/}"
done
# The hard floor UNDER the configurable floor (hstack#1570 review HIGH). The
# knob may only RAISE the age floor. An integer check alone accepts 0, and
# ``find -mmin +0`` selects everything older than roughly one minute — which on
# this shared host is the LIVE scratch directory of every job that started more
# than a minute ago, this one included once preflight is a minute in. Deleting a
# live TMPDIR destroys work in flight and is strictly worse than the leak this
# sweep reclaims, so a floor below the longest plausible job runtime (jobs here
# finish well under 45 minutes) is refused rather than honoured.
_JOB_TMPDIR_SAFE_MIN_AGE_MINUTES=60
if [[ ! "$_job_tmp_min_age_minutes" =~ ^[0-9]+$ ]]; then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_JOB_TMPDIR_MIN_AGE_MINUTES='${_job_tmp_min_age_minutes}' is not a non-negative integer" >&2
  exit 2
fi
# The regex accepts a LEADING ZERO, and Bash arithmetic then reads it as octal:
# 08 is not valid octal, so the (( )) below raises "value too great for base"
# -- and inside an `if` condition `set -e` does NOT abort, so the script sails
# on with the cutoff unset. `find -mmin +` then used an EIGHT minute age and
# could delete the scratch of jobs running right now, which is the precise
# outcome the safe floor exists to prevent (review of hstack#1570).
#
# A length bound first, because arithmetic WRAPS: a digit string past 2^63
# evaluates to some small number and would slip under the floor the same way.
if (( ${#_job_tmp_min_age_minutes} > 7 )); then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_JOB_TMPDIR_MIN_AGE_MINUTES='${_job_tmp_min_age_minutes}' is implausibly large; refusing rather than letting Bash arithmetic wrap it into a small cutoff" >&2
  exit 2
fi
_job_tmp_min_age_minutes=$(( 10#$_job_tmp_min_age_minutes ))

if (( _job_tmp_min_age_minutes < _JOB_TMPDIR_SAFE_MIN_AGE_MINUTES )); then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_JOB_TMPDIR_MIN_AGE_MINUTES='${_job_tmp_min_age_minutes}' is BELOW the hard safe floor of ${_JOB_TMPDIR_SAFE_MIN_AGE_MINUTES} minutes; at that age the scan would select the live scratch directories of jobs running right now on this shared host (with 0, 'find -mmin +0' matches anything older than about a minute). The knob may raise the floor, never lower it below the safe floor" >&2
  exit 2
fi
# An empty prefix would turn the name filter into ``*`` and match every entry
# under the temp root, including the runner's own files. Refuse rather than
# sweep with a filter that does not filter.
if [[ -z "$_job_tmp_prefix" ]]; then
  echo "ci-preflight-sweep: error: CI_PREFLIGHT_JOB_TMPDIR_PREFIX is empty; a blank prefix would match every entry under the temp root, including the runner's own _runner_file_commands and per-step scripts" >&2
  exit 2
fi
# This process's OWN live TMPDIR, resolved to a physical path, so the deletion
# site can exclude it by IDENTITY rather than by inferring liveness from age.
# ci.yml exports TMPDIR as the per-job directory, so on a runner this is exactly
# the live scratch of the job preflight is running inside. Age does not settle
# it: today this directory keeps a fresh mtime only because the script's own
# mktemp calls happen to land inside it — an implementation accident, not a
# guarantee, and one that a future TMPDIR-independent mktemp would silently
# remove. Identity is not an accident, so it is what the exclusion uses.
# ``cd -P``/``pwd -P`` on both sides makes the comparison immune to a symlinked
# or non-normalised TMPDIR, which a string compare would miss.
_job_tmp_self=""
if [[ -n "${TMPDIR:-}" && -d "${TMPDIR}" ]]; then
  _job_tmp_self="$(cd -P -- "${TMPDIR}" && pwd -P)" || {
    echo "ci-preflight-sweep: error: TMPDIR='${TMPDIR}' is a directory but could not be resolved to a physical path, so the sweep cannot prove a candidate is not this job's own live scratch directory; refusing to sweep rather than deleting on an unproven identity" >&2
    exit 2
  }
fi
_t_tmp_start=$SECONDS
_tmp_swept=0
_tmp_failed=0
_tmp_skipped_live=0
_tmp_candidates=0
_tmp_reached=0
_tmp_unreached=0
# Whether the scan itself could not read part of the tree, and the exact text
# find emitted when it could not. A scan that hit an error enumerated an
# UNKNOWN subset of the leak, so the sweep that follows is partial by
# construction: the entries find never managed to list are still on disk and
# were never even offered to the deletion site. Recorded here and turned into
# a non-zero exit at the end, alongside _tmp_failed.
_tmp_scan_partial=0
_tmp_scan_stderr=""
if [[ -z "$_job_tmp_root" ]]; then
  # Off-runner (local gate, unit test) there is no RUNNER_TEMP and nothing to
  # reclaim. Say so rather than sweeping a guessed path.
  echo "ci-preflight-sweep: job-tmpdir sweep skipped: neither CI_PREFLIGHT_JOB_TMPDIR_ROOT nor RUNNER_TEMP is set, so there is no per-job temp root to sweep"
elif [[ -L "$_job_tmp_root" ]]; then
  # REFUSE a symlinked root rather than following it. The scan below runs find
  # with its default -P, which does not descend into a symlinked starting
  # point, so the -d test one branch down would pass while the scan returned
  # nothing: a clean zero-count SUCCESS that reclaimed nothing, which is the
  # exact silent shape hstack#1550 hid in for 13 days. Following it instead
  # would be worse: it would let whatever the link currently points at decide
  # the target of an rm -rf. A real path is one readlink away for the
  # operator, so the loud refusal costs nothing and removes the ambiguity.
  echo "ci-preflight-sweep: error: job-tmpdir root '${_job_tmp_root}' is a SYMLINK; refusing to sweep through it because find does not descend into a symlinked root and the sweep would report a clean zero-count pass while reclaiming nothing. Point CI_PREFLIGHT_JOB_TMPDIR_ROOT (or RUNNER_TEMP) at the real directory." >&2
  exit 2
elif [[ ! -d "$_job_tmp_root" ]]; then
  echo "ci-preflight-sweep: error: job-tmpdir root '${_job_tmp_root}' is not a directory; refusing to sweep a root that does not exist rather than reporting a clean pass over nothing" >&2
  exit 2
else
  # find's stderr is CAPTURED, not discarded: a permission error on the temp
  # root is exactly the condition under which this sweep silently reclaims
  # nothing while reporting a clean pass, and that is the shape hstack#1550
  # went 13 days unnoticed in. ``2>/dev/null`` here would re-create it.
  # Clear every ACL under a path, whichever tool this host has.
  #
  # ``-N`` is the BSD/macOS spelling and GNU chmod rejects it outright, so the
  # Linux consumers this template also ships to fall through to ``setfacl -b``.
  # A host with neither says so rather than reporting a silent success -- an
  # empty diagnostic here would mean "no ACLs were in the way", and that claim
  # must not be made by a host that never looked.
  #
  # ``-P``: do not follow a symlink given on the command line, for the same
  # TOCTOU reason the mode restore passes it -- the guards that refused a
  # symlinked target ran before a failed ``rm``, and another process can swap
  # the directory in between.
  # Restore owner rwx on every directory under a path, never following a
  # symlink. ``chmod -R -P`` does that on BSD and GNU >= 9.5, but GNU
  # coreutils < 9.5 (Ubuntu 24.04 ships 9.4) rejects ``-P`` as an invalid
  # option, so on those hosts the restore did NOTHING and a mode-000
  # directory survived the retry (hstack#2484). Plain GNU ``chmod -R`` is no
  # substitute: before 9.5 it raced a directory swapped for a symlink
  # mid-walk (coreutils 9.5 NEWS), the exact TOCTOU ``-P`` is here for.
  # So when ``-P`` is refused the walk is done in Python with
  # ``fchmodat(dir_fd, name, AT_SYMLINK_NOFOLLOW)``: each entry is changed
  # relative to an fd of its already-opened parent and the final component
  # is never followed (Linux refuses a symlink outright, BSD changes only the
  # link), so a swap at any point cannot reach a referent outside the tree.
  # Directories are changed BEFORE they are opened (pre-order). The status is
  # not gated on, for the reason given at the call site; the stderr of
  # whichever walk ran is the reported cause.
  _restore_owner_access() {
    local _err="" _rc=0
    # LC_ALL=C: the case below matches chmod's English option rejection,
    # and a translated diagnostic would silently skip the fallback.
    _err="$(LC_ALL=C chmod -R -P u+rwx "$1" 2>&1 >/dev/null)" || _rc=$?
    case "$_err" in
      *"invalid option"*|*"unrecognized option"*)
        _err="$(python3 - "$1" <<'PY' 2>&1 >/dev/null || true
import os
import stat
import sys

def restore(parent_fd, name, label):
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISDIR(st.st_mode):
            return
        os.chmod(name, stat.S_IMODE(st.st_mode) | 0o700, dir_fd=parent_fd, follow_symlinks=False)
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except (OSError, NotImplementedError) as exc:
        print(f"chmod: {label}: {exc}", file=sys.stderr)
        return
    try:
        for child in os.listdir(fd):
            restore(fd, child, f"{label}/{child}")
    finally:
        os.close(fd)

top = os.path.abspath(sys.argv[1])
pfd = os.open(os.path.dirname(top), os.O_RDONLY | os.O_DIRECTORY)
restore(pfd, os.path.basename(top), top)
PY
)"
        ;;
    esac
    printf '%s' "$_err"
  }

  _clear_acls() {
    local _target="$1" _err="" _rc=0 _facl_err="" _facl_rc=0
    _err="$(chmod -R -P -N "$_target" 2>&1 >/dev/null)" || _rc=$?
    if [ "$_rc" -eq 0 ]; then
      printf '%s' "$_err"
      return 0
    fi
    if command -v setfacl >/dev/null 2>&1; then
      # ``-P`` for the same reason chmod gets it, and it is NOT optional here:
      # GNU setfacl walks LOGICALLY by default and follows a symlink given on
      # the command line, so without it a ``$_target`` swapped between the
      # guard above and this call would have its REFERENT stripped of ACLs --
      # outside the tmpdir this sweep is allowed to touch. The physical walk is
      # what makes the promise in the comment above true of both tools rather
      # than only of the one this host happens to run.
      _facl_err="$(setfacl -R -P -b "$_target" 2>&1 >/dev/null)" || _facl_rc=$?
      # A non-zero exit with nothing on stderr is the exact shape this whole
      # change exists to stop being silent about: it would leave the caller
      # with an empty diagnostic, which reads as "no ACLs were in the way".
      if [ "$_facl_rc" -ne 0 ] && [ -z "$_facl_err" ]; then
        _facl_err="setfacl exited ${_facl_rc} with no message"
      fi
      printf '%s' "$_facl_err"
      return 0
    fi
    printf 'could not clear ACLs: chmod -N exited %s (%s) and setfacl is not installed' \
      "$_rc" "${_err:-no message}"
  }

  _find_err="$(mktemp)" || {
    echo "ci-preflight-sweep: error: could not create a temporary file for the job-tmpdir scan stderr" >&2
    exit 2
  }
  _leaked_list="$(
    find "$_job_tmp_root" -maxdepth 1 -type d -name "${_job_tmp_prefix}*" \
      -mmin "+${_job_tmp_min_age_minutes}" 2>"$_find_err"
  )" || {
    echo "ci-preflight-sweep: error: scanning '${_job_tmp_root}' for leaked job tmpdirs FAILED: $(tr '\n' ' ' <"$_find_err")" >&2
    rm -f "$_find_err"
    exit 2
  }
  if [[ -s "$_find_err" ]]; then
    _tmp_scan_partial=1
    _tmp_scan_stderr="$(tr '\n' ' ' <"$_find_err")"
    echo "ci-preflight-sweep: warning: the job-tmpdir scan of '${_job_tmp_root}' reported: ${_tmp_scan_stderr} — some leaked directories may be unreachable and were NOT reclaimed" >&2
  fi
  rm -f "$_find_err"
  # Age-floor reference for the deletion-site guard below. A file whose mtime
  # is exactly the cutoff lets the guard answer "is this entry younger than the
  # floor?" with the shell builtin -nt, WITHOUT calling find again — so the
  # guard does not inherit whatever the scan expression happens to say, which
  # is the whole point of re-asserting it. Created AFTER the scan so its cutoff
  # is never stricter than the one the scan just applied.
  _age_floor_marker="$(mktemp)" || {
    echo "ci-preflight-sweep: error: could not create the age-floor reference file for the job-tmpdir deletion guard" >&2
    exit 2
  }
  if ! python3 - "$_age_floor_marker" "$_job_tmp_min_age_minutes" <<'PY'
import os
import sys
import time

marker = sys.argv[1]
cutoff = time.time() - int(sys.argv[2]) * 60
os.utime(marker, (cutoff, cutoff))
PY
  then
    echo "ci-preflight-sweep: error: could not backdate the age-floor reference file '${_age_floor_marker}' for the job-tmpdir deletion guard" >&2
    rm -f "$_age_floor_marker"
    exit 2
  fi
  mapfile -t _leaked_entries <<<"$_leaked_list"
  for _entry in "${_leaked_entries[@]}"; do
    [[ -n "$_entry" ]] && _tmp_candidates=$((_tmp_candidates + 1))
  done
  while IFS= read -r _leaked; do
    [[ -n "$_leaked" ]] || continue
    if _budget_exhausted_now; then
      _tmp_unreached=$(( _tmp_candidates - _tmp_reached ))
      _report_budget_exhausted "the job-tmpdir loop stopped having reached ${_tmp_reached} of ${_tmp_candidates} leaked directories under '${_job_tmp_root}'; ${_tmp_unreached} are still on disk, age-gated, and will be offered to the next sweep"
      break
    fi
    _tmp_reached=$((_tmp_reached + 1))
    # The deletion site enforces, on its own, EVERY property this sweep claims:
    # a real directory, a DIRECT child of the root, the required name prefix,
    # and the age floor. The scan already applies all four, but this path calls
    # ``rm -rf``, so none of them may depend on the scan still doing so: a later
    # edit that drops -maxdepth 1 or widens -mmin must hit a refusal here rather
    # than silently delete a nested or a live-job directory.
    # OWN-TMPDIR exclusion, checked FIRST and independently of the age floor.
    # This is the one candidate whose liveness is KNOWN rather than inferred:
    # it is the directory this very job is using, so it is spared whatever its
    # mtime says. Checked before the age guard on purpose — the two would both
    # refuse it today, and the diagnosis "it is my own live TMPDIR" is the true
    # one, while "it is younger than the floor" is a coincidence of when the
    # script last wrote there. Skipped, not fatal: meeting one's own TMPDIR is
    # expected, and a green sweep of the REST is the correct outcome.
    if [[ -n "$_job_tmp_self" && -d "$_leaked" && ! -L "$_leaked" ]]; then
      _leaked_physical="$(cd -P -- "$_leaked" && pwd -P)" || {
        echo "ci-preflight-sweep: error: could not resolve '${_leaked}' to a physical path, so it cannot be distinguished from this job's own live TMPDIR; refusing to remove it" >&2
        rm -f "$_age_floor_marker"
        exit 2
      }
      if [[ "$_leaked_physical" == "$_job_tmp_self" ]]; then
        echo "ci-preflight-sweep: warning: NOT removing '${_leaked}' — it is THIS process's own live TMPDIR ('${_job_tmp_self}'), so it belongs to the job running right now no matter how old its mtime is" >&2
        _tmp_skipped_live=$((_tmp_skipped_live + 1))
        continue
      fi
    fi
    _reject_reason=""
    if [[ -L "$_leaked" || ! -d "$_leaked" ]]; then
      _reject_reason="it is not a plain directory (a symlink or a non-directory entry)"
    elif [[ "$(dirname "$_leaked")" != "$_job_tmp_root" ]]; then
      _reject_reason="it is not a DIRECT child of the root; a deeper descendant belongs to somebody else and is out of scope"
    elif [[ "$(basename "$_leaked")" != "${_job_tmp_prefix}"* ]]; then
      _reject_reason="its name does not start with the required prefix"
    elif [[ "$_leaked" -nt "$_age_floor_marker" ]]; then
      _reject_reason="it is YOUNGER than the age floor, so it may be the scratch directory of a job that is running right now"
    fi
    if [[ -n "$_reject_reason" ]]; then
      echo "ci-preflight-sweep: error: refusing to remove '${_leaked}' — ${_reject_reason} (root='${_job_tmp_root}', prefix='${_job_tmp_prefix}', min_age=${_job_tmp_min_age_minutes}m)" >&2
      rm -f "$_age_floor_marker"
      exit 2
    fi
    if [[ -n "$_dry_run" ]]; then
      echo "ci-preflight-sweep: would-sweep job tmpdir: ${_leaked}"
      continue
    fi
    if rm -rf -- "$_leaked"; then
      echo "ci-preflight-sweep: swept job tmpdir: ${_leaked}"
      _tmp_swept=$((_tmp_swept + 1))
    else
      # ``rm`` cannot empty a directory it can neither read nor search, so a
      # leak containing a mode-0200 directory survives the plain ``rm -rf``
      # above and then blocks EVERY later lane on this runner until a human
      # intervenes. This suite creates exactly that shape on purpose
      # (``test_unreadable_subtree_is_rep*``), so a job killed mid-run leaves
      # one behind as a matter of course -- reclaiming it is this sweep's job.
      #
      # The grant is ``u+rwx`` and not ``u+w``: mode 0200 already HAS write and
      # is missing SEARCH, so ``chmod -R u+w`` is a no-op on the one directory
      # that is blocking and then cannot descend into it (measured: it fails
      # with "Permission denied" naming that directory, while ``u+rwx``
      # succeeds and the retry then removes the tree).
      #
      # No ``--`` on the chmod: BSD chmod has no end-of-options marker and
      # takes it as a FILE operand ("chmod: --: No such file or directory"),
      # which fails the whole branch. ``$_leaked`` cannot begin with a dash --
      # it is a path under the resolved root the guards above accepted.
      #
      # The chmod is BEST-EFFORT preparation and the retry is NOT gated on its
      # status. ``chmod -R`` reports failure if it could not change a SINGLE
      # entry, and unlinking does not require ownership of the file -- only
      # write+search on its directory. So an entry this user cannot chmod (a
      # foreign-owned file a root container left behind, a ``uchg``-flagged
      # one) makes chmod non-zero while the tree may now be perfectly
      # removable; gating on ``chmod && rm`` would skip the retry and leave the
      # leak blocking every later lane. What decides the outcome is whether the
      # RETRY removed the tree, so that is what is tested. chmod's diagnostic
      # is captured rather than discarded and is reported on BOTH paths -- it
      # is the actual cause when the retry still fails, and it must not be the
      # silent ``2>/dev/null`` that made a fail-loud script fail quietly.
      # ``-P``: do not follow a symlink given on the command line. The guards
      # above refuse a symlinked ``$_leaked``, but that check and this chmod
      # are separated by a failed ``rm``, and another process can swap the
      # directory for a symlink in between -- a TOCTOU the guard cannot close
      # by checking harder (agent-review HIGH on #1705). Measured on both
      # implementations, because the default differs and this template ships to
      # Linux consumers as well as the macOS fleet:
      #
      #   chmod -R      BSD: did NOT follow    GNU 9.7: FOLLOWED
      #   chmod -R -P   BSD: did NOT follow    GNU 9.7: did NOT follow
      #   chmod -R -H   BSD: FOLLOWED          GNU 9.7: FOLLOWED
      #
      # So the unflagged form was safe here and unsafe on a consumer, where it
      # would have recursively opened up whatever the link pointed at. ``-P``
      # is the default only on one of them, and GNU < 9.5 (9.4 measured on
      # Ubuntu 24.04) rejects it outright; ``_restore_owner_access`` then
      # walks with no-follow fchmodat instead (hstack#2484).
      # MODE is only one of the two ways a directory this user owns can
      # refuse ``rm``. On 2026-08-23 the leak that blocked every later lane
      # on ``actions-runner-hstack-3`` was mode 0755 -- nothing missing from
      # the permission bits at all -- and carried
      # ``group:everyone deny delete``. ``chmod u+rwx`` does not touch ACLs,
      # so the restore below exits ZERO having changed nothing relevant and
      # the retry fails identically, with ``$_chmod_err`` EMPTY: the
      # diagnostic this branch is careful to surface says nothing on exactly
      # the shape that occurred. Measured on that fixture, reproduced:
      #
      #   rm -rf                  -> Permission denied, tree survives
      #   chmod -R -P u+rwx ; rm  -> chmod SILENT, rc 0, tree survives
      #   chmod -R -P -N    ; rm  -> removed
      #
      # Best-effort and NOT gating the retry, for the same reason the mode
      # restore is not: what decides the outcome is whether the retry removed
      # the tree. Clearing every ACL is safe here in a way it would not be
      # anywhere else -- this subtree has already been identified as a leak
      # and is about to be deleted.
      # ORDER MATTERS, and the wrong way round is not merely suboptimal: it
      # cannot reclaim the combined shape at all. ``chmod -R`` needs SEARCH on
      # a directory to descend into it, so an ACL clear run first stops at a
      # mode-0200 ancestor and never reaches a deeper ACL; the mode restore
      # then grants search but does not touch ACLs, and the retry still fails.
      # Measured on that exact tree (0200 outer, deny-delete inner):
      #
      #   ACLs then modes -> chmod -N: Permission denied; tree survives
      #   modes then ACLs -> removed
      #
      # So traversal is restored FIRST, and only then are ACLs cleared.
      _chmod_err="$(_restore_owner_access "$_leaked")"
      _chmod_err="${_chmod_err//$'\n'/; }"
      _chmod_err="${_chmod_err:0:400}"

      _acl_err="$(_clear_acls "$_leaked")"
      _acl_err="${_acl_err//$'\n'/; }"
      _acl_err="${_acl_err:0:400}"
      if rm -rf -- "$_leaked"; then
        echo "ci-preflight-sweep: swept job tmpdir after restoring owner access and clearing ACLs: ${_leaked}"
        if [[ -n "$_chmod_err" ]]; then
          echo "ci-preflight-sweep: note: chmod could not restore every entry under '${_leaked}' (${_chmod_err}), but the retry removed the tree anyway" >&2
        fi
        if [[ -n "$_acl_err" ]]; then
          echo "ci-preflight-sweep: note: clearing ACLs under '${_leaked}' reported (${_acl_err}), but the retry removed the tree anyway" >&2
        fi
        _tmp_swept=$((_tmp_swept + 1))
      else
        # A directory that cannot be removed is counted and reported here, and
        # turned into a NON-ZERO exit after the loop. The remaining entries are
        # still attempted first, so one unremovable directory does not hide the
        # rest; but the status must not contradict the diagnostic. A permission
        # or ownership failure leaves the leak on disk, and a green preflight
        # over a leak that is still there is precisely how hstack#1550 accrued
        # 17.4 GB unnoticed.
        echo "ci-preflight-sweep: warning: could not remove leaked job tmpdir '${_leaked}' even after restoring owner access and clearing ACLs${_chmod_err:+ (chmod: ${_chmod_err})}${_acl_err:+ (acl: ${_acl_err})}" >&2
        _tmp_failed=$((_tmp_failed + 1))
      fi
    fi
  done <<<"$_leaked_list"
  rm -f "$_age_floor_marker"
  # The summary states which of the two it was. "swept=N failed=0" alone reads
  # as a complete sweep, and it is not one when the scan could not enumerate
  # the whole root: the counts describe only what find managed to hand over.
  if (( _tmp_scan_partial )); then
    _tmp_status="PARTIAL"
  elif (( _tmp_unreached > 0 )); then
    _tmp_status="CUT_BY_BUDGET"
  else
    _tmp_status="complete"
  fi
  echo "ci-preflight-sweep: job-tmpdir summary: status=${_tmp_status} swept=${_tmp_swept} failed=${_tmp_failed} skipped_live_self=${_tmp_skipped_live} unreached_by_budget=${_tmp_unreached} root=${_job_tmp_root} prefix=${_job_tmp_prefix} min_age=${_job_tmp_min_age_minutes}m safe_floor=${_JOB_TMPDIR_SAFE_MIN_AGE_MINUTES}m"
fi
_t_tmp=$(( SECONDS - _t_tmp_start ))

# ── Stale git pack temporaries in this job's checkout (hstack#2688) ────────
# An aborted `git fetch` leaves `.git/objects/pack/tmp_pack_*` (and its
# `tmp_idx_*`) behind, and nothing ever removes them: on 2026-10-09 the hstack
# runner checkout held 340 of them, 21.6 GiB of `size-garbage` against 611 MiB
# of real packs. Every `git clone --local --no-hardlinks` of that checkout
# copies the garbage too, once per xdist worker in the managed-drift tests, and
# Main CI died of ENOSPC. They are only ever written by a git process working
# in THIS checkout; a runner serves one job at a time, and this job's own
# checkout fetch has finished before preflight runs, so one older than the
# floor belongs to a fetch that is gone. The floor is never lowered below
# _TMP_PACK_SAFE_MIN_AGE_MINUTES.
_TMP_PACK_SAFE_MIN_AGE_MINUTES=30
_tmp_pack_min_age="${CI_PREFLIGHT_TMP_PACK_MIN_AGE_MINUTES:-60}"
_tmp_pack_failed=0
_sweep_stale_pack_temporaries() {
  local pack_dir="${GITHUB_WORKSPACE:-}/.git/objects/pack" listing="" errors="" count=0
  # Canonical decimal only: a leading zero (`09`) is octal to (( )), where an
  # arithmetic ERROR fell through to acceptance while find read `+09` as nine
  # minutes (agent-review HIGH on #2715). At most six digits, so nothing overflows.
  if [[ ! "$_tmp_pack_min_age" =~ ^[1-9][0-9]{0,5}$ ]] || (( 10#$_tmp_pack_min_age < _TMP_PACK_SAFE_MIN_AGE_MINUTES )); then
    echo "ci-preflight-sweep: error: CI_PREFLIGHT_TMP_PACK_MIN_AGE_MINUTES='${_tmp_pack_min_age}' is not a whole number of minutes at or above the safe floor of ${_TMP_PACK_SAFE_MIN_AGE_MINUTES}; a lower age could delete the pack a live fetch is still writing" >&2
    _tmp_pack_failed=1
    return 0
  fi
  if [[ -z "${GITHUB_WORKSPACE:-}" || ! -d "$pack_dir" || -L "$pack_dir" || -L "${GITHUB_WORKSPACE}/.git" ]]; then
    echo "ci-preflight-sweep: git-pack-temporaries: skipped (no plain .git/objects/pack under GITHUB_WORKSPACE='${GITHUB_WORKSPACE:-<unset>}')"
    return 0
  fi
  local -a action=(-print -delete)
  local verb="removed"
  # Dry run lists what it would remove, as the process sweep logs would-sweep.
  [[ "${CI_PREFLIGHT_SWEEP_DRY_RUN:-0}" == "1" ]] && action=(-print) && verb="would_remove"
  errors="$(mktemp)"
  listing="$(find "$pack_dir" -maxdepth 1 -type f \( -name 'tmp_pack_*' -o -name 'tmp_idx_*' \) \
    -user "$(id -u)" -mmin "+${_tmp_pack_min_age}" "${action[@]}" 2>"$errors")" || _tmp_pack_failed=1
  [[ -s "$errors" ]] && _tmp_pack_failed=1
  [[ -n "$listing" ]] && count="$(printf '%s\n' "$listing" | wc -l | tr -d ' ')"
  echo "ci-preflight-sweep: git-pack-temporaries: ${verb}=${count} dir=${pack_dir} min_age=${_tmp_pack_min_age}m failed=${_tmp_pack_failed}"
  if (( _tmp_pack_failed )); then
    echo "ci-preflight-sweep: error: the stale git pack-temporary sweep of '${pack_dir}' did not complete; find reported: $(tr '\n' ' ' < "$errors")" >&2
  fi
  rm -f "$errors"
}
_sweep_stale_pack_temporaries

# Per-phase timing on every run, so the next slow sweep is diagnosed from its
# own log rather than re-measured after the fact (the 2026-08-31 lanes could
# not be root-caused from the Actions API because the step log was gone).
echo "ci-preflight-sweep: timing: process_table_rows=${_ps_rows} ps=${_t_ps}s process_loop=${_t_loop}s job_tmpdir=${_t_tmp}s total=$(( SECONDS - _t_start ))s budget=${_budget_seconds}s budget_exhausted=${_budget_exhausted} rows_unscanned=$(( _ps_rows - _rows_scanned )) tmpdirs_unreached=${_tmp_unreached}"

if (( _tmp_failed > 0 )); then
  echo "ci-preflight-sweep: error: ${_tmp_failed} leaked job tmpdir entries under '${_job_tmp_root}' could NOT be removed and are still on disk; exiting non-zero so preflight does not report a clean sweep over a leak it failed to reclaim" >&2
  exit 1
fi

if (( _tmp_pack_failed )); then
  echo "ci-preflight-sweep: error: stale git pack temporaries in this job's checkout could not be swept (see above); exiting non-zero rather than leaving a checkout that every --no-hardlinks clone copies (hstack#2688)" >&2
  exit 1
fi

# Same rule one step earlier in the pipeline. A scan that emitted errors while
# still exiting 0 enumerated an unknown subset of the root, so the sweep was
# PARTIAL and leaked directories the scan could not read remain on disk. That
# is the same outcome as a removal failure, and it gets the same status: the
# 13 days hstack#1550 went unnoticed were 13 days of a green preflight over a
# leak, and a diagnostic under a zero exit is what a green preflight is made
# of. Exit 1, matching the removal-failure branch above, because no caller
# distinguishes exit codes: every invocation is a bare bash call in a run:
# step, so 1 and 2 are equally fatal and a third bucket would be fiction.
if (( _tmp_scan_partial )); then
  echo "ci-preflight-sweep: error: the job-tmpdir scan of '${_job_tmp_root}' could not read the whole root, so this sweep was PARTIAL: it reclaimed ${_tmp_swept} of an UNKNOWN total and leaked directories it could not enumerate are still on disk. find reported: ${_tmp_scan_stderr}. Exiting non-zero rather than reporting a clean sweep the scan cannot vouch for" >&2
  exit 1
fi

exit 0
