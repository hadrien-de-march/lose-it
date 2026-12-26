#!/usr/bin/env bash
set -euo pipefail
# The merge gate always reads at the gh quota floor's critical class: the REST reserve the floor holds
# back from bulk readers and pollers exists for this call (hstack#3982).
export HSTACK_GH_CLASS=critical

# Base-owned trust root for operator sign-off verification (hstack#1427). Read
# through GitHub at the PR's exact ``baseRefOid``, never from the PR or a
# mutable local tracking ref.
OPERATOR_ALLOWED_SIGNERS_PATH=".hstack/operator_allowed_signers"
# --- BEGIN hstack#1600 non-shim Python resolver ---
# Resolve the Python interpreter this script execs to a path that is NOT a
# multiply-linked macOS tool shim, once, up front.
#
# On macOS /usr/bin/python3 is one of ~78 HARD LINKS to a single Xcode tool-shim
# binary: /usr/bin/git, /usr/bin/clang and the rest are the SAME inode. The shim
# picks WHICH tool to exec by asking the kernel for the file name behind its own
# path (getattrlist ATTR_CMN_NAME). For a multiply-linked vnode that call
# returns an ARBITRARY sibling name out of the VFS name cache, so a fraction of
# /usr/bin/python3 spawns exec git instead and fail with
#     unknown option: -I
#     usage: git [-v | --version] [-h | --help] [-C <path>] ...
# Measured on the self-hosted CI Mac 2026-08-01: 6/400 misdispatches under an
# empty environment, 11/300 under normal fleet load. It turned CI red on PRs
# whose diff could not possibly have caused it.
#
# A BY-NAME python3 is equally exposed whenever PATH resolves it into /usr/bin,
# which is guaranteed in any script that pins PATH with /usr/bin first.
#
# TRUST SCOPE, stated narrowly and deliberately. In root-owned mode this removes
# the ENVIRONMENT-SELECTED interpreter: the probe runs with the Xcode
# developer-directory overrides unset, so a caller-supplied DEVELOPER_DIR cannot
# choose what the shim hands back, and an interpreter the current user owns or
# can write is refused. That is the whole of the guarantee. It is NOT a defence
# against a same-UID caller in general: such a caller already controls this
# process, its environment and its memory, so every local check here is
# tamper-EVIDENT, never tamper-proof. The any-owner mode makes no ownership
# claim at all -- a user-owned Homebrew interpreter is the normal case on Apple
# Silicon -- and exists purely to keep the shim out of the by-name call sites.
#
# The nlink figure is self-reported by the interpreter under test, so it is a
# CORRECTNESS signal against the misdispatch above, not an integrity signal. The
# ownership and writability checks are the integrity signal, because the shell
# evaluates them against the file system rather than asking the candidate.
_nonshim_python_tag="guarded-gh-pr-merge"
_nonshim_python_marker="hstack-nonshim-python-ok"
_nonshim_python_probe="import os, sys
p = sys.executable or \"\"
if p:
    sys.stdout.write(\"$_nonshim_python_marker %d %s\n\" % (os.stat(p).st_nlink, p))"

# Run the probe with the Xcode tool-selection overrides unset. The unset is
# scoped to this subshell, so it neutralises a caller-supplied developer
# directory for the probe without mutating the environment of the script.
_nonshim_python_probe_run() {
  (
    unset DEVELOPER_DIR TOOLCHAINS XCODE_DEVELOPER_USR_PATH SDKROOT
    # -S skips site for the PROBE only: it needs nothing but os and sys,
    # and site is most of the startup cost of the system interpreter.
    "$1" -I -S -c "$_nonshim_python_probe" 2>&1
  )
}

# The marker line out of the probe output, or empty. Scanning every line rather
# than taking the first keeps a warning on stderr from breaking the parse.
_nonshim_python_marker_line() {
  local line="" hit=""
  while IFS= read -r line; do
    case "$line" in
      "$_nonshim_python_marker "*) hit="$line" ;;
    esac
  done <<< "$1"
  printf '%s' "$hit"
}

# Record a failed attempt AND surface it immediately, then hand the message back
# for the final error. Keeping only the last failure hid every earlier one
# whenever a later retry succeeded -- and the hidden line is exactly the
# evidence that the tool shim is misdispatching on this host, which is what an
# operator needs in order to recognise the hazard rather than a code defect.
_nonshim_python_note_failure() {
  echo "WARNING($_nonshim_python_tag): non-shim Python probe attempt $1 failed: $2" >&2
  printf '%s' "$2"
}

# Describe WHY a probe was not usable, distinguishing a misdispatch (no marker
# at all -- the git-usage signature) from a broken interpreter (marker emitted,
# then a non-zero exit). Both are rejected; only the wording differs, and an
# operator needs that difference to tell a misbehaving shim from a broken
# interpreter.
_nonshim_python_probe_fault() {
  if [[ -z "$2" ]]; then
    printf "exited %s without emitting the marker" "$1"
  else
    printf "emitted the marker but exited %s" "$1"
  fi
}

# Whether the caller can choose what the given path executes: they own it, or
# they can write it. NO EUID exemption -- as root both tests are true of
# essentially every file, and that is the honest answer to this question, since
# a root caller really can replace any candidate.
_nonshim_python_caller_can_write() {
  [[ -O "$1" ]] || [[ -w "$1" ]]
}

# The same question for the reported-path GATE, which needs the opposite
# treatment of root: refusing every root-owned interpreter because root "owns"
# it would fail every review run as root, and the gate is about whether the
# candidate is the SYSTEM interpreter rather than about who could swap it.
#
# The two were ONE function, and the skip decision inherited the exemption --
# which inverts the safety it is asking about. Under EUID 0 every path reported
# "not user controlled", so a caller-writable candidate could emit the marker,
# name /bin/echo, and have the confirming spawn skipped (hstack#1611 review
# round 8 HIGH). For a non-root caller the two predicates agree exactly, so the
# split changes nothing off that path.
_nonshim_python_user_controlled() {
  [[ $EUID -ne 0 ]] && _nonshim_python_caller_can_write "$1"
}

# Validate the interpreter the probe reported. Prints a rejection reason, or
# nothing when the candidate is acceptable.
#
# Each condition carries its OWN diagnostic. Folding them into one message made
# a newly detected failure -- an absolute, executable path that is a DIRECTORY
# -- report itself as "not an absolute executable path", which is the one thing
# it is not, so the log named the wrong cause (hstack#1611 review).
_nonshim_python_reject_reason() {
  local resolved="$1" links="$2" ownership="$3"
  if [[ "$resolved" != /* ]]; then
    printf "reported interpreter %s is not an absolute path" "${resolved:-<empty>}"
    return 0
  fi
  # ``-f`` as well as ``-x``: a directory satisfies ``-x``, so without this a
  # directory was accepted here and left for the confirming spawn to discover.
  if [[ ! -f "$resolved" ]]; then
    printf "reported interpreter %s is not a regular file, so it cannot be an interpreter" "$resolved"
    return 0
  fi
  if [[ ! -x "$resolved" ]]; then
    printf "reported interpreter %s is not executable" "$resolved"
    return 0
  fi
  if [[ "$links" != "1" ]]; then
    printf "reported interpreter %s has %s hard links, so it is itself a tool shim and can misdispatch" "$resolved" "$links"
    return 0
  fi
  if [[ "$ownership" == "root-owned" ]] && _nonshim_python_user_controlled "$resolved"; then
    printf "reported interpreter %s is owned or writable by the current user, so it is not the system interpreter this call site requires" "$resolved"
  fi
}

# Whether the path the probe REPORTS may be believed without re-executing it.
#
# The confirming spawn exists to refuse a candidate that emits the marker and
# then names something which is not really an interpreter. Only the candidate
# can produce that lie, so the spawn is skippable exactly when the candidate is
# outside the caller's control AND the call site demanded the system
# interpreter: a root-owned, non-user-writable candidate cannot be replaced by
# a same-UID caller, the marker is emitted only by a process that executed the
# probe SOURCE (a misdispatched git cannot), and under ``-I`` a real
# interpreter's ``sys.executable`` is its own path. Everything else -- a
# caller-writable candidate in either mode, and any-owner mode, where a
# user-owned Homebrew interpreter is the normal case on Apple Silicon -- is
# still confirmed by re-executing the reported path (hstack#1607, hstack#1611).
_nonshim_python_confirm_can_be_skipped() {
  # Each condition closes one way a same-UID caller can choose what executes.
  # Evaluate this BEFORE the candidate runs -- see the call site.
  #
  # ``-h`` is load-bearing: ``-O``/``-w`` FOLLOW symlinks, so a caller-owned
  # symlink pointing at root's file reported "not user controlled" while its
  # owner remained free to retarget it. That let a stub exec, name /bin/echo,
  # retarget itself at /usr/bin/python3 on the way out, and have confirmation
  # skipped -- returning /bin/echo as the interpreter (review of hstack#1611).
  #
  # The directory test closes the same hole one level up: write access to the
  # containing directory replaces the entry wholesale, no symlink needed.
  [[ "$2" == "root-owned" ]] || return 1
  [[ ! -h "$1" ]] || return 1
  # The exemption-free predicate: see ``_nonshim_python_caller_can_write``.
  ! _nonshim_python_caller_can_write "$1" || return 1

  _nonshim_python_stable_parent "$1" || return $?
  _nonshim_python_ancestors_uncontrolled "$_NONSHIM_PYTHON_PARENT" "$1" || return $?
  return 0
}

# The canonical parent of ``$1`` in ``_NONSHIM_PYTHON_PARENT``, or non-zero.
#
# Exit 1 is the ORDINARY answer -- a traversed link -- and is silent because it
# is what this check exists to produce. Exit 2 is a DEGRADATION: the check
# could not run. They were one status, so a detected failure reached the caller
# looking exactly like a routine "confirmation required" and only ever appeared
# on stderr (review round 7 of hstack#1611).
_NONSHIM_PYTHON_PARENT=""
_nonshim_python_stable_parent() {
  _NONSHIM_PYTHON_PARENT=""
  local candidate="$1" parent_dir canonical_parent

  # CHECKED, not interpolated. A bare "$(dirname ...)" discards its status, so
  # a dirname that failed contributed the EMPTY string -- and an empty path is
  # neither owned nor writable, so it read as "not user controlled" and the
  # skip was granted. That fails OPEN on exactly the input this clause exists
  # to refuse (review round 2 of hstack#1611).
  if ! parent_dir="$(dirname -- "$candidate")" || [[ -z "$parent_dir" ]]; then
    echo "WARN($_nonshim_python_tag): could not take the directory of Python candidate $candidate (dirname failed); confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi

  # The WHOLE chain, because -O/-w follow symlinked PARENT components: with
  # /tmp/owned-link/python3 and owned-link -> /usr/bin, the final component is
  # no symlink and both ownership tests resolved to root's file, while the
  # caller stayed free to retarget the link before the probe (review round 3).
  #
  # ``cd``'s stderr is captured on stdout so the diagnostic and the exit status
  # arrive together from ONE probe; on success ``cd`` is silent and the capture
  # holds ``pwd -P`` alone. CDPATH is unset because a match there makes ``cd``
  # PRINT the directory it chose, which would be read as the canonical answer.
  if ! canonical_parent="$(unset CDPATH; cd -P -- "$parent_dir" 2>&1 && pwd -P)"; then
    echo "WARN($_nonshim_python_tag): could not canonicalize parent directory $parent_dir of Python candidate $candidate (${canonical_parent:-cd failed without a diagnostic}); confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi
  # An empty result from a SUCCESSFUL probe is a degradation too -- an
  # inherited ``pwd`` function that exits 0 without output produces it.
  if [[ -z "$canonical_parent" ]]; then
    echo "WARN($_nonshim_python_tag): canonicalizing parent directory $parent_dir of Python candidate $candidate succeeded but produced no path; confirming the reported interpreter by re-executing it instead of skipping." >&2
    return 2
  fi
  # Requiring the parent to come back UNCHANGED is what makes this a closed
  # question instead of one more spelling: any traversed link changes the
  # answer, whatever level it sits at. This is the ordinary refusal.
  [[ "$canonical_parent" == "$parent_dir" ]] || return 1
  _NONSHIM_PYTHON_PARENT="$canonical_parent"
  return 0
}

# EVERY ancestor of ``$1``, not just the immediate parent: write access at ANY
# level replaces the entry below it, so one unwritable directory proves nothing
# about the path that reaches it. Same status contract as above.
_nonshim_python_ancestors_uncontrolled() {
  local ancestor="$1" candidate="$2" next
  while : ; do
    ! _nonshim_python_caller_can_write "$ancestor" || return 1
    [[ "$ancestor" != "/" ]] || break
    # The SAME rule as the dirname above, which was fixed alone and left its
    # sibling silent: a dirname that succeeds for the immediate parent can
    # still fail partway up (review of hstack#1611).
    if ! next="$(dirname -- "$ancestor")" || [[ -z "$next" ]]; then
      echo "WARN($_nonshim_python_tag): could not walk above $ancestor while checking the ancestors of Python candidate $candidate (dirname failed); confirming the reported interpreter by re-executing it instead of skipping." >&2
      return 2
    fi
    ancestor="$next"
  done
  return 0
}

# Validate the ownership mode and resolve the starting interpreter path. The
# mode is checked against the closed set BEFORE anything is probed: an
# unrecognised mode must fail loud rather than silently behave like the
# permissive one, because that would disable an integrity gate on a typo.
_nonshim_python_prepare() {
  local candidate="$1" ownership="$2" start=""
  case "$ownership" in
    root-owned|any-owner) ;;
    *)
      echo "ERROR($_nonshim_python_tag): unknown Python ownership mode $ownership; expected root-owned or any-owner. Refusing to probe: an unrecognised mode must not silently behave like the permissive one." >&2
      return 1
      ;;
  esac
  if [[ "$candidate" == */* ]]; then
    start="$candidate"
  elif ! start="$(command -v -- "$candidate")"; then
    start=""
  fi
  if [[ -z "$start" || ! -x "$start" ]]; then
    echo "ERROR($_nonshim_python_tag): Python candidate $candidate does not resolve to an executable; refusing to guess an interpreter." >&2
    return 1
  fi
  printf '%s' "$start"
}

resolve_nonshim_python() {
  local candidate="${1:-/usr/bin/python3}"
  local ownership="${2:-root-owned}"
  local start="" out="" hit="" ok="" links="" resolved="" reason=""
  local attempt="" probe_rc="" last_error="the probe was never reached"

  start="$(_nonshim_python_prepare "$candidate" "$ownership")" || return 1

  # Decided ONCE, here, before a single probe has executed. Asking after the
  # candidate has run reads whatever the candidate left behind: the previous
  # form ran this check after the exec, so a candidate could change what the
  # check would see about itself (review of hstack#1611).
  # Status 2 is a DEGRADATION -- the skip question could not be answered -- and
  # is recorded rather than folded into the ordinary "confirmation required".
  # The resolution itself is NOT failed by it: confirming by re-execution is
  # the STRONGER check, so falling back to it is always a safe answer, and
  # failing here would refuse to resolve an interpreter on a host with an odd
  # `dirname`. What was wrong is that the fact reached no further than stderr,
  # so a caller could not tell a degraded run from a fast one (review round 7
  # of hstack#1611).
  local skip_confirm=1 skip_rc=0 degraded=""
  _nonshim_python_confirm_can_be_skipped "$start" "$ownership" || skip_rc=$?
  if [[ "$skip_rc" -eq 0 ]]; then
    skip_confirm=0
  elif [[ "$skip_rc" -eq 2 ]]; then
    degraded="the skip check could not run (see the WARN above); the reported interpreter was confirmed by re-execution instead"
  fi

  # A misdispatched attempt execs git, which cannot emit the marker, so the
  # validation below rejects it and the next attempt tries again. Ten attempts
  # against a per-spawn misdispatch rate under 5% leave a negligible residual.
  #
  # A probe counts as good only when it BOTH emitted the marker AND exited 0. A
  # candidate that prints the marker and then fails is not a misdispatch, it is
  # a broken interpreter, and accepting it would turn a detected failure into a
  # usable-looking answer whose every later call fails.
  for attempt in 1 2 3 4 5 6 7 8 9 10; do
    if out="$(_nonshim_python_probe_run "$start")"; then probe_rc=0; else probe_rc=$?; fi
    hit="$(_nonshim_python_marker_line "$out")"
    if [[ -z "$hit" || "$probe_rc" != "0" ]]; then
      last_error="$(_nonshim_python_note_failure "$attempt" "$start $(_nonshim_python_probe_fault "$probe_rc" "$hit"); output: ${out:-<empty>}")"
      continue
    fi
    read -r ok links resolved <<< "$hit"
    reason="$(_nonshim_python_reject_reason "$resolved" "$links" "$ownership")"
    if [[ -n "$reason" ]]; then
      last_error="$(_nonshim_python_note_failure "$attempt" "$reason")"
      continue
    fi
    # Confirm the resolved path is really an interpreter rather than a name the
    # probe merely claimed, using the same neutralised environment. Skipped
    # only where the candidate that produced the name is itself outside the
    # caller's control -- see _nonshim_python_confirm_can_be_skipped, which
    # holds the reasoning and the conditions.
    #
    # The anti-shim guarantee is unaffected either way: it comes from the
    # marker, which a misdispatched git cannot emit, and from st_nlink == 1 on
    # the reported path. Nothing is cached across invocations -- the design
    # hstack#1607 warns against -- so the interpreter is still proven within
    # the invocation that uses it.
    if (( skip_confirm == 0 )); then
      printf '%s\n' "$resolved"
      return 0
    fi
    if out="$(_nonshim_python_probe_run "$resolved")"; then probe_rc=0; else probe_rc=$?; fi
    if [[ "$probe_rc" == "0" && -n "$(_nonshim_python_marker_line "$out")" ]]; then
      # Tied to the ANSWER, not left behind at the point of detection: a WARN
      # emitted mid-check scrolls away, and the caller reads this line beside
      # the interpreter it is about.
      [[ -z "$degraded" ]] || echo "NOTE($_nonshim_python_tag): resolved $resolved, but $degraded" >&2
      printf '%s\n' "$resolved"
      return 0
    fi
    last_error="$(_nonshim_python_note_failure "$attempt" "resolved interpreter $resolved $(_nonshim_python_probe_fault "$probe_rc" "$(_nonshim_python_marker_line "$out")"); output: ${out:-<empty>}")"
  done

  echo "ERROR($_nonshim_python_tag): could not resolve a non-shim Python interpreter from $candidate (mode $ownership). On macOS /usr/bin/python3 is a multiply-linked Xcode tool shim that intermittently execs another tool, so a bad probe is retried; this one never succeeded. Last failure: $last_error${degraded:+ (NOTE: $degraded)}" >&2
  return 1
}
# --- END hstack#1600 non-shim Python resolver ---

if ! OPERATOR_SIGNOFF_PYTHON="$(resolve_nonshim_python /usr/bin/python3 root-owned)"; then
  exit 1
fi
readonly OPERATOR_SIGNOFF_PYTHON
# Updated mechanically whenever the standalone verifier changes. The already-
# loaded Bash gate captures and authenticates the verifier bytes once, then
# executes those bytes from memory. No same-UID-writable pathname remains for a
# watcher to replace between the initial scan and the final merge boundary.
OPERATOR_SIGNOFF_SHA256="2d54649137db189d848ac0ffedcb03147234ff236fa72d15c7665234ab24203e"
OPERATOR_SIGNOFF_VERIFIER_B64=""

usage() {
  cat <<'EOF'
Usage: bash scripts/guarded-gh-pr-merge.sh <pr-number-or-url> [--check-only] [--urgent-lane] [gh pr merge args...]

Verifies the repo-required merge gates before allowing gh pr merge to run.
Fails closed if required checks are missing, pending, failed, or if review
state still indicates blockers.

Merge method (hstack#1766): when the passthrough args name none of
--merge/--squash/--rebase, the merge runs with --squash (the fleet merges one
squash commit per PR). After gh returns, the PR state is read back, and an
ambiguous answer is proven by merge_landing_state.py. "Base branch was modified" is asked ONCE more,
after every gate ran again (never with --urgent-lane). Exit 12: NOT merged, or not proven merged (UNKNOWN), with
gh's last line. A bare --disable-auto un-arm is forwarded as-is and neither defaulted nor read back.

Lost commits (hstack#3119): after a confirmed merge the PR head branch is
re-read. Exit 14 means the PR MERGED but the branch has moved past the merged
head (commits pushed during the merge did NOT reach the base), or the branch
could not be re-read (after bounded retries), so that cannot be ruled out. The merge stands; wrappers
run their post-merge steps and then exit 14. A deleted branch (HTTP 404) is
not a loss. Every merge read back as MERGED is checked, --auto included.

--check-only (hstack#1588): run the FULL evaluation and report the verdict as
JSON on stdout instead of merging. Never merges, on any input, including under
ultramerge. This exists so a reporter (a dashboard, a sweep over open PRs, a
preflight) can ASK the gate rather than re-implement its acceptance rules --
every re-implementation drifts, which is what hstack#1585 measured.

The FLAG is the only way in. There is deliberately no environment variable that
turns this mode on: absent the flag this is a normal merge, whatever the
environment holds (hstack#1594). Diagnostics stay on stderr in both modes; only
stdout differs.

THE EXIT STATUS IS THE CONTRACT, and it matches what a real run would have
done: 0 would merge, 9 held by do-not-merge, 10 stub follow-up, 11 a stale
issue-disposition clearance, 13 a consumer pre-merge check refused, 16 the
repository's merges are held (scripts/merge_hold.py show), 1 blocked.
Status 0 is reported only after EVERY gate has passed, including the
--match-head-commit pin, the focus-review generation check and the operator
sign-off boundary re-check -- so this mode can never be more permissive than
the merge it stands in for.

Output shape, emitted for every merge VERDICT:

  {"would_merge": bool, "held": "<label or empty>", "blockers": ["...", ...]}

"Every merge VERDICT" is precise, and the boundary is structural rather than a
promise: the report is emitted at the LAST point before the only line that can
reach ``gh pr merge``, and every content gate that refuses -- the operator hold,
the stub-follow-up guard, the tests-green and review gates, the
``--match-head-commit`` pin, the focus-review generation check, the operator
sign-off re-check and the issue-disposition digest re-check -- reaches that
point, either through the collected validation errors or through the
merge-boundary blocker list. The late boundary verifiers do NOT exit on
refusal; they append to that list, which is what keeps them inside the report.

Operational errors -- an unparseable PR reference, an unreachable PR, a helper
that failed to run -- are NOT verdicts about the merge and keep their existing
human-readable stderr message and exit status. Key on the exit status.

Tests-green gate (hstack#1182): every non-agent-review check row on the
current head SHA must be COMPLETED with conclusion SUCCESS/SKIPPED/NEUTRAL
(CANCELLED rows fail closed — re-run them), AND at least one test-aggregate
check named in <PREFIX>_TESTS_GREEN_PRESENCE_CHECKS (default "ci,CI gate")
must be COMPLETED+SUCCESS so an empty rollup can never pass vacuously.
Review verdicts, MEDIUM deferrals, ultramerge, and hstack-sync redirects do
NOT waive this precondition. Consumers that genuinely run no CI opt out
explicitly by setting that variable to the literal value "none" (announced
loudly on stderr). The final merge is pinned with --match-head-commit to
the validated head SHA unless the caller passes the flag explicitly. A
focus-review waiver also revalidates its exact expected base branch at the
final pre-merge boundary so PR retargeting cannot reuse a main-only waiver.

Consumer-specific exemptions (hstack#1414): a consumer whose own policy
leaves specific check rows intentionally NON-TERMINAL sets
<PREFIX>_TESTS_GREEN_EXEMPT_CHECK_NAMES (unprefixed
TESTS_GREEN_EXEMPT_CHECK_NAMES fallback) to a comma-separated,
case-insensitive list of check-row names, merged ON TOP of the built-in
review-row exemptions. An entry ending in "/" is a PREFIX match so one entry
covers a dynamic per-PR context family (e.g. "focus-review/deferred-ci/"
covers "focus-review/deferred-ci/pr-4868"); every other entry is an exact
whole-name match. SAFETY INVARIANT — an exemption NEVER waives a genuinely
failing row: a named/prefixed row is skipped ONLY when it is non-terminal
(QUEUED/IN_PROGRESS/pending) or already carries an allowed conclusion; a row
that is COMPLETED with FAILURE/TIMED_OUT/STARTUP_FAILURE/ACTION_REQUIRED — or
CANCELLED — still refuses the merge even if the consumer named it. Every
applied waiver is announced loudly on stderr. hstack stays policy-agnostic:
the knob is generic; the motivating consumer case is QTP focus-review mode
deferring PR test lanes (QTP operator directive 2026-07-16).

Waive-FAILED (hstack#1919): <PREFIX>_TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES
(unprefixed fallback) is retired with the timed focus-review windows. A set
value is ignored, loudly, and a FAILED or CANCELLED row still refuses the merge.

Also refuses (exit 10) a deferral follow-up PR (title "Follow-up <severity>
from #<parent>") whose diff has no real fix — every changed path is
bookkeeping-only (.followups.d/, coordination/, changelog.d/,
docs/dispositions/) or empty — because merging a stub silently drops the
deferred finding. A docs/dispositions/ record is a doc-only ARGUMENT that an
issue is closable, never a fix, so it counts as bookkeeping here; outside this
title-gated branch it is ordinary content and a standalone issue-disposition
PR passes unmodified.

Also refuses (exit 11) a PR whose current-head Agent Review verdict
records an issue-disposition clearance (``**Disposition issue digests:**``)
that no longer matches the LIVE issue text, or that cannot be re-verified.
The verdict graded a ``docs/dispositions/`` record against issue text its
author can edit afterwards while the clearance stays attached to an
unchanged PR head, so every recorded digest is recomputed here from the
live issue using the same serialisation the verdict used
(``agent-review.sh --disposition-issue-digest``). An issue that cannot be
re-fetched is a refusal, never a pass.

Also refuses (exit 13) when a consumer pre-merge check refuses. Every *.sh
in merge_gate.pre_merge_checks_dir (default scripts/pre-merge-checks.d, read
from the BASE branch .hstack.yaml) runs LAST, after every other gate, from the
repository root, as <hook> <owner/repo> <pr> <validated-head-sha> <base-ref>,
with the base-owned never-waived names in HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS
and the focus-shed names in HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS (HSTACK_MERGE_GATE_BASE_READ_REF: the base ref read).
Any non-zero exit refuses the merge. No waiver knob reaches these hooks: the
focus and deferral routes run them exactly like the full gate. An absent
directory declares no hooks; a present one holding no *.sh, or a hook that is
not executable, refuses. Hooks must be read-only: --check-only runs them too.

Never-waived and advisory checks (merge_gate.never_waived_checks,
merge_gate.advisory_check_patterns, both read from the BASE branch and empty by
default). A row matching a never-waived name -- exactly, or as its
"<name> (<shard>)" matrix spelling -- is offered to no waiver: not the consumer
exemption, not the focus waive-FAILED knob, not an advisory pattern. A row
matching an advisory pattern is ADVISORY per merge: named on stderr in any
state, never refused. A row matching merge_gate.focus_shed_checks is treated as
never-waived on every route EXCEPT when the base fast_platform rule sheds
the lane; the shipped focus-shed-green.sh hook reads the same base rule. The
presence half of the tests-green gate is unchanged.

merge.gate (read from the BASE branch, hstack#6696; founders' decision
2026-12-18). review_and_no_conflict, the default when the base .hstack.yaml
omits the key: a green Agent Review on the exact head plus no conflict merges.
The never-waived, focus-shed and fast_platform mandatory lanes (quality,
managed-drift-guard) and the tests-green gate stop gating; whatever is red is
fixed after the merge. A HIGH, a DESIGN_CONFLICT, a verdict for another head, a
MEDIUM-only verdict without its validated deferral, a conflict and a
do-not-merge hold still refuse here; so does a live writer lease of another
handler, read again right before the merge (exit 6). checks keeps the
lane gates described above. Any other value refuses, naming the file.

The PR itself is read once more right before the merge, because the gates and
the hooks take minutes: a do-not-merge label added meanwhile refuses (exit 9);
a closed, draft, retargeted, moved or conflicting PR refuses (exit 1).

--urgent-lane (danger plan row H2, founders' decision 2026-12-17): ask for the
urgent lane. A PR whose body carries, alone on its line, ``Danger: <row id>
<incident comment URL>`` may merge WITHOUT waiting for its Agent Review verdict.
Only a PR whose base is the repository's default branch (GitHub's
defaultBranchRef) is considered; any other base is refused before anything runs.
At admission the lane pins the PR's base commit (baseRefOid) and extracts
``git archive`` of it into a private 0700 directory removed on exit, the
trusted tree; scripts/urgent_lane.py, its modules, the consumer verifier and
the incident hook all run from that tree, never from the PR checkout. The
verifier and the hook are given ``<pr> <head sha> <row id> <incident URL>
<base branch> <base sha>``. The PR merges only when the tree's lane accepts it: the BASE knob
merge.urgent_lane.enabled is true, quality and managed-drift-guard are green on
the head, no verdict names the head yet, the PR is not a draft, not held and not
DIRTY, the diff touches no lane gate path (the verifier, .hstack.yaml,
.github/workflows/, an hstack-rendered path), the incident is under 24 h old and
under three lane merges, and the consumer verifier exits 0. A refused lane
refuses the merge (exit 1); without the flag the PR takes the normal gate. The
lane skips only the WAIT: a verdict already on the head, HIGH, DESIGN_CONFLICT,
quality and managed-drift-guard are judged as always. Exit 15: the PR MERGED
through the lane but an audit write (ledger, DANGER-LANE MERGE: comment,
incident hook) failed, each named on stderr. The flag is parsed, never read
from the environment, and refuses --auto: the lane merges immediately or not at
all. Right before the merge the lane re-reads the PR: a do-not-merge hold, a
moved head, a red mandatory check, an Agent Review that completed (failed or
cancelled with no verdict), an edited Danger: line, or a base branch or base
commit other than the admitted one refuses there too.

Set HSTACK_REVIEW_VERIFY_TOKEN to a read-only token for
hadrien-de-march/hstack when merging cross-org consumers whose active gh
account can write the consumer repo but cannot read private hstack issues. The
token is used only for REDIRECT_TO_HSTACK issue verification.
EOF
}

require_command() {
  local cmd="$1"
  command -v "$cmd" >/dev/null 2>&1 || {
    echo "Missing required command: $cmd" >&2
    exit 2
  }
}

prepare_operator_signoff_verifier() {
  local source capture actual_sha source_b64
  if [[ -n "$OPERATOR_SIGNOFF_VERIFIER_B64" ]]; then
    return 0
  fi
  if [[ ! -x "$OPERATOR_SIGNOFF_PYTHON" ]]; then
    printf 'REFUSED: trusted operator-signoff interpreter is missing or not executable: %s\n' \
      "$OPERATOR_SIGNOFF_PYTHON" >&2
    return 1
  fi
  source="$(dirname "${BASH_SOURCE[0]}")/operator_signoff.py"
  if [[ ! -f "$source" ]]; then
    printf 'REFUSED: operator sign-off verifier source is missing: %s\n' "$source" >&2
    return 1
  fi
  if ! capture="$("$OPERATOR_SIGNOFF_PYTHON" -I - "$source" <<'PY'
import base64
import hashlib
import pathlib
import sys

source = pathlib.Path(sys.argv[1])
data = source.read_bytes()
print(hashlib.sha256(data).hexdigest())
print(base64.b64encode(data).decode("ascii"))
PY
)"; then
    printf 'REFUSED: failed to capture operator-signoff verifier bytes from %s.\n' "$source" >&2
    return 1
  fi
  actual_sha="${capture%%$'\n'*}"
  source_b64="${capture#*$'\n'}"
  if [[ "$source_b64" == "$capture" || -z "$source_b64" ]]; then
    printf 'REFUSED: operator-signoff verifier capture was malformed; refusing to execute unauthenticated code.\n' >&2
    return 1
  fi
  if [[ "$actual_sha" != "$OPERATOR_SIGNOFF_SHA256" ]]; then
    printf 'REFUSED: operator-signoff verifier authentication failed (expected sha256=%s, observed=%s at %s). Refusing to execute mutable or drifted verifier code.\n' \
      "$OPERATOR_SIGNOFF_SHA256" "${actual_sha:-<empty>}" "$source" >&2
    return 1
  fi
  OPERATOR_SIGNOFF_VERIFIER_B64="$source_b64"
}

run_operator_signoff_verifier() {
  if [[ -z "$OPERATOR_SIGNOFF_VERIFIER_B64" ]]; then
    printf 'REFUSED: authenticated operator-signoff verifier bytes are unavailable.\n' >&2
    return 1
  fi
  printf '%s' "$OPERATOR_SIGNOFF_VERIFIER_B64" | \
    "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import base64, hashlib, sys
data = base64.b64decode(sys.stdin.buffer.read(), validate=True)
expected = sys.argv[1]
actual = hashlib.sha256(data).hexdigest()
if actual != expected:
    raise SystemExit(f"authenticated verifier memory digest changed: expected={expected} actual={actual}")
sys.argv = ["operator_signoff.py", *sys.argv[2:]]
scope = {"__name__": "__main__", "__file__": "<authenticated-operator-signoff>", "__package__": None}
exec(compile(data, scope["__file__"], "exec"), scope)' \
    "$OPERATOR_SIGNOFF_SHA256" "$@"
}

operator_signoff_sha256_stdin() {
  "$OPERATOR_SIGNOFF_PYTHON" -I -c \
    'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'
}

operator_signoff_extract_json_string_snapshot() {
  local key="$1" destination="$2"
  "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import hashlib, json, os, stat, sys
key, destination = sys.argv[1:]
value = json.load(sys.stdin).get(key)
if value is not None and not isinstance(value, str):
    raise TypeError(f"{key} must be a string or null")
data = (value or "").encode("utf-8")
flags = os.O_WRONLY | os.O_TRUNC
if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
fd = os.open(destination, flags)
try:
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid() or metadata.st_nlink != 1:
        raise RuntimeError("snapshot destination is not one private regular file")
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("snapshot write made no progress")
        view = view[written:]
    os.fsync(fd)
finally:
    os.close(fd)
print(hashlib.sha256(data).hexdigest())' "$key" "$destination"
}

normalize_pr_ref() {
  local token="$1"
  [[ "$token" =~ ^#?[0-9]+$ ]] && { printf '%s\n' "${token#\#}"; return 0; }
  [[ "$token" =~ ^https://github\.com/.+/pull/([0-9]+)/?$ ]] && { printf '%s\n' "${BASH_REMATCH[1]}"; return 0; }
  return 1
}

resolve_repo_arg_from_merge_args() {
  local -a args=("$@")
  local i arg value repo_arg="" seen_repo_arg=0
  for ((i = 0; i < ${#args[@]}; i++)); do
    arg="${args[$i]}"
    case "$arg" in
      --)
        break
        ;;
      --repo|-R)
        if (( i + 1 >= ${#args[@]} )); then
          echo "guarded-gh-pr-merge: $arg requires an owner/repo value" >&2
          return 2
        fi
        value="${args[$((i + 1))]}"
        if [[ -z "$value" ]]; then
          echo "guarded-gh-pr-merge: $arg requires a non-empty owner/repo value" >&2
          return 2
        fi
        if (( seen_repo_arg )); then
          echo "guarded-gh-pr-merge: duplicate --repo/-R arguments are not allowed" >&2
          return 2
        fi
        repo_arg="$value"
        seen_repo_arg=1
        i=$((i + 1))
        ;;
      --repo=*)
        value="${arg#--repo=}"
        if [[ -z "$value" ]]; then
          echo "guarded-gh-pr-merge: --repo requires a non-empty owner/repo value" >&2
          return 2
        fi
        if (( seen_repo_arg )); then
          echo "guarded-gh-pr-merge: duplicate --repo/-R arguments are not allowed" >&2
          return 2
        fi
        repo_arg="$value"
        seen_repo_arg=1
        ;;
      -R?*)
        value="${arg#-R}"
        if [[ -z "$value" ]]; then
          echo "guarded-gh-pr-merge: -R requires a non-empty owner/repo value" >&2
          return 2
        fi
        if (( seen_repo_arg )); then
          echo "guarded-gh-pr-merge: duplicate --repo/-R arguments are not allowed" >&2
          return 2
        fi
        repo_arg="$value"
        seen_repo_arg=1
        ;;
      *)
        # Delegated rather than listed again. Two hand-maintained lists of
        # value-taking flags drift, and this one already had: the round-4 scan
        # in ``main`` omitted ``-A``, which THIS list carried, so
        # ``... -A --check-only`` read the author-email VALUE as the wrapper
        # flag and returned a check-only verdict instead of merging
        # (hstack#1594 review). One definition, both readers.
        #
        # ``--repo``/``-R`` never reach here; their own arms above consume
        # their values, so the delegation cannot double-skip them.
        if merge_arg_takes_a_separate_value "$arg"; then
          if (( i + 1 < ${#args[@]} )); then
            i=$((i + 1))
          fi
        fi
        ;;
    esac
  done
  if (( seen_repo_arg )); then
    printf '%s\n' "$repo_arg"
  fi
  return 0
}

resolve_repo_full_name() {
  local repo_arg
  repo_arg="$(resolve_repo_arg_from_merge_args "$@")" || return $?
  if [[ -n "$repo_arg" ]]; then
    printf '%s\n' "$repo_arg"
    return 0
  fi
  gh repo view --json nameWithOwner --jq .nameWithOwner
}

assert_checkout_repo_matches_target() {
  # ``--repo`` changes the PR/merge target, while base-owned policy still comes
  # from THIS checkout and the operator trust root comes from the named GitHub
  # repository. Bind those identities before trusting either source: otherwise
  # a caller could validate policy in repo A while merging ``victim/repo``.
  local target_repo="$1"
  local repo_root origin_url checkout_repo tmp_stderr git_rc git_stderr
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  tmp_stderr="$(mktemp)"
  if origin_url="$(git -C "$repo_root" remote get-url origin 2>"$tmp_stderr")"; then
    git_rc=0
  else
    git_rc=$?
  fi
  git_stderr="$(cat "$tmp_stderr")"
  rm -f "$tmp_stderr"
  if [[ "$git_rc" -ne 0 || -z "$origin_url" ]]; then
    printf 'REFUSED: cannot resolve the invoking checkout origin before reading its base-owned operator trust root (git remote get-url origin rc=%s: %s).\n' \
      "$git_rc" "${git_stderr:-no origin URL returned}" >&2
    return 1
  fi
  case "$origin_url" in
    https://github.com/*)
      checkout_repo="${origin_url#https://github.com/}"
      ;;
    git@github.com:*)
      checkout_repo="${origin_url#git@github.com:}"
      ;;
    ssh://git@github.com/*)
      checkout_repo="${origin_url#ssh://git@github.com/}"
      ;;
    *)
      printf 'REFUSED: checkout origin URL %s is not an identity-verifiable github.com remote; refusing to use %s as a trust root.\n' \
        "$origin_url" "$OPERATOR_ALLOWED_SIGNERS_PATH" >&2
      return 1
      ;;
  esac
  checkout_repo="${checkout_repo%.git}"
  checkout_repo="${checkout_repo%/}"
  if [[ ! "$checkout_repo" =~ ^[^/]+/[^/]+$ ]]; then
    printf 'REFUSED: checkout origin URL %s does not resolve to one owner/repo identity; refusing to use %s as a trust root.\n' \
      "$origin_url" "$OPERATOR_ALLOWED_SIGNERS_PATH" >&2
    return 1
  fi
  if [[ "$(printf '%s' "$checkout_repo" | tr '[:upper:]' '[:lower:]')" != "$(printf '%s' "$target_repo" | tr '[:upper:]' '[:lower:]')" ]]; then
    printf 'REFUSED: target repository %s does not match checkout origin repository %s; refusing to use %s from this checkout to authorize a different repository.\n' \
      "$target_repo" "$checkout_repo" "$OPERATOR_ALLOWED_SIGNERS_PATH" >&2
    return 1
  fi
}

fetch_review_threads() {
  local repo_owner="$1"
  local repo_name="$2"
  local pr_number="$3"
  gh api graphql --paginate --slurp \
    -F owner="$repo_owner" \
    -F repo="$repo_name" \
    -F number="$pr_number" \
    -f query='
      query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
        repository(owner: $owner, name: $repo) {
          pullRequest(number: $number) {
            reviewThreads(first: 100, after: $endCursor) {
              nodes {
                isResolved
                isOutdated
                path
              }
              pageInfo {
                hasNextPage
                endCursor
              }
            }
          }
        }
      }
    '
}

resolve_env_var_prefix() {
  local repo_root config_path
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  config_path="$repo_root/.hstack.yaml"

  if [[ ! -f "$config_path" ]]; then
    return 0
  fi

  python3 - "$config_path" <<'PY'
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
match = re.search(r"^[ \t]*env_var_prefix:[ \t]*[\"']?([A-Za-z0-9_]+)[\"']?[ \t]*$", text, re.MULTILINE)
print(match.group(1) if match else "")
PY
}

# hstack#5742: the base-owned readers below read <base> from this worktree's OWN
# ref, never the shared refs/remotes/origin/<base>. Every linked worktree of a
# clone shares one ref store, and the merge janitor runs several guarded merges
# in one clone: a fetch into the shared ref lost to a sibling's fetch with
# "cannot lock ref ... is at X but expected Y" (hstack#2498, five retries then).
# refs/worktree/* is private to each worktree (git-worktree(1)) and --refmap=
# stops git's opportunistic update of the shared ref, so this fetch writes
# nothing another worktree writes: no race is left to retry. --no-write-fetch-head
# keeps it out of FETCH_HEAD, which another command in this worktree may read.
# Shell twin of private_base_ref / private_base_fetch_args / fetch_private_base
# in git_fetch_locked.py: both build the SAME command, so change them together.
# The tool name carries this run's PID (hstack#5709, section #5932): two guarded
# merges started from ONE worktree on the same base (the janitor's) would
# otherwise write the same private ref and race on its lock. $$ is the script's
# own PID in every subshell, so both readers below see the same name; the EXIT
# trap at the bottom deletes the ref (cleanup_guarded_merge_private_refs).
GUARDED_MERGE_PRIVATE_REF_TOOL="hstack-guarded-merge-$$"

# Delete every ref this run wrote under refs/worktree/<tool>/, from the EXIT trap.
# Outside a work tree there is nothing to delete; a failed delete warns, naming
# the ref, and never changes the exit status of the merge.
cleanup_guarded_merge_private_refs() {
  local ref refs
  git rev-parse --is-inside-work-tree >/dev/null 2>&1 || return 0
  refs="$(git for-each-ref --format='%(refname)' "refs/worktree/${GUARDED_MERGE_PRIVATE_REF_TOOL}/")" || {
    printf 'guarded-gh-pr-merge: WARNING: could not list the private base refs under refs/worktree/%s/ to delete them\n' \
      "$GUARDED_MERGE_PRIVATE_REF_TOOL" >&2
    return 0
  }
  while IFS= read -r ref; do
    [[ -n "$ref" ]] || continue
    git update-ref -d "$ref" || printf 'guarded-gh-pr-merge: WARNING: could not delete the private base ref %s\n' "$ref" >&2
  done <<<"$refs"
}

# refs/worktree/<tool>/<branch>.
private_base_ref() {
  printf 'refs/worktree/%s/%s' "$1" "$2"
}

# Fetch origin's <branch> into private_base_ref <tool> <branch> in <repo>.
# Success prints that ref on stdout, and any warning git printed (a failed
# background maintenance run, say) on stderr, naming the branch and repo; a
# failure prints git's stderr, unchanged, on stdout and returns git's status,
# so the caller decides what a failed refresh means.
fetch_private_base() {
  local repo_root="$1" branch="$2" tool="$3" ref err="" rc=0
  ref="$(private_base_ref "$tool" "$branch")"
  err="$(git -C "$repo_root" fetch --quiet --no-tags --no-write-fetch-head --refmap= origin "+refs/heads/${branch}:${ref}" 2>&1 >/dev/null)" || rc=$?
  if (( rc != 0 )); then
    printf '%s' "$err"
    return "$rc"
  fi
  if [[ -n "$err" ]]; then
    printf 'guarded-gh-pr-merge: git fetch of origin/%s in %s reported:\n%s\n' "$branch" "$repo_root" "$err" >&2
  fi
  printf '%s' "$ref"
}

# Probe origin for the EXACT branch refs/heads/<base> (#5938 review round 2):
# ``ls-remote --exit-code origin <base>`` also matched a TAG or any ref whose
# name ENDS in <base>, reading an absent branch as present. Prints the verdict
# on line 1: 0 the branch exists, 2 the probe succeeded and it does not, else
# the probe's own failing status (never 2: a transport failure is never read as
# absence); line 2 is whatever git printed besides ref lines.
probe_remote_base_branch() {
  local repo_root="$1" base_ref="$2" out rc=0 line verdict=2 err=""
  out="$(git -C "$repo_root" ls-remote --heads origin "refs/heads/${base_ref}" 2>&1)" || rc=$?
  while IFS= read -r line; do
    if [[ "$line" == *$'\t'"refs/heads/${base_ref}" ]]; then
      verdict=0
    elif [[ -n "$line" && "$line" != *$'\t'refs/heads/* ]]; then
      err+="${err:+ }${line}"
    fi
  done <<<"$out"
  if (( rc != 0 )); then
    verdict="$rc"
    (( rc != 2 )) || verdict=1
  fi
  printf '%s\n%s' "$verdict" "$err"
}

# What git printed during probe_remote_base_branch, from its answer $1 (every line
# after the verdict): a quiet probe reads "<none captured>", never the verdict,
# although $(...) strips the newline that would have ended an empty line 2.
probe_diagnostic() {
  local rest="${1#"${1%%$'\n'*}"}"
  rest="${rest#$'\n'}"
  printf '%s' "${rest:-<none captured>}"
}

# A FAILED base refresh (hstack#1407) resolves the gate before ANY ref is read
# (hstack#5709, section #5932): a private ref left by an earlier fetch is not
# provably current, so its tree never decides the policy. ls-remote
# disambiguates: a base genuinely ABSENT on the remote (rc 2) takes the strict
# default 1; a base that EXISTS but was unfetchable, or a probe that itself
# failed, prints the INVALID sentinel naming git's fetch error and the probe's.
# The strict default keeps git's diagnostics too, on stderr, never on stdout.
resolve_after_failed_base_fetch() {
  local repo_root="$1" base_ref="$2" read_ref="$3" fetch_err="$4" lsr_rc probe probe_err kind
  probe="$(probe_remote_base_branch "$repo_root" "$base_ref")"
  lsr_rc="${probe%%$'\n'*}"
  probe_err="$(probe_diagnostic "$probe")"
  if [[ "$lsr_rc" -eq 2 ]]; then
    printf 'guarded-gh-pr-merge: git fetch of origin/%s in %s failed (%s); ls-remote confirmed the branch is absent, so the strict default applies (probe stderr: %s)\n' \
      "$base_ref" "$repo_root" "${fetch_err:-<none captured>}" "$probe_err" >&2
    printf '1'
    return 0
  fi
  kind="base-ref-unreadable"
  if git -C "$repo_root" rev-parse --verify --quiet "${read_ref}^{commit}" >/dev/null 2>&1; then
    kind="base-ref-stale"
  fi
  printf 'INVALID:%s:origin/%s could not be refreshed before reading review.medium_blocks_merge (git fetch failed: %s; ls-remote rc=%s: %s); refusing to resolve the base-owned gate from a possibly-stale or missing ref' "$kind" "$base_ref" "${fetch_err:-<none captured>}" "$lsr_rc" "$probe_err"
}

# The ref every base-owned reader reads <base> from: the private ref the refresh
# writes when an origin remote is configured; with no origin remote (an offline
# or hermetic setup) nothing is fetched and the local origin/<base> is read as-is.
base_read_ref() {
  local repo_root="$1" base_ref="$2"
  if git -C "$repo_root" remote get-url origin >/dev/null 2>&1; then
    private_base_ref "$GUARDED_MERGE_PRIVATE_REF_TOOL" "$base_ref"
  else
    printf 'origin/%s' "$base_ref"
  fi
}

resolve_medium_blocks_merge() {
  # hstack#1331: ``review.medium_blocks_merge`` from the BASE branch config ONLY, never the PR working tree, which may
  # hold the PR's own ``.hstack.yaml``. ``$1`` is the PR base ref name, default ``main``. The base is ALWAYS refreshed
  # first (hstack#1407, #1351). Prints ``1`` (enabled, also for a base with no config or an absent base branch), ``0``
  # (advisory), or ``INVALID:<detail>`` for a value that is no YAML boolean or a base that exists but cannot be read:
  # the caller refuses the merge on it, as the PyYAML ``load_config`` would (hstack#1357).
  local repo_root base_ref base_config probe lsr_rc show_err fetch_err fetch_rc tree_names tree_rc read_ref
  fetch_err=""
  fetch_rc=0
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  base_ref="${1:-main}"
  read_ref="$(base_read_ref "$repo_root" "$base_ref")"
  # hstack#1407: when an origin remote is configured, ALWAYS refresh
  # ``origin/<base>`` BEFORE reading the knob so the gate reflects the CURRENT
  # remote base, not a possibly-STALE local tracking ref. The prior code fetched
  # ONLY when ``origin/<base>`` was ABSENT, so a stale-but-present ref read an OLD
  # advisory value while the base had since enabled strict medium-blocking — a
  # fail-OPEN hole letting a PR with blocking MEDIUM findings merge. The
  # +<src>:<dst> refspec force-updates the tracking ref in every clone shape (a
  # bare ``fetch origin <base>`` in a single-branch / narrow-refspec clone updates
  # only FETCH_HEAD). ``2>&1 >/dev/null`` keeps the fetch stderr (for the loud
  # refusal below) and drops stdout. With NO origin remote (an offline / hermetic
  # setup) there is nothing to be stale against, so the local tracking ref is the
  # sole source of truth and is read as-is.
  if git -C "$repo_root" remote get-url origin >/dev/null 2>&1; then
    # Capture the fetch rc via the ``if``-condition form (errexit-exempt) so a
    # failing fetch never trips ``set -e`` — even if a future edit adds
    # ``shopt -s inherit_errexit`` or calls this function as a plain statement —
    # while still recording the real rc, matching the ls-tree/ls-remote captures
    # below. ``2>&1 >/dev/null`` keeps the fetch stderr in fetch_err, drops stdout.
    # fetch_private_base writes only this worktree's own ref (hstack#5742).
    if fetch_err="$(fetch_private_base "$repo_root" "$base_ref" "$GUARDED_MERGE_PRIVATE_REF_TOOL")"; then
      fetch_rc=0
      fetch_err=""
    else
      fetch_rc=$?
    fi
  fi
  if [[ "$fetch_rc" -ne 0 ]]; then
    resolve_after_failed_base_fetch "$repo_root" "$base_ref" "$read_ref" "$fetch_err"
    return 0
  fi
  base_config="$(git -C "$repo_root" show "${read_ref}:.hstack.yaml" 2>/dev/null || true)"
  if [[ -z "$base_config" ]]; then
    # Still no config. Two paths take the canonical strict default; the third
    # is a real failure that must surface loudly (hstack#1357 DESIGN_CONFLICT):
    #   (a) origin/<base> resolves but carries no .hstack.yaml at that ref — the
    #       base genuinely has no config. Strict default 1 is correct.
    #   (b) origin/<base> does NOT resolve AND the branch is genuinely absent on
    #       the remote (ls-remote rc 2) — a test repo, or a first-adoption PR
    #       that ADDS the knob. Strict default 1 is correct.
    #   (c) origin/<base> does NOT resolve but the branch EXISTS on the remote
    #       (ls-remote rc 0) or the probe itself failed (other rc) — the base was
    #       unfetchable/unreadable due to a real fetch/auth/network failure. Fail
    #       LOUD via the INVALID sentinel rather than defaulting advisory and
    #       silently disabling a consumer's opted-in true (the caller turns
    #       INVALID:* into a merge refusal).
    if git -C "$repo_root" rev-parse --verify --quiet "${read_ref}^{commit}" >/dev/null 2>&1; then
      # origin/<base> resolves but base_config is empty. Two sub-cases: the ref
      # genuinely carries no .hstack.yaml (absent → strict default 1), OR the
      # .hstack.yaml BLOB was unreadable while its tree is present (a blob:none
      # partial clone that could not lazily fetch it, or a real read/network
      # failure). ls-tree reads the TREE — present with the commit even under
      # blob:none — so a path it LISTS but ``git show`` could not read is a real
      # read failure that must fail LOUD, not silently assume strict. The prior
      # ``2>/dev/null || true`` on the show collapsed both into strict (hstack#1381).
      # ``ls-tree`` reads the TREE. A previous ``2>/dev/null | grep`` collapsed a
      # FAILED ls-tree (a tree-filtered partial clone whose lazy fetch failed, or
      # a network/auth error) into the same empty result as a genuinely-absent
      # path, then fell through to the strict default — silently guessing the
      # base policy (hstack#1381 review MEDIUM). Capture stdout + rc separately;
      # ls-tree's own stderr flows to the CI log for diagnosis.
      if tree_names="$(git -C "$repo_root" ls-tree --name-only "$read_ref" .hstack.yaml)"; then
        tree_rc=0
      else
        tree_rc=$?
      fi
      if [[ "$tree_rc" -ne 0 ]]; then
        printf 'INVALID:base-tree-unreadable:origin/%s tree could not be read (git ls-tree rc=%s; see git stderr above); refusing to guess whether .hstack.yaml is present rather than silently assuming the strict default' "$base_ref" "$tree_rc"
        return 0
      fi
      # Herestring, not ``printf | grep -Fxq``: ``grep -q`` exits on the first
      # match, so the producer can die of SIGPIPE and pipefail promotes 141;
      # inside an ``if`` condition that INVERTS the test (hstack CI 96957373263).
      if grep -Fxq '.hstack.yaml' <<<"$tree_names"; then
        show_err="$(git -C "$repo_root" show "${read_ref}:.hstack.yaml" 2>&1 >/dev/null || true)"
        printf 'INVALID:base-config-unreadable:origin/%s:.hstack.yaml is tracked but its blob could not be read (partial-clone lazy fetch or network/auth failure); git: %s' "$base_ref" "$show_err"
        return 0
      fi
      printf '1'
      return 0
    fi
    probe="$(probe_remote_base_branch "$repo_root" "$base_ref")"
    lsr_rc="${probe%%$'\n'*}"
    if [[ "$lsr_rc" -eq 2 ]]; then
      printf '1'
      return 0
    fi
    printf 'INVALID:base-ref-unreadable:origin/%s could not be read in %s (ls-remote rc=%s: the branch exists on the remote or the probe failed on network/auth; probe stderr: %s); refusing to guess the base-owned review.medium_blocks_merge policy' "$base_ref" "$repo_root" "$lsr_rc" "$(probe_diagnostic "$probe")"
    return 0
  fi
  # ``base_config`` is present and TRUSTED: it came from ``git show
  # origin/<base>:.hstack.yaml`` (the base branch, NOT the PR checkout — the
  # #1331/#456 security invariant), i.e. the SAME bytes hstack.config.load_config
  # reads. Resolve review.medium_blocks_merge with PyYAML ALONE so the gate
  # agrees with the authoritative loader for EVERY YAML shape (nested / flow /
  # quoted / anchored / aliased / duplicate keys / inline comments) BY
  # CONSTRUCTION. The hand-rolled fallback lexer kept losing that shape-space
  # race round after round (hstack#1381: nested review, flow-style, NUL, an
  # unseparated ``#``), so it is GONE: python re-reads the raw bytes itself
  # (NUL-safe, unlike a bash command-substitution capture that strips NUL) and,
  # on a runner WITHOUT PyYAML, fails CLOSED to the strict default rather than
  # guess — matching the own-pr classifier's no-PyYAML path. Prints
  # ``1`` (enabled) | ``0`` (advisory) | ``INVALID:<detail>``.
  READ_REF="$read_ref" REPO_ROOT="$repo_root" \
    GH_BOUNDED_READ_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_bounded_read.py" python3 - <<'PY'
import sys
sys.path[:] = [entry for entry in sys.path if entry]  # never the checkout: its argparse.py would run as this gate
import importlib.util
import os
import subprocess

read_ref = os.environ["READ_REF"]
repo_root = os.environ["REPO_ROOT"]

try:
    spec = importlib.util.spec_from_file_location("gh_bounded_read", os.environ["GH_BOUNDED_READ_PY"])
    reader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reader)
    proc = reader.bounded_read(
        ["git", "-C", repo_root, "show", f"{read_ref}:.hstack.yaml"], f"git show {read_ref}:.hstack.yaml", raw=True
    )
except (OSError, ImportError, subprocess.SubprocessError) as exc:
    # The bash pre-check proved the config present, so a failure here is a real error: said, never defaulted.
    print("INVALID:base-config-read-failed:" + " ".join(str(exc).split()))
    sys.exit(0)
if proc.returncode != 0:
    stderr = reader.read_failure(proc) or proc.stderr.strip()[:200]
    print(f"INVALID:base-config-read-failed:git show rc={proc.returncode}: {stderr!r}")
    sys.exit(0)
raw = proc.stdout.encode("utf-8", "surrogateescape")  # the very bytes git printed
if b"\x00" in raw:
    print(
        "INVALID:base-config-contains-nul:base .hstack.yaml contains a NUL byte, "
        "which load_config (PyYAML) rejects; refusing to guess the review policy"
    )
    sys.exit(0)
try:
    text = raw.decode("utf-8")
except UnicodeDecodeError as exc:
    print("INVALID:base-config-not-utf8:" + " ".join(str(exc).split()))
    sys.exit(0)

try:
    import yaml
except ImportError:
    # PyYAML is a declared hstack dependency, so this only fires on a
    # misconfigured runner. Fail CLOSED to the strict default (block MEDIUM)
    # rather than a hand-rolled lexer that cannot match load_config across YAML's
    # shape space (hstack#1381 rounds 2-5); the own-pr classifier does the same.
    sys.stderr.write(
        "guarded-merge: PyYAML unavailable to resolve the base-owned "
        "review.medium_blocks_merge policy; failing CLOSED to the strict default "
        "(medium_blocks_merge=1). Install PyYAML on the runner.\n"
    )
    print("1")
    sys.exit(0)

# Mirror hstack.config.load_config EXACTLY: a non-mapping top level (incl. a
# null / comment-only document), a non-mapping ``review``, or a non-bool
# ``medium_blocks_merge`` are each rejected by the loader, so report INVALID
# (the caller turns it into a loud refusal) rather than guess; an absent
# review/key takes the strict default (the schema default is ``True``).
try:
    data = yaml.safe_load(text)
except yaml.YAMLError as exc:
    print("INVALID:base-config-unparseable:" + " ".join(str(exc).split()))
    sys.exit(0)
if not isinstance(data, dict):
    kind = "null/empty" if data is None else type(data).__name__
    print("INVALID:base-config-not-mapping:top-level YAML is " + kind)
    sys.exit(0)
review = data.get("review", {})
if review is None:
    review = {}
if not isinstance(review, dict):
    print("INVALID:review-not-mapping:review is " + type(review).__name__)
    sys.exit(0)
value = review.get("medium_blocks_merge", True)
if value is True:
    print("1")
elif value is False:
    print("0")
else:
    print("INVALID:review-value-not-boolean:" + type(value).__name__ + " " + repr(value))
PY
}

resolve_operator_allowed_signers() {
  # Read ``.hstack/operator_allowed_signers`` from GitHub's Git object API at
  # the exact ``baseRefOid`` returned by the PR API — NEVER from the PR or from
  # same-UID-writable local refs/FETCH_HEAD. A PR cannot enroll its own key, and
  # a concurrent local process cannot redirect the base trust root.
  #
  # Prints one of:
  #   * the file CONTENT (ssh ``allowed_signers`` format)
  #   * ``ABSENT`` — the base genuinely carries no signers file. NOT an error:
  #     the gate is opt-in and engages only when a PR ASSERTS operator
  #     authorization, at which point the Python gate refuses loudly because the
  #     assertion is unverifiable in this repo.
  #   * ``INVALID:<detail>`` — GitHub could not authenticate the exact commit,
  #     enumerate its complete tree, or decode the named blob. The caller turns
  #     this into a loud refusal rather than treating a probe failure as ABSENT.
  local repo_full_name="$1" base_commit="$2"
  local commit_json commit_identity actual_commit tree_sha tree_json tree_result
  local blob_sha blob_json blob_result
  if [[ ! "$repo_full_name" =~ ^[^/[:space:]]+/[^/[:space:]]+$ ]]; then
    printf 'INVALID:repo-malformed:cannot resolve operator signers for repository %q' "$repo_full_name"
    return 0
  fi
  if [[ ! "$base_commit" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'INVALID:base-oid-malformed:PR API returned non-canonical baseRefOid %q' "$base_commit"
    return 0
  fi
  if ! commit_json="$(gh api "repos/${repo_full_name}/git/commits/${base_commit}" 2>&1)"; then
    printf 'INVALID:base-commit-unreadable:GitHub could not read exact base commit %s: %s' \
      "$base_commit" "${commit_json:-<no diagnostic>}"
    return 0
  fi
  if ! commit_identity="$(printf '%s' "$commit_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,re,sys
row=json.load(sys.stdin)
commit=row.get("sha")
tree=(row.get("tree") or {}).get("sha")
if not isinstance(commit,str) or not re.fullmatch(r"[0-9a-f]{40}",commit): raise SystemExit(1)
if not isinstance(tree,str) or not re.fullmatch(r"[0-9a-f]{40}",tree): raise SystemExit(1)
print(commit+"|"+tree)')"; then
    printf 'INVALID:base-commit-malformed:GitHub returned malformed commit/tree identity for %s' "$base_commit"
    return 0
  fi
  IFS='|' read -r actual_commit tree_sha <<<"$commit_identity"
  if [[ "$actual_commit" != "$base_commit" ]]; then
    printf 'INVALID:base-commit-mismatch:requested %s but GitHub returned %s' "$base_commit" "$actual_commit"
    return 0
  fi
  if ! tree_json="$(gh api "repos/${repo_full_name}/git/trees/${tree_sha}?recursive=1" 2>&1)"; then
    printf 'INVALID:base-tree-unreadable:GitHub could not enumerate tree %s for base %s: %s' \
      "$tree_sha" "$base_commit" "${tree_json:-<no diagnostic>}"
    return 0
  fi
  if ! tree_result="$(printf '%s' "$tree_json" | OPERATOR_SIGNERS_PATH="$OPERATOR_ALLOWED_SIGNERS_PATH" "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,os,re,sys
row=json.load(sys.stdin)
nodes=row.get("tree")
if not isinstance(nodes,list): print("INVALID:tree-response-missing-list"); raise SystemExit
matches=[n for n in nodes if isinstance(n,dict) and n.get("path")==os.environ["OPERATOR_SIGNERS_PATH"]]
if not matches:
    truncated=row.get("truncated")
    if truncated is False: print("ABSENT")
    elif truncated is True: print("INVALID:tree-truncated-before-absence-proof")
    else: print("INVALID:tree-response-missing-truncated-boolean")
    raise SystemExit
if len(matches)!=1: print("INVALID:duplicate-tree-path"); raise SystemExit
node=matches[0]
sha=node.get("sha")
if node.get("type")!="blob" or not isinstance(sha,str) or not re.fullmatch(r"[0-9a-f]{40}",sha):
    print("INVALID:signers-path-is-not-canonical-blob"); raise SystemExit
print("BLOB:"+sha)')"; then
    printf 'INVALID:base-tree-malformed:failed to parse GitHub tree %s for base %s' "$tree_sha" "$base_commit"
    return 0
  fi
  case "$tree_result" in
    ABSENT) printf 'ABSENT'; return 0 ;;
    INVALID:*) printf '%s' "$tree_result"; return 0 ;;
    BLOB:*) blob_sha="${tree_result#BLOB:}" ;;
    *) printf 'INVALID:base-tree-malformed:unexpected tree parser result %q' "$tree_result"; return 0 ;;
  esac
  if ! blob_json="$(gh api "repos/${repo_full_name}/git/blobs/${blob_sha}" 2>&1)"; then
    printf 'INVALID:signers-blob-unreadable:GitHub could not read blob %s at base %s: %s' \
      "$blob_sha" "$base_commit" "${blob_json:-<no diagnostic>}"
    return 0
  fi
  if ! blob_result="$(printf '%s' "$blob_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import base64,json,sys
row=json.load(sys.stdin)
if row.get("encoding")!="base64" or not isinstance(row.get("content"),str): raise SystemExit(1)
encoded=row["content"].replace("\r","").replace("\n","")
raw=base64.b64decode(encoded,validate=True)
if b"\0" in raw: raise SystemExit(1)
sys.stdout.write(raw.decode("utf-8"))')"; then
    printf 'INVALID:signers-blob-malformed:blob %s is not canonical base64 UTF-8 allowed_signers content' "$blob_sha"
    return 0
  fi
  printf '%s' "$blob_result"
}

resolve_required_checks_raw() {
  local prefix required_checks_var configured_raw
  prefix="$(resolve_env_var_prefix)"

  if [[ -n "$prefix" ]]; then
    required_checks_var="${prefix}_REQUIRED_PR_CHECKS"
    configured_raw="${!required_checks_var:-}"
    if [[ -n "$configured_raw" ]]; then
      printf '%s' "$configured_raw"
      return 0
    fi
  fi

  configured_raw="${REQUIRED_PR_CHECKS:-}"
  if [[ -n "$configured_raw" ]]; then
    printf '%s' "$configured_raw"
    return 0
  fi

  local py_stderr repo_root config_path tmp_stderr
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  config_path="$repo_root/.hstack.yaml"
  if [[ -f "$config_path" ]]; then
    tmp_stderr="$(mktemp)"
    cleanup_required_checks_raw_stderr() {
      rm -f "${tmp_stderr:-}"
    }
    trap cleanup_required_checks_raw_stderr RETURN EXIT
    if ! configured_raw="$(
      python3 - "$config_path" 2>"$tmp_stderr" <<'PY'
import json
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8")
lines = text.splitlines()

class ConfigParseError(ValueError):
    pass

def strip_inline_comment(raw: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    at_item_start = True
    out: list[str] = []
    for ch in raw:
        if in_single:
            if ch == "'":
                in_single = False
            out.append(ch)
            at_item_start = False
            continue
        if in_double:
            if escaped:
                escaped = False
                out.append(ch)
                at_item_start = False
                continue
            if ch == "\\":
                escaped = True
                out.append(ch)
                at_item_start = False
                continue
            if ch == '"':
                in_double = False
            out.append(ch)
            at_item_start = False
            continue
        if ch == "#":
            break
        if ch == "'" and at_item_start:
            in_single = True
        elif ch == '"' and at_item_start:
            in_double = True
        out.append(ch)
        if not ch.isspace():
            at_item_start = ch in "[,"
    if in_single or in_double:
        raise ConfigParseError("required_pr_checks has an unterminated quote")
    return "".join(out).strip()

def clean(raw: str) -> str:
    raw = raw.strip()
    if raw.startswith("'") and raw.endswith("'"):
        return raw[1:-1].replace("''", "'").strip()
    if raw.startswith('"') and raw.endswith('"'):
        try:
            return json.loads(raw).strip()
        except json.JSONDecodeError as exc:
            raise ConfigParseError(
                f"invalid double-quoted required_pr_checks item: {exc}"
            ) from exc
    return raw

def parse_inline_list(raw: str) -> list[str]:
    raw = strip_inline_comment(raw)
    if not raw.endswith("]"):
        raise ConfigParseError("inline required_pr_checks list is missing closing ']'")
    inner = raw[1:-1]
    in_single = False
    in_double = False
    escaped = False
    at_item_start = True
    current: list[str] = []
    items: list[str] = []
    for ch in inner:
        if ch == "," and not in_single and not in_double:
            item = clean("".join(current))
            if item:
                items.append(item)
            current = []
            at_item_start = True
            continue
        if in_single:
            if ch == "'":
                in_single = False
            current.append(ch)
            at_item_start = False
            continue
        if in_double:
            if escaped:
                escaped = False
                current.append(ch)
                at_item_start = False
                continue
            if ch == "\\":
                escaped = True
                current.append(ch)
                at_item_start = False
                continue
            if ch == '"':
                in_double = False
            current.append(ch)
            at_item_start = False
            continue
        if ch == "'" and at_item_start:
            in_single = True
        elif ch == '"' and at_item_start:
            in_double = True
        current.append(ch)
        if not ch.isspace():
            at_item_start = False
    if in_single or in_double:
        raise ConfigParseError("inline required_pr_checks list has an unterminated quote")
    item = clean("".join(current))
    if item:
        items.append(item)
    return items

for index, line in enumerate(lines):
    match = re.match(r"^(?P<indent>[ \t]*)required_pr_checks:[ \t]*(?P<value>.*)$", line)
    if not match:
        continue
    value = strip_inline_comment(match.group("value"))
    checks: list[str] = []
    if value:
        if value.startswith("["):
            checks.extend(parse_inline_list(value))
        else:
            checks.extend(clean(item) for item in value.split(",") if clean(item))
    else:
        base_indent = len(match.group("indent").expandtabs(2))
        for child in lines[index + 1:]:
            stripped = child.strip()
            if not stripped or stripped.startswith("#"):
                continue
            indent = len(child[: len(child) - len(child.lstrip())].expandtabs(2))
            if indent <= base_indent:
                break
            item = re.match(r"^[ \t]*-[ \t]*(?P<value>.*)$", child)
            if item:
                check = clean(strip_inline_comment(item.group("value")))
                if check:
                    checks.append(check)
    print(",".join(checks))
    break
PY
    )"; then
      py_stderr="$(cat "$tmp_stderr")"
      cleanup_required_checks_raw_stderr
      trap - RETURN EXIT
      echo "ERROR: failed to parse required_pr_checks from ${config_path}: ${py_stderr:-no stderr}" >&2
      exit 1
    fi
    cleanup_required_checks_raw_stderr
    trap - RETURN EXIT
    printf '%s' "$configured_raw"
    return 0
  fi
}

resolve_configured_required_checks_json() {
  local configured_raw
  if ! configured_raw="$(resolve_required_checks_raw)"; then
    exit 1
  fi

  if [[ -z "$configured_raw" ]]; then
    return 2
  fi

  python3 - "$configured_raw" <<'PY'
import json
import sys

raw = sys.argv[1]
checks = [item.strip() for item in raw.split(",") if item.strip()]
print(json.dumps(checks))
PY
}

# Tests-green presence config (hstack#1182). Comma-separated check names;
# at least one must be COMPLETED+SUCCESS on the PR head before any merge
# proceeds (the non-vacuous half of the tests-green gate: an EMPTY rollup
# — run not yet created, broken workflow file — must REFUSE, not pass).
# The default covers both fleet aggregate shapes: ``ci`` (QTP's bare
# aggregate job id) and ``CI gate`` (the canonical ci.yml template's
# display name; also hstack's own). The literal value ``none`` is the
# explicit loud opt-out for consumers that genuinely run no CI — the
# opt-out is always announced on stderr, never silent. Resolution:
# ``<PREFIX>_TESTS_GREEN_PRESENCE_CHECKS`` env var first, then the
# unprefixed ``TESTS_GREEN_PRESENCE_CHECKS`` fallback, then the default.
resolve_tests_green_presence_raw() {
  local prefix="$1"
  local var_name configured_raw
  if [[ -n "$prefix" ]]; then
    var_name="${prefix}_TESTS_GREEN_PRESENCE_CHECKS"
    configured_raw="${!var_name:-}"
    if [[ -n "$configured_raw" ]]; then
      printf '%s' "$configured_raw"
      return 0
    fi
  fi
  configured_raw="${TESTS_GREEN_PRESENCE_CHECKS:-}"
  if [[ -n "$configured_raw" ]]; then
    printf '%s' "$configured_raw"
    return 0
  fi
  printf '%s' "ci,CI gate"
}

# Waive-FAILED names (hstack#1919). The timed focus window that exported
# <PREFIX>_TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES is retired, so no merge carries a
# required focus generation any more: the knob is never honoured. A set value is
# announced and IGNORED, and a failed or cancelled row still refuses the merge.
resolve_tests_green_waive_failed_raw() {
  local prefix="$1"
  local var_name configured_raw=""
  if [[ -n "$prefix" ]]; then
    var_name="${prefix}_TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES"
    configured_raw="${!var_name:-}"
  fi
  if [[ -z "$configured_raw" ]]; then
    configured_raw="${TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES:-}"
  fi
  if [[ -z "$configured_raw" ]]; then
    return 0
  fi
  printf 'NOTICE: TESTS_GREEN_WAIVE_FAILED_CHECK_NAMES is set (%s) but timed focus-review generations are retired, so it is IGNORED: a failed row still refuses the merge (hstack#1919).\n' \
    "$configured_raw" >&2
  return 0
}

# Consumer-specific tests-green exemptions (hstack#1414). Comma-separated
# check-row names that a consumer-side POLICY intentionally leaves
# NON-TERMINAL, merged ON TOP of the built-in review-row exemptions (never
# replacing them). Case-insensitive, whitespace-trimmed. An entry ending in
# ``/`` is a PREFIX match, so one entry covers a dynamic per-PR context family
# (``focus-review/deferred-ci/`` covers ``focus-review/deferred-ci/pr-4868``);
# every other entry is an exact whole-name match.
#
# The knob NEVER waives a genuinely failing row: a named row is skipped only
# when it is non-terminal (QUEUED / IN_PROGRESS / pending) or already carries
# an allowed conclusion. A named row that is COMPLETED with FAILURE /
# TIMED_OUT / STARTUP_FAILURE / ACTION_REQUIRED / CANCELLED still REFUSES the
# merge — an exemption declares "this row is deliberately never going to
# report", NOT "ignore this row when it reports red". Every applied waiver is
# announced on stderr, never silent.
#
# hstack stays policy-agnostic: it learns the generic shape, never the
# consumer policy. The motivating case is QTP focus-review mode, which
# deliberately defers the PR test lanes and stamps ``pr-ci/expected`` +
# ``focus-review/deferred-ci/pr-<N>`` pending, the agent review alone gating
# the merge inside an ACTIVE focus window (QTP operator directive 2026-07-16).
#
# Default empty = today's behavior exactly. Resolution:
# ``<PREFIX>_TESTS_GREEN_EXEMPT_CHECK_NAMES`` env var first, then the
# unprefixed ``TESTS_GREEN_EXEMPT_CHECK_NAMES`` fallback, then the empty
# default.
resolve_tests_green_exempt_raw() {
  local prefix="$1"
  local var_name configured_raw
  if [[ -n "$prefix" ]]; then
    var_name="${prefix}_TESTS_GREEN_EXEMPT_CHECK_NAMES"
    configured_raw="${!var_name:-}"
    if [[ -n "$configured_raw" ]]; then
      printf '%s' "$configured_raw"
      return 0
    fi
  fi
  configured_raw="${TESTS_GREEN_EXEMPT_CHECK_NAMES:-}"
  if [[ -n "$configured_raw" ]]; then
    printf '%s' "$configured_raw"
    return 0
  fi
  printf '%s' ""
}

# The ``merge_gate:`` knobs (pre-merge hook directory, never-waived checks,
# advisory checks), read from the BASE branch ``.hstack.yaml`` exactly like
# review.medium_blocks_merge: ``origin/<base>`` was refreshed (into base_read_ref)
# and proven readable by resolve_medium_blocks_merge before this runs, so a PR cannot relax its own
# gate by editing the knobs in its diff. A base that carries no config (or a
# base branch absent on the remote, which that resolver already accepted) takes
# the defaults, which reproduce the gate as it was before these knobs existed.
# Prints three lines: the hook directory, the never-waived names and the
# advisory patterns (comma-separated). Returns non-zero, naming the cause, on a
# malformed value or a missing helper -- the caller refuses the merge.
resolve_merge_gate_knobs() {
  local base_ref="$1"
  local repo_root helper source_label tree_names read_ref
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/merge_gate_knobs.py"
  source_label="origin/${base_ref}:.hstack.yaml"
  read_ref="$(base_read_ref "$repo_root" "$base_ref")"
  if [[ ! -f "$helper" ]]; then
    printf 'REFUSED: the merge_gate knob reader %s is missing, so the base-owned merge_gate block cannot be read. Re-run hstack sync to restore it.\n' "$helper" >&2
    return 1
  fi
  if ! git -C "$repo_root" rev-parse --verify --quiet "${read_ref}^{commit}" >/dev/null; then
    printf '' | python3 "$helper" resolve --include-rule --source "$source_label"
    return
  fi
  tree_names="$(git -C "$repo_root" ls-tree --name-only "$read_ref" .hstack.yaml)" || return 1
  if [[ "$tree_names" != ".hstack.yaml" ]]; then
    printf '' | python3 "$helper" resolve --include-rule --source "$source_label"
    return
  fi
  git -C "$repo_root" show "${read_ref}:.hstack.yaml" | python3 "$helper" resolve --include-rule --source "$source_label"
}

# Consumer pre-merge checks (ported from QTP 2026-09-23/25). A check that needs
# the UNION of the PR head and the CURRENT base tip, or that must hold on every
# merge route whatever waiver a route carries, cannot live in a CI lane: a
# focus-waiver merge or a MEDIUM deferral does not wait for one. So each hook in
# ``merge_gate.pre_merge_checks_dir`` runs at the merge boundary, LAST, against
# the exact head ``--match-head-commit`` pins, as
#   <hook> <owner/repo> <pr> <validated-head-sha> <base-ref>
# from the repository root, with the base-owned never-waived names in
# ``HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS`` and the focus-shed names in
# ``HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS``; ``HSTACK_MERGE_GATE_BASE_READ_REF``
# names the base ref this run reads. No waiver variable is consulted.
#
# The directory's ABSENCE declares no hooks. Its PRESENCE is a declaration: a
# directory holding no ``*.sh``, or a hook that is not an executable file, refuses. They run in name
# order, followup-dismissals.sh after all others (its answer is live). Hooks must be READ-ONLY -- they also run
# under --check-only -- and their stdout is sent to stderr so the check-only
# JSON on stdout stays the only thing there.
list_pre_merge_hooks() {
  local hooks_dir="$1"
  if [[ ! -d "$hooks_dir" ]]; then
    printf 'REFUSED: pre-merge check path %s exists but is not a directory -- the consumer pre-merge checks cannot be read.\n' "$hooks_dir" >&2
    return 1
  fi
  local listed
  listed="$(find "$hooks_dir" -maxdepth 1 -name '*.sh' | LC_ALL=C sort | awk '/\/followup-dismissals\.sh$/ {live = $0; next} {print} END {if (live != "") print live}')" || return 1
  if [[ -z "$listed" ]]; then
    printf 'REFUSED: %s exists but holds no *.sh check -- a declared check directory that runs nothing is a guard silently removed.\n' "$hooks_dir" >&2
    return 1
  fi
  printf '%s\n' "$listed"
}

run_one_pre_merge_hook() {
  local hook="$1" repo_root="$2" repo_full_name="$3" pr_number="$4" head_sha="$5" base_ref="$6" never_waived="$7"
  local focus_shed="$8"
  if [[ ! -f "$hook" || ! -x "$hook" ]]; then
    printf 'REFUSED: pre-merge check %s is not an executable file -- refusing rather than skipping it.\n' "$hook" >&2
    return 1
  fi
  printf 'pre-merge check: %s for PR #%s @ %s onto %s\n' "$(basename "$hook")" "$pr_number" "$head_sha" "$base_ref" >&2
  local hook_rc=0
  (cd "$repo_root" && HSTACK_MERGE_GATE_NEVER_WAIVED_CHECKS="$never_waived" \
    HSTACK_MERGE_GATE_FOCUS_SHED_CHECKS="$focus_shed" \
    HSTACK_MERGE_GATE_BASE_READ_REF="$(base_read_ref "$repo_root" "$base_ref")" \
    "$hook" "$repo_full_name" "$pr_number" "$head_sha" "$base_ref" >&2) || hook_rc=$?
  if [[ "$hook_rc" -ne 0 ]]; then
    printf 'REFUSED: pre-merge check %s exited %s for PR #%s @ %s -- see its report above. No waiver applies to it.\n' \
      "$(basename "$hook")" "$hook_rc" "$pr_number" "$head_sha" >&2
    return 1
  fi
}

run_consumer_pre_merge_checks() {
  local repo_full_name="$1" pr_number="$2" head_sha="$3" base_ref="$4" checks_dir="$5" never_waived="$6"
  local focus_shed="$7"
  local repo_root hooks_dir listed hook
  repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
  hooks_dir="${repo_root}/${checks_dir}"
  if [[ ! -e "$hooks_dir" ]]; then
    return 0
  fi
  listed="$(list_pre_merge_hooks "$hooks_dir")" || return 1
  while IFS= read -r hook; do
    run_one_pre_merge_hook "$hook" "$repo_root" "$repo_full_name" "$pr_number" "$head_sha" "$base_ref" "$never_waived" \
      "$focus_shed" || return 1
  done <<<"$listed"
}

# The repository's merge hold (merge_hold.py), read last: it can only add a wait to a merge every gate accepted.
# Returns 1 when the merge waits. A reader that is missing or breaks is named and holds nothing: refusing there
# would stop every merge for good. merge_hold_state.py says what an unreadable hold means.
merge_hold_lets_through() {
  local helper rc=0
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/merge_hold.py"
  if [[ ! -f "$helper" ]]; then
    printf 'guarded-gh-pr-merge: NOTE %s is missing (re-run hstack sync); merges are not checked against a merge hold\n' "$helper" >&2
    return 0
  fi
  python3 "$helper" --repo "$1" check --pr "$2" --head "$3" >/dev/null || rc=$?
  [[ "$rc" -ne 16 ]] || return 1
  [[ "$rc" -eq 0 ]] || printf 'WARNING: the merge hold check of PR #%s broke (exit %s); no hold is applied\n' "$2" "$rc" >&2
}

# The PR itself, read once more: a label, a state, a base or a conflict that changed while the gates ran.
# merge_final_read.py holds the rule and prints the refusal; its exit status is returned (9: do-not-merge).
final_read_lets_through() {
  local helper pull
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/merge_final_read.py"
  if [[ ! -f "$helper" ]]; then
    printf 'guarded-gh-pr-merge: NOTE %s is missing (re-run hstack sync); the PR is not read again\n' "$helper" >&2
    return 0
  fi
  if ! pull="$(pr_view_json_read "$2" "$1" state,isDraft,mergeable,mergeStateStatus,headRefOid,baseRefName,labels)"; then
    printf 'REFUSED: PR #%s could not be read again right before the merge\n' "$2" >&2
    return 1
  fi
  "$OPERATOR_SIGNOFF_PYTHON" -I "$helper" --pr "$2" --head "$3" --base "$4" <<<"$pull"
}

# The PR's writer lease, read once more: the preflight and the janitor read it before this script starts, and the gates
# take minutes. merge_writer_lease.py holds the rule and prints the refusal; a missing one is named and refuses nothing.
writer_lease_lets_through() {
  local helper root
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/merge_writer_lease.py"
  if [[ ! -f "$helper" ]]; then
    printf 'guarded-gh-pr-merge: NOTE %s is missing (re-run hstack sync); the writer lease is not read again\n' "$helper" >&2
    return 0
  fi
  root="$(git rev-parse --show-toplevel)" || return 1
  python3 "$helper" "$1" "$root"
}

# The size limits (founders' decision, 24 December 2026): size_merge_gate.py runs the size check on the exact head and
# prints the refusal, under every merge.gate. $4 is the PR's JSON: its body may carry the check's own way out.
size_limits_let_through() {
  local helper root
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/size_merge_gate.py"
  if [[ ! -f "$helper" ]]; then
    printf 'guarded-gh-pr-merge: REFUSED: %s is missing: re-run hstack sync, then merge\n' "$helper" >&2
    return 1
  fi
  root="$(git rev-parse --show-toplevel)" || return 1
  python3 "$helper" --pr "$1" --head "$2" --base-branch "$3" --repo-root "$root" <<<"$4"
}

# Detects an explicit caller-supplied ``--match-head-commit`` among the
# passthrough ``gh pr merge`` args so the default head-SHA pin
# (hstack#1182 TOCTOU fix) never double-applies it.
merge_args_contain_match_head_commit() {
  local arg
  for arg in "$@"; do
    if [[ "$arg" == "--" ]]; then
      return 1
    fi
    if [[ "$arg" == "--match-head-commit" || "$arg" == --match-head-commit=* ]]; then
      return 0
    fi
  done
  return 1
}

# Prints the value of a caller-supplied ``--match-head-commit`` (either
# ``--match-head-commit <sha>`` or ``--match-head-commit=<sha>``), first
# occurrence wins, stopping at ``--``. Prints nothing when the separated
# form has no following value — the equality gate then refuses, which is
# the right call for an argv that gh itself would reject.
merge_args_match_head_commit_value() {
  local arg expect_value=0
  for arg in "$@"; do
    if [[ "$expect_value" == 1 ]]; then
      printf '%s' "$arg"
      return 0
    fi
    if [[ "$arg" == "--" ]]; then
      return 0
    fi
    if [[ "$arg" == --match-head-commit=* ]]; then
      printf '%s' "${arg#--match-head-commit=}"
      return 0
    fi
    if [[ "$arg" == "--match-head-commit" ]]; then
      expect_value=1
    fi
  done
  return 0
}

# True when the passthrough ``gh pr merge`` args already choose a merge method:
# ``--merge``/``--squash``/``--rebase`` (bare or ``=value``), or the short
# letter ``m``/``s``/``r`` anywhere in a pflag cluster before its first
# value-taking letter (``-s``, ``-ds``; in ``-bs`` the ``s`` is the body).
# Separated option values are skipped through ``merge_arg_takes_a_separate_value``
# so ``--body --squash`` is a body, not a method, and the scan stops at ``--``.
#
# Without a method gh refuses non-interactively and prints its usage -- 50
# lines directly under this script's own "revalidated ... at the final merge
# boundary" line, so the dump reads as the GATE refusing. It misdirected an
# operator for a full cycle on a consumer PR (hstack#1766).
merge_args_contain_merge_method() {
  local -a args=("$@")
  local i tok rest ch
  for ((i = 0; i < ${#args[@]}; i++)); do
    tok="${args[$i]}"
    case "$tok" in
      --) return 1 ;;
      --merge|--squash|--rebase|--merge=*|--squash=*|--rebase=*) return 0 ;;
      --*=*) continue ;;
      --*|-) ;;
      -?*)
        rest="${tok#-}"
        while [[ -n "$rest" ]]; do
          ch="${rest:0:1}"
          case "$ch" in m|s|r) return 0 ;; esac
          [[ "$_MERGE_SHORT_VALUE_LETTERS" == *"$ch"* ]] && break
          rest="${rest:1}"
        done
        ;;
    esac
    if merge_arg_takes_a_separate_value "$tok"; then
      i=$((i + 1))
    fi
  done
  return 1
}

# True when the passthrough args un-arm a server-side auto-merge instead of
# merging: a bare ``--disable-auto`` wins over an earlier ``--disable-auto=x``
# and vice versa (gh applies the LAST one), exactly as the ``.safety-hooks``
# gh wrapper classifies it. An un-arm takes no merge method and leaves the PR
# OPEN, so neither the ``--squash`` default nor the merged-state read-back
# below applies to it.
merge_args_disable_auto_unarm() {
  local -a args=("$@")
  local i tok unarm=0
  for ((i = 0; i < ${#args[@]}; i++)); do
    tok="${args[$i]}"
    case "$tok" in
      --) break ;;
      --disable-auto) unarm=1 ;;
      --disable-auto=*) unarm=0 ;;
    esac
    if merge_arg_takes_a_separate_value "$tok"; then
      i=$((i + 1))
    fi
  done
  [[ "$unarm" == 1 ]]
}

# ``gh pr view <pr> --repo <repo> --json <fields>`` over REST (gh_pr_view_rest.py), same shape and enum values:
# GitHub's GraphQL burst limit refuses gh pr view while REST answers (hstack#6502). A failed REST read falls back to
# gh pr view, named on stderr; failing both ways exits non-zero. Run by the non-shim interpreter (hstack#1600).
# HSTACK_PR_VIEW_TRANSPORT=graphql is the kill switch; without the helper (a partial sync) gh pr view is used, named.
pr_view_json_read() {
  local helper
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_pr_view_rest.py"
  if [[ "${HSTACK_PR_VIEW_TRANSPORT:-}" == graphql ]]; then
    gh pr view "$1" --repo "$2" --json "$3"
    return
  fi
  if [[ ! -f "$helper" ]]; then
    echo "guarded-gh-pr-merge: NOTE ${helper} is missing (re-run hstack sync); reading PR #$1 with gh pr view (GraphQL), as before hstack#6502" >&2
    gh pr view "$1" --repo "$2" --json "$3"
    return
  fi
  "$OPERATOR_SIGNOFF_PYTHON" -I "$helper" "$1" --repo "$2" --json "$3"
}

# Read the PR state back after the merge call and print it on stdout. A failure to OBTAIN it (gh failing, or a payload
# the parser rejects) is diagnosed here and returns 12, so the caller never mistakes "could not read" for "read, and
# not merged" (hstack#1927).
merge_readback_state() {
  local repo_full_name="$1" pr_number="$2" merge_rc="$3"
  local tmp_stderr state_json state gh_rc=0 parse_rc=0
  tmp_stderr="$(mktemp)"
  # REST first, in the gh pr view shape (hstack#6502 PR C slice 2): see pr_view_json_read.
  state_json="$(pr_view_json_read "$pr_number" "$repo_full_name" state,mergedAt 2>"$tmp_stderr")" || gh_rc=$?
  if [[ "$gh_rc" != 0 ]]; then
    printf 'NOTE: PR #%s: gh pr merge exited %s and the PR state could not be read back (gh pr view exit=%s): %s\n' \
      "$pr_number" "$merge_rc" "$gh_rc" "$(cat "$tmp_stderr")" >&2
    rm -f "$tmp_stderr"
    return 12
  fi
  cat "$tmp_stderr" >&2
  state="$(printf '%s' "$state_json" | python3 -c 'import json,sys
print((json.load(sys.stdin).get("state") or "").strip())' 2>"$tmp_stderr")" || parse_rc=$?
  if [[ "$parse_rc" != 0 ]]; then
    printf 'NOTE: PR #%s: gh pr merge exited %s and the read-back payload could not be parsed (python3 exit=%s): %s; payload: %s. This read says nothing about the merge (hstack#1927)\n' \
      "$pr_number" "$merge_rc" "$parse_rc" "$(tr '\n' ' ' <"$tmp_stderr")" "${state_json:0:300}" >&2
    rm -f "$tmp_stderr"
    return 12
  fi
  rm -f "$tmp_stderr"
  printf '%s\n' "$state"
}

# The merge is a fact on GitHub, not a return code: gh pr merge has exited 0 having merged nothing (hstack#1766).
# So the PR state is read back. A zero gh status with a clean MERGED is a merge.
# Anything else (a timeout after GitHub took the merge, a failed branch deletion, a queued --auto) is ambiguous:
# merge_landing_state.py proves it by reads, from a checkout of that repository only; unproven is exit 12.
# guarded-gh-pr-merge-again.py names the ONE answer that is sent again: $6 holds gh's stderr, $7 why not to, the rest are
# the merge arguments with their head pin. A new process runs every gate again; no read after the merge call is a stored one.
verify_merge_consummated() {
  local repo_full_name="$1" pr_number="$2" merge_rc="$3" head_sha="$4" base_ref="$5" said="$6" never="$7"
  local state="" readback_rc=0 again_rc=3 words=""
  shift 7
  export HSTACK_GH_POLL_FLOOR_SECONDS=0
  if [[ "$merge_rc" != 0 ]]; then
    again_rc=0
    words="$("$OPERATOR_SIGNOFF_PYTHON" -I "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/guarded-gh-pr-merge-again.py" \
      --pr "$pr_number" --said "$said" --never "$never")" || again_rc=$?
    words=" gh pr merge said: ${words:-(guarded-gh-pr-merge-again.py gave no answer; if it is missing, re-run hstack sync)}"
  fi
  rm -f "$said"
  state="$(merge_readback_state "$repo_full_name" "$pr_number" "$merge_rc")" || readback_rc=$?
  if [[ "$readback_rc" != 0 ]]; then
    state="unread"
  elif [[ "$merge_rc" == 0 && "$state" == "MERGED" ]]; then
    return 0
  elif [[ "$again_rc" == 0 && "$state" == "OPEN" ]]; then
    exec env HSTACK_GUARDED_MERGE_AGAIN=1 "$BASH" "${BASH_SOURCE[0]}" "$pr_number" "$@"
  fi
  { { assert_checkout_repo_matches_target "$repo_full_name" || { printf 'REFUSED: this checkout is not proven to be one of %s, so its base branch proves nothing. Whether PR #%s merged is UNKNOWN: read it on GitHub before any new merge attempt.\n' "$repo_full_name" "$pr_number" >&2; false; }; } &&
    "$OPERATOR_SIGNOFF_PYTHON" -I "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/merge_landing_state.py" \
    --repo "$repo_full_name" --pr "$pr_number" --head "$head_sha" --base "$base_ref" \
    --merge-exit "$merge_rc" --read-back "${state:-empty}" >&2; } || { printf 'guarded-gh-pr-merge: exit 12: the merge of PR #%s is not proven; the reason is above.%s\n' "$pr_number" "$words" >&2; exit 12; }
}

# Post-merge lost-commit check (hstack#3119, ported from QTP #15066 after the
# QTP #15032 incident): a commit pushed to the PR branch after the gate
# verified the head -- while GitHub was squash-merging, or just after -- never
# reaches the base, and nothing said so. ``--match-head-commit`` refuses a head
# that moved BEFORE GitHub starts the merge; this closes the window after it.
# The merge is NOT undone; the run exits LOST_COMMITS_RC so no caller can read
# the merge as clean. Exit 13 was the number QTP chose, but here 13 already
# means "a consumer pre-merge check refused" (no merge happened), and a wrapper
# that read 13 as "merge landed" would run post-merge steps on a refused PR.
LOST_COMMITS_RC=14

# Prints "<owner>/<name> <ref>" for the PR head branch, or fails.
pr_head_branch_slug() {
  printf '%s' "$1" | python3 -c 'import json,sys
d = json.load(sys.stdin)
owner = (d.get("headRepositoryOwner") or {}).get("login") or ""
name = (d.get("headRepository") or {}).get("name") or ""
ref = d.get("headRefName") or ""
if not (owner and name and ref):
    raise SystemExit(1)
print(f"{owner}/{name} {ref}")'
}

verify_no_commit_lost_after_merge() {
  # Reached only once verify_merge_consummated read the PR back as MERGED, so
  # every merge it sees has happened -- an ``--auto`` merge GitHub completed
  # immediately included (a still-queued one already exited 12 there).
  local pr_number="$1" pr_json="$2" merged="$3" slug ref branch_sha api_err rc=0
  if ! slug="$(pr_head_branch_slug "$pr_json")"; then
    echo "ERROR: PR #${pr_number} was MERGED at ${merged}, but its JSON lacks headRepositoryOwner/headRepository/headRefName, so the branch head cannot be re-read: a commit pushed during the merge would go UNDETECTED. Check the branch by hand." >&2
    exit "$LOST_COMMITS_RC"
  fi
  ref="${slug#* }"
  slug="${slug%% *}"
  api_err="$(mktemp)"
  branch_sha="$("$OPERATOR_SIGNOFF_PYTHON" -I "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_backoff.py" --timeout 60 -- \
    gh api "repos/${slug}/git/ref/heads/${ref}" --jq .object.sha 2>"$api_err")" || rc=$?
  if [[ "$rc" -ne 0 ]] && grep -q "HTTP 404" "$api_err"; then
    sed -n '/^gh-backoff: /p' "$api_err" >&2; rm -f "$api_err"
    echo "INFO: PR #${pr_number} merged at ${merged}; branch ${slug}:${ref} no longer exists (deleted on merge), so no commit survives on it." >&2
    return 0
  fi
  if [[ "$rc" -ne 0 ]]; then
    echo "ERROR: PR #${pr_number} was MERGED at ${merged}, but re-reading branch ${slug}:${ref} failed (rc=${rc}): $(cat "$api_err"). A commit pushed during the merge would go UNDETECTED. Check the branch by hand." >&2
    rm -f "$api_err"
    exit "$LOST_COMMITS_RC"
  fi
  cat "$api_err" >&2; rm -f "$api_err"  # a read that needed a retry says so
  if [[ "$branch_sha" != "$merged" ]]; then
    echo "ERROR: LOST COMMITS on PR #${pr_number}: merged head ${merged} but branch ${slug}:${ref} is now at ${branch_sha}. The commits in ${merged}..${branch_sha} were pushed after the gate verified the head and did NOT reach the base. The merge stands (not undone); land those commits in a follow-up PR." >&2
    exit "$LOST_COMMITS_RC"
  fi
  echo "OK: PR #${pr_number} branch head still ${merged} after merge; no commit lost." >&2
}

# True when ``$1`` is a ``gh pr merge`` option whose value is the NEXT word, so
# that word is data rather than an option. Both spellings of every value-taking
# flag gh accepts here; the glued forms (``--body=x``, ``-bx``) carry their own
# value and consume nothing further, so they are deliberately absent.
#
# THE single definition: ``resolve_repo_arg_from_merge_args`` delegates here
# rather than keeping its own list. It used to keep one, the two drifted, and
# the drift was a bypass -- ``-A`` was present there and missing here, so
# ``... -A --check-only`` suppressed a merge that the caller believed happened.
#
# An unknown flag is treated as valueless. That is the safe direction for this
# use: it means the following word is still READ as a potential option rather
# than skipped, so a new gh flag cannot silently hide ``--check-only`` from the
# parser -- it can at worst make a value be examined, and only the exact token
# ``--check-only`` means anything to it.
# Short option LETTERS whose value is required. gh uses pflag, so these cluster
# with boolean letters exactly like getopt: in ``-db`` the ``-d`` is a boolean
# and the ``-b`` is still value-taking, and because it ENDS the cluster it takes
# the NEXT word. Enumerating whole spellings missed that -- ``-db --check-only``
# gives gh a body of ``--check-only`` while the scanner read it as the wrapper
# flag and skipped the merge (hstack#1594 review round 5).
_MERGE_SHORT_VALUE_LETTERS="bFtRA"

merge_arg_takes_a_separate_value() {
  local tok="$1" rest ch
  case "$tok" in
    --*=*) return 1 ;;  # glued long value consumes no following word
    --body|--body-file|--subject|--repo|--author-email|--match-head-commit) return 0 ;;
    --*) return 1 ;;
    -|--) return 1 ;;
    -*)
      # Walk the cluster. A value-taking letter takes the REST of the token when
      # there is one (``-bMSG``), otherwise the next word (``-b``, ``-db``).
      # pflag stops reading flags at the first value-taking letter, so anything
      # after it is that value and never another flag.
      rest="${tok#-}"
      while [ -n "$rest" ]; do
        ch="${rest%"${rest#?}"}"
        rest="${rest#?}"
        case "$_MERGE_SHORT_VALUE_LETTERS" in
          *"$ch"*)
            [ -z "$rest" ] && return 0
            return 1
            ;;
        esac
      done
      return 1
      ;;
  esac
  return 1
}

resolve_required_checks_json() {
  local pr_number="$1"
  local repo_full_name="$2"

  # Previously: ``gh pr checks ... 2>/dev/null || printf '[]'`` — which
  # silently converted a failed query into an empty required-check list
  # and let the merge guard proceed to ``MERGE_OK``. Any token/network
  # failure would therefore treat the PR as having no required checks.
  # Now capture stderr, distinguish the legitimate "no required checks
  # configured" case (gh returns exit=0 with empty JSON) from the
  # "query failed" case (non-zero exit), and fail loud on the latter.
  #
  # The ``if gh_stdout="$(gh ...)"`` form is load-bearing: the enclosing
  # script runs under ``set -e``, which would abort the command
  # substitution on gh's non-zero exit BEFORE we can capture ``$?``.
  # Wrapping the assignment as the condition of an ``if`` suspends
  # ``set -e`` for that command (per POSIX / bash behavior), so we
  # reach the ``else`` branch and surface the captured stderr.
  local gh_stdout gh_stderr gh_rc normalize_stderr normalized_json tmp_normalize_stderr tmp_stderr
  tmp_stderr="$(mktemp)"
  tmp_normalize_stderr="$(mktemp)"
  cleanup_required_checks_stderr() {
    rm -f "${tmp_normalize_stderr:-}" "${tmp_stderr:-}"
  }
  trap cleanup_required_checks_stderr RETURN EXIT
  if gh_stdout="$(gh pr checks "$pr_number" --repo "$repo_full_name" --required --json name 2>"$tmp_stderr")"; then
    gh_rc=0
  else
    gh_rc=$?
  fi
  gh_stderr="$(cat "$tmp_stderr")"
  cleanup_required_checks_stderr
  trap - RETURN EXIT
  if [[ $gh_rc -ne 0 && "$gh_stderr" =~ no[[:space:]]required[[:space:]]checks[[:space:]]reported[[:space:]]on[[:space:]]the[[:space:]].*[[:space:]]branch ]]; then
    printf '%s\n' '[]'
    return 0
  fi
  if [[ -n "$gh_stdout" ]]; then
    if ! normalized_json="$(
      printf '%s' "$gh_stdout" | python3 -c '
import json
import sys

try:
    data = json.load(sys.stdin)
except json.JSONDecodeError as exc:
    print(str(exc), file=sys.stderr)
    raise SystemExit(1)
if not isinstance(data, list):
    print(f"expected list, got {type(data).__name__}", file=sys.stderr)
    raise SystemExit(1)
print(json.dumps(data))
' 2>"$tmp_normalize_stderr"
    )"; then
      normalize_stderr="$(cat "$tmp_normalize_stderr")"
      echo "ERROR: gh pr checks --required returned invalid JSON for PR #${pr_number}: ${normalize_stderr:-no parser stderr}; gh stderr: ${gh_stderr:-no stderr}" >&2
      exit 1
    fi
    printf '%s' "$normalized_json"
    return 0
  fi
  if [[ $gh_rc -ne 0 ]]; then
    echo "ERROR: failed to query required checks via gh pr checks --required (exit=$gh_rc): ${gh_stderr:-no stderr}" >&2
    exit 1
  fi
  echo "ERROR: gh pr checks --required returned no JSON for PR #${pr_number}" >&2
  exit 1
}

fetch_pr_json() {
  local pr_number="$1"
  local repo_full_name="$2"
  local max_retries="${GUARDED_PR_MERGE_UNKNOWN_RETRIES:-5}"
  local sleep_seconds="${GUARDED_PR_MERGE_UNKNOWN_SLEEP_SECONDS:-2}"
  local attempt gh_rc gh_stderr merge_state mergeable parsed_state pr_json state tmp_stderr

  tmp_stderr="$(mktemp)"
  cleanup_pr_view_stderr() {
    rm -f "${tmp_stderr:-}"
  }
  trap cleanup_pr_view_stderr RETURN EXIT
  for (( attempt = 0; attempt <= max_retries; attempt++ )); do
    if pr_json="$(pr_view_json_read "${pr_number}" "$repo_full_name" number,state,isDraft,mergeable,mergeStateStatus,reviewDecision,statusCheckRollup,headRefOid,headRefName,headRepository,headRepositoryOwner,baseRefName,baseRefOid,title,url,files,labels,body,closingIssuesReferences 2>"$tmp_stderr")"; then
      gh_rc=0
    else
      gh_rc=$?
    fi
    gh_stderr="$(cat "$tmp_stderr")"
    if [[ $gh_rc -ne 0 ]]; then
      echo "ERROR: failed to query PR metadata via gh pr view for PR #${pr_number} (exit=$gh_rc): ${gh_stderr:-no stderr}" >&2
      exit 1
    fi
    # A REST read that fell back to gh pr view says so (hstack#6502): never silently.
    if [[ -n "$gh_stderr" ]]; then
      printf '%s\n' "$gh_stderr" >&2
    fi
    if ! parsed_state="$(printf '%s' "$pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c '
import json
import sys

pr = json.load(sys.stdin)
print(pr.get("state") or "", pr.get("mergeable") or "", pr.get("mergeStateStatus") or "")
')" ; then
      echo "ERROR: failed to parse gh pr view JSON for PR #${pr_number}" >&2
      exit 1
    fi
    read -r state mergeable merge_state <<<"$parsed_state"
    if [[ "$state" != "OPEN" ]]; then
      cleanup_pr_view_stderr
      trap - RETURN EXIT
      printf '%s' "$pr_json"
      return 0
    fi
    if [[ "$mergeable" != "UNKNOWN" && "$merge_state" != "UNKNOWN" ]]; then
      cleanup_pr_view_stderr
      trap - RETURN EXIT
      printf '%s' "$pr_json"
      return 0
    fi
    if (( attempt < max_retries )); then
      sleep "$sleep_seconds"
    fi
  done

  cleanup_pr_view_stderr
  trap - RETURN EXIT
  printf '%s' "$pr_json"
}

pr_json_has_do_not_merge_label() {
  local pr_json="$1"
  printf '%s' "$pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c '
import json
import sys

pr = json.load(sys.stdin)

def _has_label(pr: dict, wanted: str) -> bool:
    for label in pr.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name == wanted:
            return True
    return False

def _has_do_not_merge_label(pr: dict) -> bool:
    return _has_label(pr, "do-not-merge")

raise SystemExit(0 if _has_do_not_merge_label(pr) else 1)
'
}

pr_json_stub_followup_diag() {
  # Stub-follow-up guard (mirrors pr-merge-preflight.sh exit 10). A
  # deferral follow-up PR (Rule 3 / ultramerge) exists to LAND the real
  # fix for the findings deferred from its parent. A follow-up whose
  # entire diff is bookkeeping — only ``.followups.d/`` markers,
  # ``coordination/`` notes, a ``changelog.d/`` fragment, and/or a
  # ``docs/dispositions/`` record, or an empty diff — has NOT addressed
  # the finding; merging it silently drops the deferred work
  # (hstack#1073 merged as an empty stub and #1074 had to redo the #1072
  # MEDIUMs; QuantTradingPoule#2742 opened a follow-up carrying only a
  # coordination spec).
  #
  # ``docs/dispositions/`` holds issue-disposition records: a doc-only
  # ARGUMENT that a named issue is closable. An argument is never the
  # deferred fix, so inside THIS title-gated branch it counts as
  # bookkeeping and cannot discharge a follow-up. Outside the branch the
  # path is ordinary substantive content, so a standalone
  # issue-disposition PR is untouched by this guard and needs no
  # exemption. Prints
  # "<title>\t<paths>" and exits 7 when the PR is a stub follow-up;
  # exits 0 otherwise (not a follow-up, or it carries a real fix); exits
  # 8 if the changed-file lookup fails (caller treats as a hard error).
  #
  # ``$pr_json``'s ``files`` field comes from ``gh pr view --json
  # files``, which truncates at 100 entries, so a follow-up whose real
  # fix sorts past that page would be misclassified as a stub. Page the
  # COMPLETE changed-file list via the REST API before deciding every
  # path is bookkeeping (hstack#1101).
  local pr_json="$1"
  local repo_full_name="$2"
  local pr_number="$3"
  local title changed_files

  title="$(printf '%s' "$pr_json" | python3 -c 'import json, sys; print(json.load(sys.stdin).get("title") or "")')"
  # Herestring, not ``printf | grep -q``: a SIGPIPE'd producer + pipefail
  # returns 141, which ``|| return 0`` would read as "not a follow-up" and skip
  # the stub guard entirely (hstack CI 96957373263).
  grep -qE '^Follow-up .+ from #[0-9]+' <<<"$title" || return 0

  if ! changed_files="$(gh api --paginate "repos/${repo_full_name}/pulls/${pr_number}/files" --jq '.[].filename' 2>&1)"; then
    printf 'stub-follow-up guard: failed to page changed files for PR #%s: %s\n' "$pr_number" "$changed_files" >&2
    return 8
  fi

  printf '%s' "$changed_files" | TITLE="$title" python3 -c '
import os
import re
import sys

title = os.environ["TITLE"]
BOOKKEEPING_PREFIX_RE = re.compile(r"^(\.followups\.d/|coordination/|changelog\.d/)")
# Only the numeric issue-disposition RECORD is bookkeeping under
# docs/dispositions/. Copied verbatim from RECORD_RE in agent-review.sh, the
# producer that decides the class -- a test compares the two definition lines.
# A directory PREFIX test also swallowed docs/dispositions/README.md, which this
# script elsewhere treats as a NON-record, so a follow-up whose real fix updated
# that README was refused as a stub with no way to satisfy the guard.
RECORD_RE = re.compile(r"^docs/dispositions/(\d+)(?:-[^/]*)?\.md$")


def bookkeeping(path):
    return BOOKKEEPING_PREFIX_RE.match(path) or RECORD_RE.match(path)


paths = [line for line in sys.stdin.read().split("\n") if line]
if any(not bookkeeping(p) for p in paths):
    raise SystemExit(0)
sys.stdout.write(title + "\t" + (", ".join(paths) or "<no files>"))
raise SystemExit(7)
'
}

# The stderr of a read that worked is dropped by its caller; a read that fell
# back says so.
relay_paged_rows_note() {
  [[ "$1" != *"guarded-gh-pr-merge: NOTE "* ]] || printf '%s\n' "$1" >&2
}

# Every row of the REST list ``$1`` as JSON on stdout, for the three PR lists this
# gate reads at its start and again at its boundary. ``gh api --paginate`` pays
# for every page of every read, changed or not (1,893 reads on the user's bucket
# in the 24 h to 2026-12-22 21:50 Paris). _gh_rest_etag_cache.get_all asks GitHub
# for each page with the ETag of the copy it holds and uses that copy only
# when GitHub answers THIS request 304, which costs no quota: the rows are what
# GitHub serves now, never a guess from age. A rate-limit refusal fails, as the
# paged command would. Anything else REST cannot answer, or a copy of this gate
# without the module beside it (a partial sync), is named on stderr and read with
# the paged command, whose exit status is then the answer.
# HSTACK_PR_VIEW_TRANSPORT=graphql, this gate's one switch back to its reads
# before the ETag cache (pr_view_json_read), restores the paged command too.
paged_rows_read() {
  local here rc=0 rows=""
  if [[ "${HSTACK_PR_VIEW_TRANSPORT:-}" == graphql ]]; then
    gh api --paginate --slurp "$1?per_page=100"
    return
  fi
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
  if [[ -f "$here/_gh_rest_etag_cache.py" ]]; then
    rows="$("$OPERATOR_SIGNOFF_PYTHON" -I -c '
import json, sys
sys.path.insert(0, sys.argv[1])
import _gh_rest_etag_cache as rest
try:
    rows = rest.get_all(sys.argv[2])
except rest.RestRateLimited as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(4)
except rest.RestUnavailable as exc:
    print(exc, file=sys.stderr)
    raise SystemExit(3)
print(json.dumps(rows))' "$here" "$1")" || rc=$?
    if [[ "$rc" == 0 ]]; then
      printf '%s' "$rows"
      return 0
    fi
    [[ "$rc" != 4 ]] || return 4
    echo "guarded-gh-pr-merge: NOTE the conditional read of $1 failed (exit=${rc}); reading it with gh api --paginate" >&2
  else
    echo "guarded-gh-pr-merge: NOTE ${here}/_gh_rest_etag_cache.py is missing (re-run hstack sync); reading $1 with gh api --paginate" >&2
  fi
  gh api --paginate --slurp "$1?per_page=100"
}

# The REST list ``$1`` of PR ``$2`` as one flat JSON array on stdout; ``$3`` names the list in an error.
flat_rows_json() {
  local raw_pages flat tmp_stderr said rc=0
  tmp_stderr="$(mktemp)"
  raw_pages="$(paged_rows_read "$1" 2>"$tmp_stderr")" || rc=$?
  said="$(cat "$tmp_stderr")"
  if [[ $rc -ne 0 ]]; then
    rm -f "$tmp_stderr"
    echo "ERROR: failed to fetch $3 for PR #$2 via gh api --paginate (exit=$rc): ${said:-no stderr}" >&2
    return 1
  fi
  relay_paged_rows_note "$said"
  flat="$(printf '%s' "$raw_pages" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys; data=json.load(sys.stdin); out=[]; [out.extend(page) if isinstance(page, list) else out.append(page) for page in data]; print(json.dumps(out))' 2>"$tmp_stderr")" || rc=$?
  said="$(cat "$tmp_stderr")"
  rm -f "$tmp_stderr"
  if [[ $rc -ne 0 ]]; then
    echo "ERROR: failed to normalize paginated $3 for PR #$2 (exit=$rc): ${said:-no stderr}" >&2
    return 1
  fi
  printf '%s' "$flat"
}

# Every page: an older review comment for the current head must not disappear behind newer comments on a busy PR.
fetch_issue_comments_json() {
  flat_rows_json "repos/$1/issues/$2/comments" "$2" "issue comments" || exit 1
}

fetch_pr_reviews_json() {
  # Some consumer repos post their Agent Review verdict as a PR REVIEW object with a body prefix like
  # ``Automated <agent>/<engine> review for #N``, not as an issue comment with the canonical header. The Rule-3
  # deferral check needs to see that verdict too. hstack#651.
  flat_rows_json "repos/$1/pulls/$2/reviews" "$2" "PR reviews" || exit 1
}

fetch_pr_review_comments_json() {
  # Inline diff-thread comments are an author-controlled PR-thread surface: a forged authorization claim hidden
  # only in an inline thread must still engage the sign-off gate (hstack#1427).
  flat_rows_json "repos/$1/pulls/$2/comments" "$2" "inline review comments"
}


# ---------------------------------------------------------------------------
# Disposition-clearance freshness (hstack#1533)
# ---------------------------------------------------------------------------
# An issue-disposition PR argues that a named issue is closable, and Agent
# Review grades that argument against the issue text the runner sealed into the
# reviewer input. The verdict RECORDS the sha256 of that exact text -- but a
# recorded hash that nobody recomputes stops nothing: narrow an issue from A+B
# to A, collect a PASS for evidence covering A alone, restore B without touching
# the PR head, and the green clearance survives. So the merge boundary
# re-fetches every recorded issue and recomputes the digest here, refusing the
# merge on any mismatch and naming the issue, the recorded value and the
# observed one.
#
# The serialisation is NOT reimplemented here. agent-review.sh
# --disposition-issue-digest exposes the one function the verdict itself used; a
# second copy of the formula would drift, and every drift would read as an
# edited issue and refuse a legitimate merge.
#
# WHICH verdict is verified is NOT decided here either. The digest that matters
# is the one carried by the verdict the MAIN merge gate reads its findings from,
# so the authoritative Agent Review attempt is resolved from the PR
# statusCheckRollup exactly as that gate resolves it, and the verdict comment is
# bound to it by the CI job (then run) id both sides publish. Ordering same-head
# verdicts by their own run id was the earlier shape and was wrong: run ids are
# allocated at dispatch, so a delayed LOWER-id run can start AFTER a higher-id
# one, and the gate would then authorize a digest-less verdict while this helper
# verified a superseded digest-bearing one.
#
# FAIL CLOSED throughout: an issue that cannot be re-fetched, a digest that
# cannot be recomputed, a digest token that cannot be parsed, an absent digest
# tool, a disposition PR whose current-head verdict carries no binding at all,
# and same-head verdicts that cannot be reduced to the one the gate relies on
# are all refusals. An unreadable or unbound issue must never satisfy the check.
#
# argv: <repo-full-name> <pr-number> <pr-json-file> <report-file>
#       <verdict-json-file>...
# rc:   0  verified, or this PR neither records a digest nor changes a
#          docs/dispositions/ record
#       11 a recorded clearance is stale, unbound, or could not be re-verified
#
# Mirrored byte-for-byte between pr-merge-preflight.sh and
# guarded-gh-pr-merge.sh -- keep both in sync (a test asserts the two blocks are
# byte-identical). The shared implementation deliberately does NOT move into a
# sibling module: this gate decides whether a merge may proceed, and every file
# next to these scripts is writable by the very PR being verified, so a sibling
# home would turn a tamper into a silent PASS instead of the loud refusal a
# tampered digest tool already produces. A separately pinned helper file is the
# only tamper-evident single home available, and registering a new canonical
# script rewrites the manifest baked into all four agent-review.sh copies and
# forces a hand-regenerated AUTHENTICATED_DIFF_HELPER_SHA256 pin -- pin drift
# that blocks CI on every open PR in the fleet. Two byte-identical, test-locked
# blocks are the smaller risk.
disposition_digest_tool_path() {
  local helper_dir=""
  helper_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ -f "${helper_dir}/agent-review.sh" ]]; then
    printf '%s\n' "${helper_dir}/agent-review.sh"
    return 0
  fi
  # A consumer that adopted only the ci template group carries the reviewer at
  # .github/agent-review.sh instead. Neither path present is a refusal in the
  # helper below, never a silent pass.
  printf '%s\n' "${helper_dir}/../.github/agent-review.sh"
}

verify_disposition_issue_digests() {
  local repo_full_name="$1" pr_number="$2" pr_json_file="$3" report_file="$4"
  shift 4
  local digest_tool="" rc=0
  digest_tool="$(disposition_digest_tool_path)"
  # BASH is the interpreter already running this gate. The reviewer script is
  # a large bash program that is not guaranteed to parse under an older bash
  # than the one these scripts are invoked with, and resolving a bare bash from
  # PATH would silently pick a different one; reusing our own removes that
  # guess. A tool the interpreter cannot run is a loud refusal below.
  #
  # The payload is a Python program, not shell: every step it performs (verdict
  # collection, authoritative-attempt resolution, digest parsing, live re-fetch,
  # comparison) is its own named function, each well under the code-size cap.
  GH_BOUNDED_READ_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_bounded_read.py" \
    python3 -I - "${BASH:-bash}" "$repo_full_name" "$pr_number" "$pr_json_file" \
    "$digest_tool" "$@" >"$report_file" 2>&1 <<'PY' || rc=$?
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

# Mirrors the author filter every other verdict-comment reader in these gates
# applies: only the agent-review bot can record a clearance digest. Kept EQUAL to
# AGENT_REVIEW_BOT_LOGINS in the finding-aware merge gate (a test compares the
# two sets) so one added bot login reaches both readers.
AGENT_REVIEW_BOT_LOGINS = {"github-actions[bot]", "github-actions"}
DIGEST_LINE = re.compile(r"^\*\*Disposition issue digests:\*\* `([^`]*)`", re.MULTILINE)
# The verdict records its producing CI job on a dedicated ``**Run:**`` line. Read
# the ids ONLY from that line, never from the whole body: LLM-authored findings
# can QUOTE an unrelated job URL, and a whole-body search would bind the comment
# to the quoted id. Same regex as the finding-aware merge gate uses for the same
# purpose; the omitted end anchor keeps a literal dollar-quote out of the heredoc.
RUN_LINE = re.compile(r"^\*\*Run:\*\*[ \t]+(.+)", re.MULTILINE)
# A JOB id is the ONLY verdict identity this block accepts. There is deliberately
# no run-id pattern here: a re-run reuses its run id across attempts, so run-id
# equality proves nothing about WHICH attempt posted a comment, and accepting it
# as a fallback let a superseded attempt digest stand in for the authoritative
# one (hstack#1533 round 10). An unmatchable job id is an UNBOUND clearance.
JOB_ID_IN_LINK = re.compile(r"/actions/runs/[0-9]+/job/([0-9]+)")
# The Agent Review rollup rows the merge gate accepts as review authority. Kept
# EQUAL to _AGENT_REVIEW_CHECK_NAMES / _MANUAL_AGENT_REVIEW_CHECK_NAMES in that
# gate (a test compares the two sets), so a newly recognized consumer check name
# cannot reach the gate selector and not this one.
AGENT_REVIEW_CHECK_NAMES = {"agent pr review", "agent-review", "agent review"}
MANUAL_AGENT_REVIEW_CHECK_NAMES = {
    "agent pr review / review",
    "agent pr review (manual)",
}
TOKEN = re.compile(r"^([^=\s]+)=([0-9a-f]{64})$")
SHA1_OID = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
DISPOSITION_DIR = "docs/dispositions/"
# The record shape the REVIEWER recognizes, copied verbatim from RECORD_RE in
# agent-review.sh (a test compares the two definition lines). Membership of the
# issue-disposition class is decided by this pattern in both places: any OTHER
# file under DISPOSITION_DIR -- a README, an index, a template -- gets no digest
# from the reviewer, so requiring a binding for it would refuse a legitimate doc
# PR forever with no way to satisfy the gate (hstack#1533 round 10).
RECORD_RE = re.compile(r"^docs/dispositions/(\d+)(?:-[^/]*)?\.md$")
# The verdict-body shapes and head-SHA lines the finding-aware merge gate accepts
# as review authority, copied VERBATIM from that gate (a test compares each
# definition source, so the two cannot drift). Restating a narrower prefix here
# is what let a newer authoritative QTP-shaped verdict be invisible to this block
# while an older canonical digest-bearing one was verified instead.
LOSEIT_REVIEW_HEADER_RE = re.compile(r"^Automated [\w-]+/[\w-]+ review for #\d+", re.MULTILINE)
SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]+)`")
LOSEIT_SHA_RE = re.compile(r"Reviewed SHA:\s*`([0-9a-f]+)`")
# gh pr view --json files truncates at 100 entries, so a list that long may be
# a prefix of the real diff and cannot answer "does this PR touch a disposition
# record" on its own.
PR_VIEW_FILES_CAP = 100

bash_binary = sys.argv[1]
repo_full_name = sys.argv[2]
pr_number = sys.argv[3]
pr_json_path = sys.argv[4]
digest_tool = sys.argv[5]
verdict_sources = sys.argv[6:]


def refuse(message):
    print("REFUSED: " + message, file=sys.stderr)
    raise SystemExit(11)


def load_json(path):
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8") as handle:
        text = handle.read().strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError as error:
        refuse("unreadable JSON in " + path + ": " + str(error))


def author_login(row):
    # GraphQL comments carry author.login; the REST issue-comment and
    # pull-request-review payloads carry user.login. Both shapes reach here.
    for key in ("author", "user"):
        holder = row.get(key)
        if isinstance(holder, dict) and isinstance(holder.get("login"), str):
            return holder["login"]
    return ""


def _is_canonical_agent_review_body(body: str) -> bool:
    return body.lstrip().startswith("## Agent Review")

def _is_qtp_agent_review_body(body: str) -> bool:
    # hstack#651: ``Automated <agent>/<engine> review for #N`` style.
    return bool(LOSEIT_REVIEW_HEADER_RE.match(body.lstrip()))

def _bounded_qtp_sha_matches(candidate: str, head_sha: str) -> bool:
    """Match the supported 7-40 hex QTP Reviewed SHA abbreviation."""
    candidate_lower = candidate.lower()
    head_lower = head_sha.lower()
    # GitHub supplies a full head in production. Preserve deterministic exact
    # matching for test/API fixtures that expose an already-shortened hex head;
    # only prefix matching receives the strict 7-40 bound below.
    if candidate_lower == head_lower:
        return re.fullmatch(r"[0-9a-f]+", candidate_lower) is not None
    if re.fullmatch(r"[0-9a-f]{7,40}", candidate_lower) is None:
        return False
    if re.fullmatch(r"[0-9a-f]{7,40}", head_lower) is None:
        return False
    return head_lower.startswith(candidate_lower) or candidate_lower.startswith(
        head_lower
    )


def is_agent_review_body(body):
    # The ONE accepted-verdict-body predicate, assembled from the gate copies
    # above rather than from a prefix restated here.
    return _is_canonical_agent_review_body(body) or _is_qtp_agent_review_body(body)


def body_matches_head(body, head_sha):
    # Same two-shape head test the gate applies: the canonical bold-backtick line
    # exactly, otherwise the QTP abbreviation under its own bound.
    canonical = SHA_RE.search(body)
    if canonical is not None:
        return canonical.group(1) == head_sha
    loseit = LOSEIT_SHA_RE.search(body)
    if loseit is None:
        return False
    return _bounded_qtp_sha_matches(loseit.group(1), head_sha)


def collect_verdicts():
    rows = []
    for source in verdict_sources:
        doc = load_json(source)
        if isinstance(doc, dict):
            doc = doc.get("comments") or doc.get("reviews") or []
        if isinstance(doc, list):
            rows.extend(row for row in doc if isinstance(row, dict))
    bodies = []
    for row in rows:
        body = row.get("body")
        if not isinstance(body, str) or not is_agent_review_body(body):
            continue
        if author_login(row) not in AGENT_REVIEW_BOT_LOGINS:
            continue
        # EVERY bot verdict is kept here, including one that carries no digest
        # line. Dropping the digest-less ones at collection time would hide them
        # from the authority binding below, so a SUPERSEDED attempt digest could
        # be verified while the merge gate relies on a digest-less verdict -- a
        # disposition PR would then merge with no passing review bound to the
        # issue text at all.
        bodies.append(body)
    return bodies


def head_ref_oid(pr_row, binding_recorded):
    sha = ""
    if isinstance(pr_row, dict) and isinstance(pr_row.get("headRefOid"), str):
        sha = pr_row["headRefOid"]
    if SHA1_OID.match(sha) is None:
        if not binding_recorded:
            # No verdict anywhere records a binding, so there is no clearance an
            # unknown head could invalidate. The unbound reporter still refuses a
            # disposition PR, so this is not a silent pass.
            return ""
        refuse(
            "a verdict on this PR records a disposition issue digest, but the PR "
            "payload carries no 40-hex headRefOid, so the clearance cannot be "
            "matched to the current head. Refusing rather than skipping the check."
        )
    return sha


def changed_paths_from_pr_json(pr_row):
    # gh pr view --json files entries carry ``path``; the REST files endpoint
    # carries ``filename``. Return None whenever the list cannot be trusted to
    # be COMPLETE, so the caller pages the authoritative source instead.
    files = pr_row.get("files") if isinstance(pr_row, dict) else None
    if not isinstance(files, list) or not files or len(files) >= PR_VIEW_FILES_CAP:
        return None
    paths = []
    for entry in files:
        path = entry.get("path") or entry.get("filename") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not path:
            return None
        paths.append(path)
    return paths


def paged_changed_paths():
    listed = subprocess.run(
        [
            "gh",
            "api",
            "--paginate",
            "repos/" + repo_full_name + "/pulls/" + pr_number + "/files",
            "--jq",
            ".[].filename",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if listed.returncode != 0:
        detail = " ".join(listed.stderr.split()) or "no stderr"
        refuse(
            "the changed-file list of PR #" + pr_number + " could not be paged "
            "(gh rc=" + str(listed.returncode) + "): " + detail + ". Whether this "
            "is an issue-disposition PR is therefore undecidable, and an "
            "undecidable PR cannot be shown to carry the clearance binding it needs."
        )
    return [line.strip() for line in listed.stdout.splitlines() if line.strip()]


def disposition_records(pr_row):
    # Structural test for "is this an issue-disposition PR": the diff itself
    # carries a docs/dispositions/ record. A title heuristic would be
    # author-controlled -- renaming the PR would drop the binding requirement.
    paths = changed_paths_from_pr_json(pr_row)
    if paths is None:
        paths = paged_changed_paths()
    return sorted(path for path in paths if RECORD_RE.match(path) is not None)


# The ways a head can end up with no binding this gate can verify, each mapped
# to (refusal fragment for a disposition PR, note printed for an ordinary one).
# Naming the ACTUAL state matters: an operator who reads "recorded on an earlier
# head" while the real cause is a newer digest-less attempt would push a
# cosmetic commit instead of re-running the reviewer that lost the binding.
UNBOUND_STATES = {
    "none": (
        "no verdict on this PR records a digest",
        "no Agent Review verdict on this PR records a disposition issue digest",
    ),
    # Digests recorded only on an OLDER head do not speak for this head, and the
    # verdict-freshness gate already refuses a merge that has no current-head
    # verdict. Reporting instead of refusing here keeps the two gates from
    # disagreeing about which one owns staleness.
    "earlier": (
        "digests were recorded only on a verdict for an EARLIER head",
        "disposition issue digests exist only on a verdict for an earlier "
        "head; the current-head verdict gate governs that case",
    ),
    "superseded": (
        "the authoritative current-head verdict the merge gate relies on records "
        "no digest and only a SUPERSEDED attempt on this head recorded one",
        "only a superseded attempt on this head records a disposition issue "
        "digest; the verdict the merge gate relies on records none",
    ),
    "empty": (
        "the authoritative current-head verdict the merge gate relies on records "
        "an EMPTY digest binding",
        "the authoritative current-head Agent Review verdict records an empty "
        "disposition issue digest binding",
    ),
    # No verdict on this head can be bound to the authoritative Agent Review
    # attempt, so the digest-bearing verdict here may belong to a SUPERSEDED
    # attempt. A CheckRun authority binds by JOB id, which is regenerated per
    # attempt; a re-run reuses its RUN id, so no coarser id can settle it. A
    # status-only authority exposes no per-attempt id at all and reaches this
    # state unconditionally.
    "unidentified": (
        "no verdict on this head can be bound to the authoritative Agent Review "
        "attempt, so no digest here can be shown to be the one the merge "
        "gate relies on",
        "no current-head Agent Review verdict binds to the authoritative review "
        "attempt, so no disposition issue digest on this head is verifiable",
    ),
    # The selected verdict DOES bind issues, but not the one a record in this
    # diff disposes. Verifying only the digests that happen to be present made
    # the check answer a question nobody asked: a verdict recording issue 1400
    # alone verified 1400 and cleared the merge while the disposed issue was
    # bound to nothing and free to change after the review.
    "uncovered": (
        "the authoritative current-head verdict the merge gate relies on records "
        "NO digest for the issue that record disposes",
        "no disposition record in this diff needs digest coverage",
    ),
}


def report_unbound_or_pass(pr_row, state, records=None, detail=""):
    # Reached when the verdict the merge gate RELIES on carries no verifiable
    # binding. For an ordinary PR that is the overwhelmingly common case and
    # imposes no precondition. For a PR that IS a disposition PR it means the
    # clearance is bound to no issue text at all -- a legacy or partially synced
    # reviewer, or a newer attempt that dropped the binding -- and an unbound
    # clearance is exactly what this gate exists to refuse.
    seen, note = UNBOUND_STATES[state]
    if records is None:
        records = disposition_records(pr_row)
    if detail:
        seen = seen + " (" + detail + ")"
    if records:
        refuse(
            "PR #" + pr_number + " changes " + ", ".join(records) + " under "
            + DISPOSITION_DIR + ", so it IS an issue-disposition PR, but " + seen
            + ". The clearance would then be bound to no issue text, so a later "
            "edit to the disposed issue could not be detected. Push to the "
            "branch so a current Agent Review publishes the binding for this head."
        )
    print(note)
    raise SystemExit(0)


# The rollup-row selection the finding-aware merge gate uses to pick the ONE
# authoritative Agent Review attempt, copied VERBATIM from that gate under the
# same names (tests compare each definition source, so the two cannot drift).
# Re-deriving the rule here instead made two SUCCESS rows that share one
# startedAt but carry distinct job ids read as unidentified, refusing an
# otherwise valid disposition merge, while the gate resolved the same pair to
# one authoritative row.
_MANUAL_AGENT_REVIEW_CHECK_NAMES = MANUAL_AGENT_REVIEW_CHECK_NAMES
_AGENT_REVIEW_RUNNING_STATUSES = {
    "IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED", "WAITING", "REQUESTED"
}


def _review_row_recency(row):
    # GitHub ``startedAt`` timestamps are ISO-8601 UTC strings, so lexical
    # ordering is chronological.  Completion time and rollup array order do
    # not prove which attempt STARTED later and must never resolve conflicting
    # verdicts (hstack#1392 review round 2).
    return row["started_at"]


def _review_row_is_success(row):
    return row["status"] == "COMPLETED" and row["conclusion"] == "SUCCESS"


def _review_row_is_skipped(row):
    return row["status"] == "COMPLETED" and row["conclusion"] == "SKIPPED"


def _review_row_block_rank(row):
    # Every non-success outcome blocks.  The rank only makes ambiguous
    # equal/missing-timestamp selection deterministic and independent of the
    # GraphQL rollup order; it never turns one blocker into permission.
    if row["status"] in _AGENT_REVIEW_RUNNING_STATUSES:
        return 3
    if not _review_row_is_success(row) and not _review_row_is_skipped(row):
        return 2
    if _review_row_is_skipped(row):
        return 1
    return 0


def _select_fail_closed_review_row(rows):
    # A SKIPPED twin is non-authoritative when a real row exists (hstack#803),
    # but all-SKIPPED still blocks.  Among real rows, any blocker wins when
    # timestamps cannot establish attempt order.  Prefer a canonical automatic
    # row over the legacy manual composite only when all outcomes are
    # equivalent successes, avoiding a needless manual-verdict dependency.
    real_rows = [row for row in rows if not _review_row_is_skipped(row)]
    candidates = real_rows or rows
    blockers = [row for row in candidates if not _review_row_is_success(row)]
    has_blocker = bool(blockers)
    selected = blockers or candidates
    return max(
        selected,
        key=lambda row: (
            _review_row_block_rank(row),
            # Prefer a canonical automatic row over a manual one ONLY when every
            # candidate is an equivalent success (the documented intent above,
            # avoiding a needless manual-verdict dependency). When selecting
            # among BLOCKERS, prefer the manual row instead: otherwise a
            # deferrable automatic FAILURE could win this tie and mask a
            # same-timestamp manual blocker (e.g. an infrastructure FAILURE with
            # no deferral comment) that must fail closed. A manual review is not
            # part of the MEDIUM-deferral mechanism, so preferring it can only
            # tighten the gate, never wave a block through (hstack#1392 HIGH 2).
            (row["name"].strip().lower() in _MANUAL_AGENT_REVIEW_CHECK_NAMES)
            if has_blocker
            else (row["name"].strip().lower() not in _MANUAL_AGENT_REVIEW_CHECK_NAMES),
            row["typename"] == "CheckRun",
            row["name"].strip().lower(),
            row["status"],
            row["conclusion"],
        ),
    )


def _select_authoritative_review_row(rows):
    if not rows:
        return None
    # Drop SKIPPED twins before comparing attempt recency.  A newer
    # push-event SKIPPED row is never allowed to hide the real completed
    # review on the same head (hstack#803/#1395).
    real_rows = [row for row in rows if not _review_row_is_skipped(row)]
    candidates = real_rows or rows
    # Attempt recency is authoritative before state.  This lets a newer
    # completed rerun supersede an older stuck row, while a newer active or
    # failed rerun blocks an older PASS.  If every row has a real start time,
    # select the latest timestamp group and resolve only an equal-time tie
    # fail-closed.  Any missing timestamp makes cross-row recency unprovable,
    # so resolve the whole set fail-closed instead of trusting list order.
    if all(row["started_at"] for row in candidates):
        latest_started_at = max(
            _review_row_recency(row) for row in candidates
        )
        latest_rows = [
            row for row in candidates
            if _review_row_recency(row) == latest_started_at
        ]
        return _select_fail_closed_review_row(latest_rows)
    return _select_fail_closed_review_row(candidates)


def agent_review_rollup_rows(pr_row):
    # The Agent Review rows of the PR statusCheckRollup -- the same payload,
    # name filter, GraphQL-state translation and detailsUrl id extraction the
    # merge gate reads its review authority from, shaped with the field names
    # the copied selection helpers above read.
    rollup = pr_row.get("statusCheckRollup") if isinstance(pr_row, dict) else None
    rows = []
    for source_index, item in enumerate(rollup or []):
        if not isinstance(item, dict):
            continue
        typename = item.get("__typename") or ""
        name = str(item.get("name") or item.get("context") or "").strip().lower()
        manual = name in MANUAL_AGENT_REVIEW_CHECK_NAMES and typename == "CheckRun"
        if name not in AGENT_REVIEW_CHECK_NAMES and not manual:
            continue
        # A StatusContext publishes the GraphQL state enum, not the CheckRun
        # status/conclusion pair the selection helpers read. Translate it the
        # way the merge gate does, so a green commit status is not ranked a
        # blocker here while the gate ranks it a success.
        if typename == "CheckRun":
            status = str(item.get("status") or "")
            conclusion = str(item.get("conclusion") or "")
        else:
            raw_state = str(item.get("state") or "")
            if raw_state in ("EXPECTED", "PENDING"):
                status, conclusion = "IN_PROGRESS", ""
            elif raw_state == "SUCCESS":
                status, conclusion = "COMPLETED", "SUCCESS"
            elif raw_state in ("ERROR", "FAILURE"):
                status, conclusion = "COMPLETED", "FAILURE"
            else:
                status, conclusion = "COMPLETED", raw_state
        details = str(item.get("detailsUrl") or "") if typename == "CheckRun" else ""
        job = JOB_ID_IN_LINK.search(details)
        # ``completed_at`` / ``published_at`` / ``index`` are the fields the merge
        # gate publication-window rule reads. A CheckRun exposes an attempt
        # window (startedAt/completedAt); a StatusContext exposes only a
        # publication instant, which the gate stores under its own key so the two
        # kinds are never compared as though they measured the same thing.
        rows.append({
            "name": name,
            "typename": typename,
            "status": status,
            "conclusion": conclusion,
            "index": source_index,
            "started_at": (
                str(item.get("startedAt") or "") if typename == "CheckRun" else ""
            ),
            "completed_at": (
                str(item.get("completedAt") or "")
                if typename == "CheckRun" and item.get("status") == "COMPLETED"
                else ""
            ),
            "published_at": (
                str(item.get("startedAt") or "")
                if typename == "StatusContext"
                else ""
            ),
            "job_id": job.group(1) if job else "",
        })
    return rows


def authoritative_review_job_id(pr_row):
    # The JOB id of the Agent Review attempt the MERGE GATE relies on, resolved by
    # running that same gate selector over the same rows rather than by a second
    # rule restated here. This is the CHECK-RUN identity only: a job id is
    # regenerated per attempt, whereas a re-run REUSES its run id across
    # attempts, so a run-id match cannot tell the authoritative attempt from the
    # one it superseded, and no run id is read here at all. Returns an empty
    # string when the selected row exposes no job id -- a StatusContext authority
    # carries none, and is identified by the publication rule below instead.
    selected = _select_authoritative_review_row(agent_review_rollup_rows(pr_row))
    return selected["job_id"] if selected else ""


def verdict_job_id(body):
    line = RUN_LINE.search(body)
    job = JOB_ID_IN_LINK.search(line.group(1) if line is not None else "")
    return job.group(1) if job else ""


def authoritative_review_identity_label():
    # The identity the refusal messages name, so an operator can see WHICH rule
    # was applied and why it produced nothing.
    entry = agent_review_rollup_entry
    if entry is None:
        return "unresolved"
    if entry["typename"] == "CheckRun":
        return "job=" + (entry["job_id"] or "unresolved")
    if entry["typename"] == "StatusContext":
        return "status-only authority, which binds no verdict body"
    return "unresolved"


def review_job_fingerprint(job):
    # Same execution witness as resolve_carried_over_origin_job_id below,
    # additionally requiring the outcome to agree. Run-id equality alone is
    # insufficient: a real re-execution reuses that id too (hstack#3971).
    fields = ("name", "started_at", "completed_at", "runner_name", "conclusion")
    if not isinstance(job, dict) or job.get("status") != "completed":
        return None
    values = tuple(job.get(field) for field in fields)
    return values if all(isinstance(value, str) and value for value in values) else None


def bounded_read_module():
    # gh_bounded_read.py beside this script, by the path bash resolved: python3 -I has no script directory.
    spec = importlib.util.spec_from_file_location("gh_bounded_read", os.environ["GH_BOUNDED_READ_PY"])
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def review_actions_json(endpoint, paginate=False):
    command = ["gh", "api"] + (["--paginate", "--slurp"] if paginate else [])
    result = bounded_read_module().bounded_read(command + [f"repos/{repo_full_name}/{endpoint}"], f"gh api {endpoint}")
    if result.returncode:
        raise ValueError(f"{endpoint}: {result.stderr.strip()[:700]}")
    return json.loads(result.stdout)


def carried_review_match(pages, fingerprint):
    if not isinstance(pages, list) or not pages:
        raise ValueError("missing attempt pages")
    if any(not isinstance(page, dict) or not isinstance(page.get("jobs"), list) for page in pages):
        raise ValueError("malformed attempt jobs")
    jobs = [job for page in pages for job in page["jobs"]]
    if any(type(page.get("total_count")) is not int or page["total_count"] != len(jobs) for page in pages):
        raise ValueError("incomplete attempt jobs")
    matches = [job for job in jobs if review_job_fingerprint(job) == fingerprint]
    if len(matches) > 1:
        raise ValueError("several jobs share the selected execution witness")
    if matches and (type(matches[0].get("id")) is not int or matches[0]["id"] <= 0):
        raise ValueError("matching job has no positive id")
    return str(matches[0]["id"]) if matches else ""


def carried_review_origin(job_id):
    try:
        job = review_actions_json(f"actions/jobs/{job_id}")
        fingerprint = review_job_fingerprint(job)
        if not fingerprint or str(job.get("id")) != job_id:
            raise ValueError("selected job identity or execution witness is missing")
        if any(type(job.get(key)) is not int or job[key] <= 0 for key in ("run_id", "run_attempt")):
            raise ValueError("selected job has no positive run/attempt identity")
        origin = job_id
        for attempt in range(job["run_attempt"] - 1, 0, -1):
            endpoint = f"actions/runs/{job['run_id']}/attempts/{attempt}/jobs?per_page=100"
            match = carried_review_match(review_actions_json(endpoint, paginate=True), fingerprint)
            if not match:
                break
            origin = match
        return origin
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"Carried-review identity UNDECIDED for job {job_id}: {exc}", file=sys.stderr)
        return job_id


def gate_bound_verdict_candidates(bodies, pr_row):
    # The verdicts that speak for the authoritative attempt. A verdict is a
    # candidate only when the authoritative row carries an identity that binds
    # a verdict BODY to that specific publication -- not merely one that orders
    # rollup rows against each other.
    #
    #   CheckRun      -> its JOB id, matched against the comment ``**Run:**``
    #                    link. A job id is regenerated per attempt, so this is
    #                    exactly the per-body binding the merge gate uses.
    #   StatusContext -> nothing. The merge gate resolves neither a job id nor a
    #                    run id for a status-only authority, so its two
    #                    id-precise comment-binding tiers never fire, and the
    #                    remaining publication-window tier skips its per-comment
    #                    ``created_at`` test -- that test is guarded by
    #                    ``_selected_authority_is_check_run``. What is left
    #                    orders ROWS: it admits every exact-head comment or
    #                    none, and cannot tell the verdict of the newest status
    #                    publication from a stale verdict of an earlier review
    #                    of the same SHA.
    #
    # Round 13 read that window proof as an identity and admitted every
    # exact-head verdict under a SUCCESS status. It is not one. On a same-SHA
    # rerun whose own verdict is missing or deleted, the surviving older
    # digest-bearing PASS was then accepted, so restoring the disposed issue to
    # the text THAT verdict digested made a stale digest verify and permitted
    # the merge. The merge gate tolerates the same ambiguity because it goes on
    # to read FINDINGS from the newest surviving comment; a disposition digest
    # cannot, because it authorizes issue text no current review judged.
    #
    # So a status-only authority clears no disposition. That refuses a
    # legitimate status-only consumer too -- loudly, with exit 11 naming the
    # missing binding, which an operator can fix by publishing the review as a
    # CheckRun. The alternative is silent, and silence here is the bypass.
    entry = agent_review_rollup_entry
    if entry is None:
        return []
    if entry["typename"] == "CheckRun":
        job_id = authoritative_review_job_id(pr_row)
        if not job_id:
            return []
        exact = [body for body in bodies if verdict_job_id(body) == job_id]
        if exact:
            return exact
        origin = carried_review_origin(job_id)
        return [body for body in bodies if verdict_job_id(body) == origin]
    return []


def select_gate_bound_verdict(bodies, pr_row):
    # The ONE verdict whose digest may be verified: the verdict the merge gate
    # reads its findings from. A rerun posts a SECOND verdict for the SAME head
    # SHA (observed on hstack#1562, where the two attempts disagreed), so the
    # union of every same-head digest is wrong -- and so is any ordering this
    # helper invents, because only the gate decides which verdict authorizes the
    # merge. Returns an empty selection when the authoritative attempt cannot be
    # identified under its own kind rule: a lone candidate is NOT self-evidently
    # the right one (the missing attempt is exactly the case that hides a
    # supersession), and no coarser signal is accepted in its place.
    identity = authoritative_review_identity_label()
    candidates = gate_bound_verdict_candidates(bodies, pr_row)
    inspect = candidates or bodies
    if len({tuple(DIGEST_LINE.findall(body)) for body in inspect}) != 1:
        refuse(
            str(len(inspect)) + " Agent Review verdicts on this head record "
            "DIFFERENT disposition issue digests, and binding to the authoritative "
            "review attempt (" + identity + ") does not reduce them "
            "to one, so which clearance the merge gate relies on cannot be "
            "determined. Refusing rather than guessing: a verdict the gate never "
            "reads would clear issue text the authoritative verdict never judged."
        )
    if not candidates:
        return ""
    return candidates[-1]


def recorded_digests(body):
    recorded = {}
    for line in DIGEST_LINE.finditer(body):
        for token in line.group(1).split():
            parsed = TOKEN.match(token)
            if parsed is None:
                refuse(
                    "the selected current-head Agent Review verdict records the "
                    "unreadable disposition digest token " + token + ". A "
                    "clearance whose binding cannot be read cannot be verified."
                )
            recorded.setdefault(parsed.group(1), set()).add(parsed.group(2))
    return recorded


def fetch_issue(spec):
    argv = ["gh", "issue", "view", spec, "--json", "number,title,body,state,url"]
    if spec.isdigit():
        # A bare number resolves in the PR repo; a full URL carries its own.
        argv += ["--repo", repo_full_name]
    return subprocess.run(argv, capture_output=True, text=True, check=False)


def digest_payload(payload_text):
    handle, payload_path = tempfile.mkstemp(suffix=".json")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as payload:
            payload.write(payload_text)
        return subprocess.run(
            [bash_binary, digest_tool, "--disposition-issue-digest", payload_path],
            capture_output=True,
            text=True,
            check=False,
        )
    finally:
        os.unlink(payload_path)


def live_digest_problem(spec, expected):
    # Returns the refusal text for this issue, or an empty string when the LIVE
    # text still digests to the value the selected verdict recorded.
    fetched = fetch_issue(spec)
    if fetched.returncode != 0 or not fetched.stdout.strip():
        detail = " ".join(fetched.stderr.split()) or "empty payload"
        return (
            "issue " + spec + ": could not be re-fetched, so its live text is "
            "unknown (gh rc=" + str(fetched.returncode) + "): " + detail
        )
    computed = digest_payload(fetched.stdout)
    observed = computed.stdout.strip()
    if computed.returncode != 0 or SHA256.match(observed) is None:
        detail = " ".join(computed.stderr.split()) or "no digest on stdout"
        return (
            "issue " + spec + ": the live text could not be digested (rc="
            + str(computed.returncode) + "): " + detail
        )
    if observed != expected:
        return (
            "issue " + spec + ": the verdict recorded " + expected
            + " but the LIVE issue text digests to " + observed
            + ", so the issue was edited after the review and the clearance "
            "speaks for text that no longer exists"
        )
    return ""


def require_every_record_bound(pr_row, selected):
    # The DIFF drives this requirement, not the verdict. verify() below only
    # checks the digests a verdict happens to carry, so a verdict binding an
    # unrelated issue verified that issue and said nothing about the one the PR
    # disposes -- for docs/dispositions/1516-x.md a verdict recording only
    # 1400=<valid digest> passed while 1516 was completely unbound. Every issue
    # named by a record in this PR must therefore have a digest in the SELECTED
    # verdict, and a record whose issue has none is an unbound disposition.
    #
    # Digests for issues the diff does NOT name are kept and still verified by
    # verify(): the target of a duplicate-of claim is exactly such an issue, and
    # the clearance rests on its live text just as much, so dropping it would
    # stop checking text the verdict graded. An extra digest can only add a
    # refusal, never remove one, so it is not by itself an error.
    records = disposition_records(pr_row)
    missing = sorted(
        (RECORD_RE.match(path).group(1), path)
        for path in records
        if RECORD_RE.match(path).group(1) not in selected
    )
    if not missing:
        return
    detail = "; ".join(
        "issue " + number + " disposed by " + path for number, path in missing
    )
    report_unbound_or_pass(pr_row, "uncovered", records=records, detail=detail)


def verify(recorded):
    if not os.path.isfile(digest_tool):
        refuse(
            "cannot find agent-review.sh at " + digest_tool + ", so the recorded "
            "disposition issue digests cannot be recomputed with the "
            "serialisation the verdict used. Refusing rather than accepting a "
            "binding that was never checked."
        )
    problems = []
    for spec in sorted(recorded):
        expected = sorted(recorded[spec])
        if len(expected) != 1:
            problems.append(
                "issue " + spec + ": the selected current-head verdict records "
                + str(len(expected)) + " DIFFERENT digests ("
                + ", ".join(expected)
                + "), so the issue text changed while it was under review and no "
                "single clearance speaks for it"
            )
            continue
        problem = live_digest_problem(spec, expected[0])
        if problem:
            problems.append(problem)
    if problems:
        for problem in problems:
            print("  " + problem, file=sys.stderr)
        raise SystemExit(11)
    print(
        "verified " + str(len(recorded))
        + " disposition issue digest(s) against the live issue text"
    )


pr_row = load_json(pr_json_path)
# WHICH Agent Review row is authoritative for this head, decided by the
# finding-aware merge gate selector copied above under the same names so the two
# gates cannot disagree about what a verdict is. ``_all_agent_review_rows`` is
# the one adapter: the gate builds it from its own full rollup pass, this block
# from the helper above; the assignment below is the gate source verbatim,
# compared by test so an edit to one moves the other.
#
# The gate ALSO derives a publication-window proof here
# (``_selected_authority_ref_time`` / ``_selected_review_comment_window_proven``
# / the row sets they read). That proof is deliberately NOT copied: it orders
# rollup ROWS, and the gate itself applies no per-comment test under a
# status-only authority, so it establishes nothing about which verdict BODY
# speaks for the surviving publication. Copying it here bought a status-only
# consumer a clearance that a stale same-SHA verdict could satisfy -- see
# ``gate_bound_verdict_candidates`` above, which now refuses that kind outright.
_all_agent_review_rows = agent_review_rollup_rows(pr_row)
agent_review_rollup_entry = _select_authoritative_review_row(
    _all_agent_review_rows
)
verdicts = collect_verdicts()
bound_anywhere = [body for body in verdicts if DIGEST_LINE.search(body) is not None]
current = []
if verdicts:
    head_sha = head_ref_oid(pr_row, bool(bound_anywhere))
    if head_sha:
        current = [body for body in verdicts if body_matches_head(body, head_sha)]
if not [body for body in current if DIGEST_LINE.search(body) is not None]:
    # Nothing on this head carries a binding, so there is no verdict to resolve
    # and nothing to verify. A disposition PR is still refused inside the reporter.
    report_unbound_or_pass(pr_row, "earlier" if bound_anywhere else "none")
# Resolve the verdict the merge gate relies on FIRST, then read ITS digest --
# never the digest of whichever same-head verdict happens to carry one. When the
# gate verdict records none, falling back to another attempt hash would clear
# issue text that verdict never judged, which is exactly the bypass this gate
# exists to close.
authoritative = select_gate_bound_verdict(current, pr_row)
if not authoritative:
    report_unbound_or_pass(pr_row, "unidentified")
if DIGEST_LINE.search(authoritative) is None:
    report_unbound_or_pass(pr_row, "superseded")
selected = recorded_digests(authoritative)
if not selected:
    # A verdict carrying an EMPTY digest code span binds nothing; treat it
    # exactly like an absent binding rather than as a vacuous success.
    report_unbound_or_pass(pr_row, "empty")
# Direction check FIRST: what the diff disposes must be bound, before the
# recorded digests are compared with live text. An ordinary PR names no record,
# so this is a no-op for it.
require_every_record_bound(pr_row, selected)
verify(selected)
PY
  return "$rc"
}

review_threads_json_has_nodes() {
  "$OPERATOR_SIGNOFF_PYTHON" -I -c '
import json
import sys

pages = json.load(sys.stdin)
if not isinstance(pages, list) or not pages:
    raise ValueError("review-thread GraphQL response must be a non-empty list of pages")
found = False
for index, page in enumerate(pages, start=1):
    if not isinstance(page, dict):
        raise ValueError(
            f"review-thread GraphQL page {index} must be an object, got {type(page).__name__}"
        )
    if page.get("errors"):
        raise ValueError(
            f"review-thread GraphQL page {index} contains errors: "
            + json.dumps(page["errors"], sort_keys=True)
        )
    data = page.get("data")
    if not isinstance(data, dict):
        raise ValueError(f"review-thread GraphQL page {index} is missing object data")
    repository = data.get("repository")
    if not isinstance(repository, dict):
        raise ValueError(
            f"review-thread GraphQL page {index} is missing object data.repository"
        )
    pull = repository.get("pullRequest")
    if not isinstance(pull, dict):
        raise ValueError(
            f"review-thread GraphQL page {index} is missing object data.repository.pullRequest"
        )
    threads = pull.get("reviewThreads")
    if not isinstance(threads, dict) or not isinstance(threads.get("nodes"), list):
        raise ValueError(
            f"review-thread GraphQL page {index} is missing list "
            "data.repository.pullRequest.reviewThreads.nodes"
        )
    if threads["nodes"]:
        found = True
        break
print("1" if found else "0")
'
}


# Disposition-clearance revalidation at the final merge boundary (hstack#1533).
# The check above runs thousands of lines before gh is invoked, and an issue body
# is REMOTE MUTABLE STATE: an edit landing while the remaining gates run would
# otherwise be cleared by a digest that was verified before the edit. This
# repeats the verification against freshly fetched data as the LAST check before
# the merge, next to the operator-authorization revalidation that exists for the
# same reason. The residual window is the single unavoidable gh request boundary
# -- the same irreducible window --match-head-commit closes for the head SHA,
# and the narrowest any check of remote state can be.
# Re-fetch the three inputs the disposition check reads (PR metadata, issue
# comments, PR reviews) into the given files, refusing if the head moved since the
# state the earlier gates validated. Split out of the boundary check below so
# neither half exceeds the function size cap, and because the refresh is the part
# that talks to gh: its failures each name their own request.
refresh_disposition_boundary_inputs() {
  local repo_full_name="$1" pr_number="$2" validated_head_sha="$3"
  local pr_json_file="$4" comments_file="$5" reviews_file="$6"
  local fresh_pr_json fresh_head=""
  if ! fresh_pr_json="$(fetch_pr_json "$pr_number" "$repo_full_name")"; then
    printf 'REFUSED: PR #%s final-boundary disposition-clearance PR metadata refresh failed.\n' "$pr_number" >&2
    return 1
  fi
  fresh_head="$(printf '%s' "$fresh_pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys
sys.stdout.write((json.load(sys.stdin).get("headRefOid") or "").strip())')" || fresh_head=""
  if [[ "$fresh_head" != "$validated_head_sha" ]]; then
    printf 'REFUSED: PR #%s head changed before the final disposition-clearance check (validated=%s current=%s).\n' \
      "$pr_number" "$validated_head_sha" "${fresh_head:-<missing>}" >&2
    return 1
  fi
  printf '%s' "$fresh_pr_json" >"$pr_json_file"
  if ! fetch_issue_comments_json "$repo_full_name" "$pr_number" >"$comments_file"; then
    printf 'REFUSED: PR #%s final-boundary disposition-clearance comment refresh failed.\n' "$pr_number" >&2
    return 1
  fi
  if ! fetch_pr_reviews_json "$repo_full_name" "$pr_number" >"$reviews_file"; then
    printf 'REFUSED: PR #%s final-boundary disposition-clearance review refresh failed.\n' "$pr_number" >&2
    return 1
  fi
}

verify_disposition_digests_at_merge_boundary() {
  local repo_full_name="$1" pr_number="$2" validated_head_sha="$3"
  local pr_json_file comments_file reviews_file report_file rc=0
  pr_json_file="$(mktemp)"
  comments_file="$(mktemp)"
  reviews_file="$(mktemp)"
  report_file="$(mktemp)"
  if ! refresh_disposition_boundary_inputs "$repo_full_name" "$pr_number" \
      "$validated_head_sha" "$pr_json_file" "$comments_file" "$reviews_file"; then
    rm -f "$pr_json_file" "$comments_file" "$reviews_file" "$report_file"
    return 1
  fi
  verify_disposition_issue_digests "$repo_full_name" "$pr_number" "$pr_json_file" \
    "$report_file" "$comments_file" "$reviews_file" || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    printf 'REFUSED: PR #%s carries an issue-disposition clearance that no longer matches the live issue text at the final merge boundary, or that could not be re-verified there:\n' "$pr_number" >&2
    cat "$report_file" >&2
    printf 'The issue text moved after the earlier verification and before the merge. Push to the branch so a fresh Agent Review grades the disposition against the CURRENT issue text, or restore the text the recorded clearance was granted against. (hstack#1533)\n' >&2
  elif grep -q '^verified ' "$report_file"; then
    printf 'PR #%s final boundary: ' "$pr_number" >&2
    cat "$report_file" >&2
  fi
  rm -f "$pr_json_file" "$comments_file" "$reviews_file" "$report_file"
  [[ "$rc" -eq 0 ]]
}


# The verdict helpers BOTH merge boundaries need -- the two-shape head test,
# the row fingerprint and the DESIGN_CONFLICT discharge token -- defined
# exactly ONCE. The finding-aware gate and the final merge boundary are
# separate Python programs and used to carry a copy each, pinned equal by
# tests; two copies are precisely what could let the boundaries disagree about
# which row is a verdict or which token it demands, and they also broke the
# single-definition rule for the verdict-body predicates (hstack#1533). Each
# program now execs this text from VERDICT_HELPERS_PY, which the script sets
# at the call site, so nothing outside the script supplies it. It is read with
# the read builtin rather than an external command: no PATH lookup stands
# between this text and the isolated-mode interpreter that runs it
# (hstack#1748 round 30).
_load_verdict_helpers_py() {
  VERDICT_HELPERS_PY=""
  # read -d '' stops only at a NUL, so it returns 1 at the end of the
  # heredoc by design; the emptiness check below is what fails closed.
  IFS= read -r -d '' VERDICT_HELPERS_PY <<'PY' || :
import hashlib
import json
import re

SHA_RE = re.compile(r"\*\*SHA:\*\*\s*`([0-9a-f]+)`")
# hstack#651: QTP-style reviewer renders the SHA without the bold-prefix
# markdown — body line reads ``Reviewed SHA: `<sha>` `` instead of
# ``**SHA:** `<sha>` ``. Accept either shape so the SHA-matches-head
# check (which is what fences a stale verdict from being applied to a
# fresh push) works on both review formats.
LOSEIT_SHA_RE = re.compile(r"Reviewed SHA:\s*`([0-9a-f]+)`")


def _bounded_qtp_sha_matches(candidate: str, head_sha: str) -> bool:
    """Match the supported 7-40 hex QTP Reviewed SHA abbreviation."""
    candidate_lower = candidate.lower()
    head_lower = head_sha.lower()
    # GitHub supplies a full head in production. Preserve deterministic exact
    # matching for test/API fixtures that expose an already-shortened hex head;
    # only prefix matching receives the strict 7-40 bound below.
    if candidate_lower == head_lower:
        return re.fullmatch(r"[0-9a-f]+", candidate_lower) is not None
    if re.fullmatch(r"[0-9a-f]{7,40}", candidate_lower) is None:
        return False
    if re.fullmatch(r"[0-9a-f]{7,40}", head_lower) is None:
        return False
    return head_lower.startswith(candidate_lower) or candidate_lower.startswith(
        head_lower
    )


def _verdict_body_is_for_head(body: str, head_sha: str) -> bool:
    """The gate's OWN two-shape head test, not a hand-written approximation.

    A substring check for the canonical marker silently excluded every QTP
    verdict, whose header is ``Reviewed SHA:`` and whose sha may be
    ABBREVIATED. Those rows then appeared in no fingerprint set at all, so one
    arriving after validation raised findings nothing could see (agent-review
    HIGH on hstack#1748 round 10).
    """
    canonical = SHA_RE.search(body)
    if canonical is not None:
        return canonical.group(1) == head_sha
    loseit = LOSEIT_SHA_RE.search(body)
    if loseit is None:
        return False
    return _bounded_qtp_sha_matches(loseit.group(1), head_sha)


def _verdict_fingerprints(rows, head_sha: str) -> dict:
    """``{row id: body digest}`` for every verdict-shaped row on this head.

    Defined once and run by BOTH the gate that PUBLISHES the set and the final
    boundary that RE-DERIVES it, so the two cannot disagree about which rows
    are verdicts (see _load_verdict_helpers_py).

    Bodies, not just ids: an id watermark orders ARRIVALS and cannot see a row
    that was present at validation and EDITED afterwards to cite the
    authoritative job and raise a new DESIGN_CONFLICT (hstack#1748 round 9).

    A row whose id will not parse is keyed by its CONTENT instead of being
    dropped. Dropping it removed it from the recorded set and the current one
    alike, so it cancelled out and refused nothing — while the comment here
    claimed it failed closed (hstack#1693 rule; agent-review MEDIUM on
    hstack#1748 round 12). Keyed by content it participates: a new one is an
    arrival, an unchanged one matches itself, an edited one is a vanish plus an
    arrival. Every case that should refuse, refuses.
    """
    seen = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        body = row.get("body") or ""
        if not _verdict_body_is_for_head(body, head_sha):
            continue
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]
        try:
            key = str(int(row.get("id")))
        except (TypeError, ValueError):
            key = "unparsed:" + digest
        seen[key] = digest
    return seen


DESIGN_CONFLICT_DISCHARGE_PREFIX = "agent-review-verdict:"


def _bound_digest(*fields: str) -> str:
    """sha256 over LENGTH-PREFIXED fields.

    Length-prefixed so no field boundary can be forged by moving bytes across
    it: ("ab", "c") and ("a", "bc") must not collide.
    """
    payload = "".join(str(len(f.encode("utf-8"))) + ":" + f for f in fields)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _verdict_effective_at(row) -> str:
    """The last-modified instant of a verdict row: max(created, updated).

    The same rule the same-SHA selection already uses. GitHub guarantees
    updated >= created; max() defensively covers a fixture carrying only one.

    submitted_at is read because the SAME review reaches the two programs in
    two SHAPES. /pulls/N/reviews dates a review with submitted_at; the gate
    normalises that to created_at when it builds its rows, but the final
    boundary loads the re-fetched snapshot RAW and never does. Reading only
    created_at therefore returned an empty instant at the boundary and a real
    one at the gate, so the digests could not agree and a discharge selected
    from a PR-review row was refused as edited every time -- the QTP-shaped
    verdict surface became undischargeable (agent-review HIGH on hstack#1748
    round 16). A normalised row still takes the created_at branch, so both
    shapes now answer identically.
    """
    created = str(
        row.get("created_at")
        or row.get("createdAt")
        or row.get("submitted_at")
        or row.get("submittedAt")
        or ""
    )
    updated = str(row.get("updated_at") or row.get("updatedAt") or "")
    return max(created, updated)


def _verdict_is_unedited(row) -> bool:
    """True only when the row itself PROVES GitHub never re-stamped it.

    The discharge token digests the verdict BODY and the instant GitHub
    published it. Neither is choosable by an actor only while the row is the one
    the reviewer bot posted: a repo-write actor cannot POST a verdict (the
    author gate), but it CAN edit one, and an edit is exactly how a pre-signed
    body becomes the authoritative verdict at a second the actor picked
    (agent-review DESIGN_CONFLICT on hstack#1748 round 18). So a discharge is
    offered only on a row carrying its own proof of never having been edited.

    Fail-closed on every shape that cannot prove it: no created instant, and no
    updated instant at all. /pulls/N/reviews exposes NO edit signal -- a review
    body can be rewritten and nothing in the payload moves -- so a
    review-surface verdict answers False at BOTH boundaries and can never carry
    a discharge. That is a capability the review surface does not have, said
    out loud, rather than one it appears to have and does not.
    """
    if not isinstance(row, dict):
        return False
    created = str(row.get("created_at") or row.get("createdAt") or "")
    updated = str(row.get("updated_at") or row.get("updatedAt") or "")
    return bool(created) and updated == created


def _design_conflict_discharge_token(verdict_ref: str, review_body: str, effective_at: str) -> str:
    """The token a signature must carry to discharge THIS verdict.

    A digest of the verdict text AND of the instant GitHub published it, so it
    changes whenever the findings change -- a re-review, an in-place edit, a
    different conflict on the same head. The operator signs a decision ABOUT a
    specific set of findings.

    The body alone was not enough, and the claim that once stood here -- that a
    signature made before those findings existed cannot carry their digest --
    was false. A digest over bytes is computable by anyone who can choose the
    bytes: draft body B, get a signature over its token, then EDIT the
    authoritative verdict to exactly B, and the pre-dated sign-off clears a
    conflict nobody read it against (agent-review HIGH on hstack#1748 r15).

    So the signed material carries what an actor cannot choose. effective_at is
    max(created_at, updated_at), assigned by GitHub on post and on every edit:
    editing a comment INTO pre-signed bytes moves updated_at, and re-posting the
    verdict gives it a fresh created_at. Either way the pre-obtained token stops
    matching. Fields are length-prefixed so a boundary cannot be forged by
    shifting bytes across it.

    The instant alone still left two rows indistinguishable: two verdicts with
    identical bodies published within the same second digested to the SAME
    token, so a signature for one discharged the other (agent-review HIGH on
    hstack#1748 round 24). verdict_ref -- issue_comment:<id> or review:<id>,
    the API identity GitHub allocates at create time and the one the final
    boundary re-finds the row by -- is therefore the first bound field, and an
    empty ref yields NO token: a verdict with no identity is never dischargeable.

    Any statement signed against the older body-only token must be re-signed.
    That fails closed -- an old signature stops clearing a conflict, it never
    starts -- and the signed payload FORMAT is untouched; only what the
    statement must NAME has changed.
    """
    if not verdict_ref:
        return ""
    return DESIGN_CONFLICT_DISCHARGE_PREFIX + _bound_digest(verdict_ref, review_body, effective_at)


FINGERPRINT_SURFACES = ("issue_comment", "review")


def _parse_verdict_fingerprints(raw: str) -> dict:
    """The gate's ``{surface: {row id: body digest}}`` set, or ValueError.

    Strict on purpose, and the ONE parser both sides of the handoff use: the
    gate-side normalizer that carries the set forward and the final boundary
    that compares against it. A lenient reading turned a malformed handoff into
    empty surfaces, so the boundary still refused, but it reported every verdict
    already on the head as newly ARRIVED and never named the broken record
    (agent-review MEDIUM on hstack#1748 round 31). The ValueError message says
    exactly what is wrong, and each caller refuses with it.
    """
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("not JSON (" + type(exc).__name__ + ": " + str(exc) + ")") from exc
    if not isinstance(parsed, dict):
        raise ValueError("a JSON " + type(parsed).__name__ + ", not an object")
    if sorted(parsed) != sorted(FINGERPRINT_SURFACES):
        raise ValueError(
            "surfaces " + repr(sorted(parsed)) + ", expected " + repr(sorted(FINGERPRINT_SURFACES))
        )
    for surface in FINGERPRINT_SURFACES:
        entry = parsed[surface]
        if not isinstance(entry, dict):
            raise ValueError(surface + " is a JSON " + type(entry).__name__ + ", not an object")
        for row_id, digest in entry.items():
            if not isinstance(digest, str):
                raise ValueError(
                    surface + " row " + repr(row_id) + " has a " + type(digest).__name__
                    + " digest, not a string"
                )
    return {surface: dict(parsed[surface]) for surface in FINGERPRINT_SURFACES}
PY
  if [[ -z "$VERDICT_HELPERS_PY" ]]; then
    printf 'REFUSED: the shared merge-gate verdict helpers could not be loaded, so neither merge boundary can judge a verdict. Refusing rather than merging on an unjudged review. (hstack#1748)\n' >&2
    exit 1
  fi
}

verify_operator_signoff_at_merge_boundary() {
  local repo_full_name="$1" pr_number="$2" validated_head_sha="$3" expected_base_ref="$4"
  local expected_base_oid="${5:-}"
  # $6 = the discharge token the earlier boundary accepted, empty when the merge
  # did NOT depend on a DESIGN_CONFLICT discharge. When it is set, this boundary
  # must re-establish the SAME fact -- that a signature naming THIS verdict
  # verifies against freshly fetched text -- and not the weaker "some claim
  # still verifies", which an older, valid, pre-finding record also satisfies.
  local required_discharge_token="${6:-}"
  # $7 = the IMMUTABLE API identity ("issue_comment:<id>" / "review:<id>") of the
  # agent-review verdict the earlier boundary selected as authoritative. This
  # boundary RE-FINDS that exact row rather than re-selecting one of its own --
  # see the re-derivation block below for why re-selecting was wrong.
  local required_verdict_ref="${7:-}"
  local required_verdict_fingerprints="${8:-}"
  local operator_signoff_temp_dir=""
  local fresh_pr_json fresh_issue_comments fresh_pr_reviews fresh_review_threads
  local fresh_review_comments fresh_identity current_head current_base current_base_oid
  local review_threads_has_nodes
  local pr_body_file issue_comments_file pr_reviews_file review_comments_file
  local pr_title has_claims_output="" has_claims_rc=0
  local body_sha256 comments_sha256 reviews_sha256 review_comments_sha256
  local operator_signers_raw operator_signers_file="" operator_signers_sha256=""
  local operator_signoff_rc=0

  if ! prepare_operator_signoff_verifier; then
    printf 'REFUSED: PR #%s cannot authenticate the operator sign-off verifier at the final merge boundary.\n' \
      "$pr_number" >&2
    return 1
  fi
  if ! fresh_pr_json="$(fetch_pr_json "$pr_number" "$repo_full_name")"; then
    printf 'REFUSED: PR #%s operator-signoff final-boundary PR metadata refresh failed.\n' "$pr_number" >&2
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if ! fresh_identity="$(printf '%s' "$fresh_pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys
pr=json.load(sys.stdin)
head=(pr.get("headRefOid") or "").strip()
base=(pr.get("baseRefName") or "").strip()
base_oid=(pr.get("baseRefOid") or "").strip()
if not head or not base:
    raise SystemExit(1)
print(head + "|" + base + "|" + base_oid)')"; then
    printf 'REFUSED: PR #%s final-boundary metadata has no parseable head/base identity.\n' "$pr_number" >&2
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  IFS='|' read -r current_head current_base current_base_oid <<<"$fresh_identity"
  if [[ "$current_head" != "$validated_head_sha" || "$current_base" != "$expected_base_ref" ]]; then
    printf 'REFUSED: PR #%s identity changed before final operator-signoff verification (validated head=%s base=%s; current head=%s base=%s).\n' \
      "$pr_number" "$validated_head_sha" "$expected_base_ref" "$current_head" "$current_base" >&2
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if [[ -n "$expected_base_oid" && "$current_base_oid" != "$expected_base_oid" ]]; then
    printf 'REFUSED: PR #%s base commit changed before final operator-signoff verification (validated baseRefOid=%s; current=%s).\n' \
      "$pr_number" "$expected_base_oid" "${current_base_oid:-<missing>}" >&2
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if ! fresh_issue_comments="$(fetch_issue_comments_json "$repo_full_name" "$pr_number")"; then
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if ! fresh_pr_reviews="$(fetch_pr_reviews_json "$repo_full_name" "$pr_number")"; then
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  # Refresh thread existence at this boundary too. Inline REST comments are
  # mandatory when a thread exists, but irrelevant for the overwhelmingly
  # common no-thread PR; an unavailable endpoint must not block a claim-free PR.
  if ! fresh_review_threads="$(fetch_review_threads "${repo_full_name%%/*}" "${repo_full_name#*/}" "$pr_number")"; then
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if ! review_threads_has_nodes="$(printf '%s' "$fresh_review_threads" | review_threads_json_has_nodes)"; then
    printf 'REFUSED: PR #%s final-boundary review-thread response is malformed; inline claim coverage is indeterminate.\n' \
      "$pr_number" >&2
    rm -rf "$operator_signoff_temp_dir"
    return 1
  fi
  if [[ "$review_threads_has_nodes" == "1" ]]; then
    if ! fresh_review_comments="$(fetch_pr_review_comments_json "$repo_full_name" "$pr_number")"; then
      rm -rf "$operator_signoff_temp_dir"
      return 1
    fi
  else
    fresh_review_comments='[]'
  fi

  pr_body_file="$(mktemp)"
  issue_comments_file="$(mktemp)"
  pr_reviews_file="$(mktemp)"
  review_comments_file="$(mktemp)"
  cleanup_final_operator_signoff_files() {
    rm -f "$pr_body_file" "$issue_comments_file" "$pr_reviews_file" \
      "$review_comments_file"
    [[ -z "$operator_signers_file" ]] || rm -f "$operator_signers_file"
    [[ -z "$operator_signoff_temp_dir" ]] || rm -rf "$operator_signoff_temp_dir"
  }
  trap cleanup_final_operator_signoff_files RETURN EXIT

  if ! body_sha256="$(printf '%s' "$fresh_pr_json" | \
    operator_signoff_extract_json_string_snapshot body "$pr_body_file")" || \
    [[ ! "$body_sha256" =~ ^[0-9a-f]{64}$ ]]; then
    printf 'REFUSED: PR #%s final-boundary body extraction failed; refusing a partial or malformed operator-authorization snapshot.\n' \
      "$pr_number" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi
  if ! pr_title="$(printf '%s' "$fresh_pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys
value=json.load(sys.stdin).get("title")
if value is not None and not isinstance(value, str): raise TypeError("title must be a string or null")
sys.stdout.write(value or "")')"; then
    printf 'REFUSED: PR #%s final-boundary title extraction failed; refusing a partial or malformed operator-authorization snapshot.\n' \
      "$pr_number" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi
  printf '%s' "$fresh_issue_comments" >"$issue_comments_file"
  printf '%s' "$fresh_pr_reviews" >"$pr_reviews_file"
  printf '%s' "$fresh_review_comments" >"$review_comments_file"
  comments_sha256="$(printf '%s' "$fresh_issue_comments" | operator_signoff_sha256_stdin)"
  reviews_sha256="$(printf '%s' "$fresh_pr_reviews" | operator_signoff_sha256_stdin)"
  review_comments_sha256="$(printf '%s' "$fresh_review_comments" | operator_signoff_sha256_stdin)"

  has_claims_output="$(run_operator_signoff_verifier has-claims \
    --title="$pr_title" \
    --body-file "$pr_body_file" --body-sha256 "$body_sha256" \
    --comments-file "$issue_comments_file" --comments-sha256 "$comments_sha256" \
    --reviews-file "$pr_reviews_file" --reviews-sha256 "$reviews_sha256" \
    --review-comments-file "$review_comments_file" \
    --review-comments-sha256 "$review_comments_sha256")" || has_claims_rc=$?
  if [[ "$has_claims_rc" -eq 10 ]]; then
    # hstack#1750: "no claims now" is the healthy answer for a PR that never
    # claimed anything -- and a BYPASS for one whose DESIGN_CONFLICT block was
    # discharged by a verified sign-off at the earlier boundary. Deleting the
    # signed record between the two boundaries would otherwise land here, report
    # a clean claim-free PR, and merge the design conflict undischarged. The
    # verify path below already refuses a claim that stops verifying; this is
    # the same fence for a claim that stops EXISTING.
    # The fence stays on for ANY claim verified earlier (a verified record that
    # vanishes between boundaries is refused either way), but the wording only
    # asserts a DESIGN_CONFLICT discharge when the merge actually depended on
    # one -- otherwise the operator is told about a block the PR never had.
    if [[ -n "$required_discharge_token" ]]; then
      printf 'REFUSED: PR #%s head %s had its DESIGN_CONFLICT block discharged by a VERIFIED operator sign-off, but NO authorization claim is present at the final merge boundary — the signed record was removed or edited away after it was verified. Refusing rather than merging a discharge whose evidence no longer exists. (hstack#1750)\n' \
        "$pr_number" "${validated_head_sha:0:12}" >&2
      cleanup_final_operator_signoff_files
      trap - RETURN EXIT
      return 1
    fi
    if [[ "${OPERATOR_SIGNOFF_VERIFIED:-0}" == "1" ]]; then
      printf 'REFUSED: PR #%s head %s carried a VERIFIED operator authorization claim at validation, but NO authorization claim is present at the final merge boundary — the signed record was removed or edited away between the two boundaries. Refusing rather than merging on evidence that no longer exists; restore the signed record and re-run the merge. (hstack#1750)\n' \
        "$pr_number" "${validated_head_sha:0:12}" >&2
      cleanup_final_operator_signoff_files
      trap - RETURN EXIT
      return 1
    fi
    printf 'guarded-gh-pr-merge: revalidated no operator-authorization claims at the final merge boundary for PR #%s head %s.\n' \
      "$pr_number" "${validated_head_sha:0:12}" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 0
  fi
  if [[ "$has_claims_rc" -ne 0 ]]; then
    printf 'REFUSED: PR #%s final-boundary operator-authorization scan failed (rc=%s); refusing rather than trusting the earlier mutable snapshot.\n' \
      "$pr_number" "$has_claims_rc" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi

  if ! assert_checkout_repo_matches_target "$repo_full_name"; then
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi
  if [[ ! "$current_base_oid" =~ ^[0-9a-f]{40}$ ]]; then
    printf 'REFUSED: PR #%s at the final merge boundary has malformed baseRefOid (%q); NO operator sign-off can be verified without an authenticated signer trust root.\n' \
      "$pr_number" "$current_base_oid" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi
  operator_signers_raw="$(resolve_operator_allowed_signers "$repo_full_name" "$current_base_oid")"
  if [[ "$operator_signers_raw" == INVALID:* ]]; then
    printf 'REFUSED: PR #%s final-boundary operator sign-off trust root is unresolvable: %s\n' \
      "$pr_number" "${operator_signers_raw#INVALID:}" >&2
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi

  local -a operator_signoff_args=(
    verify
    --repo "$repo_full_name"
    --pr "$pr_number"
    --head-sha "$validated_head_sha"
    --title="$pr_title"
    --body-file "$pr_body_file" --body-sha256 "$body_sha256"
    --comments-file "$issue_comments_file" --comments-sha256 "$comments_sha256"
    --reviews-file "$pr_reviews_file" --reviews-sha256 "$reviews_sha256"
    --review-comments-file "$review_comments_file"
    --review-comments-sha256 "$review_comments_sha256"
  )
  if [[ "$operator_signers_raw" != "ABSENT" ]]; then
    operator_signers_file="$(mktemp)"
    printf '%s' "$operator_signers_raw" >"$operator_signers_file"
    operator_signers_sha256="$(printf '%s' "$operator_signers_raw" | operator_signoff_sha256_stdin)"
    operator_signoff_args+=(
      --allowed-signers "$operator_signers_file"
      --allowed-signers-sha256 "$operator_signers_sha256"
    )
  fi
  # hstack#1748 round 5. The discharge is re-established here as the EXIT STATUS
  # of the signature check this boundary runs itself. Two facts have to hold, and
  # each is now proved where it is used.
  #
  # 1. The authoritative verdict has not been edited under the signature. It is
  #    re-found by the IMMUTABLE API id the earlier boundary recorded, and its
  #    CURRENT body is re-digested here. RE-SELECTING a verdict instead (latest
  #    bot-authored same-head body, as this block used to do) was wrong: the
  #    finding-aware gate first filters same-head reviews to the authoritative CI
  #    attempt, and this block did not, so a later unbound review carrying a
  #    DUPLICATE of the original text digested to the token the signature already
  #    carries and masked an edit of the real verdict (agent-review HIGH on
  #    hstack#1748). Verdict SELECTION now happens in exactly one place -- the
  #    finding-aware gate, the only code that can apply the job/run-attempt
  #    binding. This boundary re-finds; it does not re-choose.
  #
  # 2. A signature over THAT verdict still verifies. The verifier is TOLD the
  #    token it must find, so the answer arrives as its own exit status, computed
  #    over statement bytes it authenticated inside that process. The previous
  #    shape wrote the verified statements into a temporary file and searched it
  #    for the token afterwards; a same-UID watcher could write the token into
  #    that file and clear a DESIGN_CONFLICT nobody ever signed for. There is no
  #    such file any more -- the verifier no longer has an option to write one.
  if [[ -n "$required_discharge_token" ]]; then
    _load_verdict_helpers_py
    if ! VERDICT_HELPERS_PY="$VERDICT_HELPERS_PY" \
      REQUIRED_DISCHARGE_TOKEN="$required_discharge_token" \
      REQUIRED_VERDICT_REF="$required_verdict_ref" \
      REQUIRED_VERDICT_FINGERPRINTS="$required_verdict_fingerprints" \
      BOUNDARY_HEAD_SHA="$validated_head_sha" BOUNDARY_PR_NUMBER="$pr_number" \
      BOUNDARY_COMMENTS_SHA256="$comments_sha256" \
      BOUNDARY_REVIEWS_SHA256="$reviews_sha256" \
      "$OPERATOR_SIGNOFF_PYTHON" -I - \
      "$issue_comments_file" "$pr_reviews_file" <<'PY'
import hashlib
import json
import os
import re
import sys

# The verdict helpers this program shares with the other merge boundary are
# defined ONCE, in _load_verdict_helpers_py; the script sets VERDICT_HELPERS_PY
# from that text at the call site (hstack#1748 round 30).
exec(compile(os.environ["VERDICT_HELPERS_PY"], "<verdict-helpers>", "exec"))


PR_NUMBER = os.environ["BOUNDARY_PR_NUMBER"]
HEAD_SHA = os.environ["BOUNDARY_HEAD_SHA"]
REQUIRED_TOKEN = os.environ["REQUIRED_DISCHARGE_TOKEN"]
VERDICT_REF = os.environ["REQUIRED_VERDICT_REF"]


def _refuse(message: str) -> None:
    print("REFUSED: PR #" + PR_NUMBER + " " + message, file=sys.stderr)
    raise SystemExit(1)


def _authenticated_bytes(path: str, label: str, expected_sha256: str) -> bytes:
    """The snapshot's bytes, or refuse — digest checked in THIS read.

    The block used to open the snapshot with no integrity check at all, while
    the separate verifier process opened the same same-UID-writable path later
    and did check its digest. Two unsynchronised reads of one path is a swap
    window: a watcher could serve the OLD verdict to this check and restore the
    fresh bytes before the verifier ran, so an edited DESIGN_CONFLICT passed
    both without a signature over its current token (agent-review HIGH on
    hstack#1748 round 7). Both readers now demand the SAME bytes.
    """
    try:
        with open(path, "rb") as raw_handle:
            raw = raw_handle.read()
    except OSError as exc:
        _refuse(
            "final-boundary " + label + " at " + path + " could not be read ("
            + type(exc).__name__ + ": " + str(exc) + "). That is an integrity "
            "failure of the snapshot handoff."
        )
    observed = hashlib.sha256(raw).hexdigest()
    if observed != expected_sha256:
        _refuse(
            "final-boundary " + label + " at " + path + " does not match the "
            "digest recorded when it was fetched (expected "
            + expected_sha256[:12] + ", observed " + observed[:12] + "). The "
            "bytes this boundary is about to judge are not the bytes that were "
            "authenticated, so the discharge cannot be shown to apply to them."
        )
    return raw


def _load_json_list(path: str, label: str, expected_sha256: str) -> list:
    """The snapshot decoded to a list, or refuse."""
    raw = _authenticated_bytes(path, label, expected_sha256)
    try:
        loaded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        _refuse(
            "final-boundary " + label + " at " + path + " is malformed ("
            + type(exc).__name__ + ": " + str(exc) + "). That is an integrity "
            "failure of the snapshot handoff, not an absent verdict, and it is "
            "not something a merge may proceed past."
        )
    if not isinstance(loaded, list):
        _refuse(
            "final-boundary " + label + " at " + path + " is a "
            + type(loaded).__name__ + ", not a list; refusing rather than "
            "reading an unrecognized shape as an absent verdict."
        )
    return loaded


issue_comments = _load_json_list(
    sys.argv[1], "issue-comment snapshot", os.environ["BOUNDARY_COMMENTS_SHA256"]
)
pr_reviews = _load_json_list(
    sys.argv[2], "pull-request-review snapshot", os.environ["BOUNDARY_REVIEWS_SHA256"]
)

kind, separator, identity = VERDICT_REF.partition(":")
if separator != ":" or not identity or kind not in ("issue_comment", "review"):
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + " merged past a DESIGN_CONFLICT on a signature naming "
        + REQUIRED_TOKEN
        + ", but the earlier boundary recorded no usable identity for the verdict "
        "it cleared (ref "
        + repr(VERDICT_REF)
        + "). Without one this boundary would have to RE-SELECT a verdict, and a "
        "later duplicate of the original text would then mask an edit of the real "
        "one. (hstack#1748)"
    )

rows = issue_comments if kind == "issue_comment" else pr_reviews
matches = [row for row in rows if isinstance(row, dict) and str(row.get("id")) == identity]
if len(matches) != 1:
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + " had its DESIGN_CONFLICT discharged by a signature naming "
        + REQUIRED_TOKEN
        + ", but the authoritative agent-review verdict it cleared ("
        + VERDICT_REF
        + ") is not uniquely present at the final merge boundary any more ("
        + str(len(matches))
        + " row(s) carry that id). The verdict the operator signed about is gone "
        "or ambiguous, so nothing here can confirm the discharge still applies. "
        "(hstack#1748)"
    )

# RE-FINDING THE RECORDED ROW IS NOT ENOUGH ON ITS OWN. The recorded verdict can
# be byte-identical and its signature still verify while ANOTHER verdict for this
# same head has appeared, or one that was already here has been edited, and
# raised a new DESIGN_CONFLICT -- the stale token then clears a merge nobody
# signed off on (agent-review HIGHs on hstack#1748 rounds 7, 8 and 9).
#
# THE QUESTION IS "IS THE VERDICT PICTURE STILL THE ONE WE DECIDED ON", NOT
# "WHICH ROW WINS". That distinction is the whole point: selection belongs to
# the finding-aware gate, the only code that can apply the job/run-attempt
# binding, and duplicating that rule here is what round 5's HIGH was about.
#
# Four rounds were spent tuning a RULE for this boundary before the question was
# changed instead:
#
#   Round 5: re-selecting a verdict here let a row the gate had discarded decide
#            the merge.
#   Round 7: re-finding only the recorded row could not see a later verdict on
#            the same job.
#   Round 8: scoping the scan to that row's surface and job id missed a rerun
#            under a new job id, and refused forever on an OLDER same-job row
#            that had been present all along and was legitimately passed over.
#   Round 9: a highest-id WATERMARK sees arrivals but not EDITS -- a row present
#            at validation can be rewritten afterwards to cite the authoritative
#            job, and its id never moves.
#
# No rule of that shape can win. Narrow enough not to re-select is too narrow to
# see a new verdict; wide enough to see one IS a second selector, which is
# round 5's finding again; and any rule keyed on identity alone is blind to a
# rewrite. So the gate publishes exactly WHAT IT SAW -- every verdict-shaped row
# by id and by body digest -- and this boundary refuses unless that set is
# unchanged. Arrivals, edits and disappearances are all just set differences.
# It needs no notion of authority, so it is not a second selector, and it covers
# both surfaces and any job id because it never looks at either.
#
# Content, not author: naming the reviewer's bot logins here would rebuild the
# second selector. Comparing against what the gate SAW is what makes a content
# test safe -- round 5's unbound decoy is in the recorded set, so it is not a
# change.



def _describe_changes(recorded: dict, current: dict) -> list:
    """Ids of every row that arrived, changed body, or vanished.

    Deliberately UNORDERED: it walks both mappings in the order the rows were
    fetched. Ordering at this boundary is selection by another name -- the thing
    round 5's HIGH was about -- so the guard test forbids it, and a diagnostic
    is not a good enough reason to introduce the machinery.
    """
    changes = []
    for row_id, digest in current.items():
        if row_id not in recorded:
            changes.append("arrived:" + row_id)
        elif recorded[row_id] != digest:
            changes.append("edited:" + row_id)
    for row_id in recorded:
        if row_id not in current:
            changes.append("vanished:" + row_id)
    return changes


if not _verdict_is_unedited(matches[0]):
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + " had its DESIGN_CONFLICT discharged by a signature naming "
        + REQUIRED_TOKEN
        + ", but the authoritative agent-review verdict it cleared ("
        + VERDICT_REF
        + ") carries no proof that it is still the text the reviewer posted: its "
        "updated stamp no longer equals its created stamp, or its surface exposes "
        "no edit signal at all. A signature over an EDITABLE verdict is a decision "
        "about whatever text the row was last made to hold, so no discharge stands "
        "on one. Re-run the review and re-sign for the fresh verdict. (hstack#1748)"
    )

fresh_token = _design_conflict_discharge_token(
    VERDICT_REF, matches[0].get("body") or "", _verdict_effective_at(matches[0])
)
if fresh_token != REQUIRED_TOKEN:
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + " had its DESIGN_CONFLICT discharged by a signature naming "
        + REQUIRED_TOKEN
        + ", but the authoritative agent-review verdict for this head ("
        + VERDICT_REF
        + ") now digests to "
        + fresh_token
        + ". The verdict was EDITED between validation and the merge: the "
        "signature still verifies, and it is a decision about findings that no "
        "longer exist. Re-sign for the current verdict. (hstack#1748)"
    )

# Everything the token re-derivation above cannot see: a verdict that
# ARRIVED, one that VANISHED, or an edit to any row OTHER than the
# authoritative one. The specific diagnostic goes first because it names a
# specific cause; this is the catch-all behind it.
_raw_fingerprints = os.environ.get("REQUIRED_VERDICT_FINGERPRINTS", "")
try:
    _recorded = _parse_verdict_fingerprints(_raw_fingerprints)
except ValueError as exc:
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + ": the verdict-fingerprint set the merge gate handed to the final "
        "boundary is malformed ("
        + str(exc)
        + "; value "
        + repr(_raw_fingerprints[:300])
        + "). That is an integrity failure of the gate-to-boundary handoff, not "
        "a change in the verdicts, and no DESIGN_CONFLICT discharge can be "
        "checked against it. (hstack#1748)"
    )
_changed = _describe_changes(
    _recorded["issue_comment"], _verdict_fingerprints(issue_comments, HEAD_SHA)
) + _describe_changes(
    _recorded["review"], _verdict_fingerprints(pr_reviews, HEAD_SHA)
)
if _changed:
    _refuse(
        "head "
        + HEAD_SHA[:12]
        + " had its DESIGN_CONFLICT discharged by a signature naming "
        + REQUIRED_TOKEN
        + " for verdict "
        + VERDICT_REF
        + ", but the set of agent-review verdicts on this head is no longer the "
        "one that decision was validated against ("
        + ", ".join(_changed)
        + "). A verdict that arrived, or one that was edited after the fact, can "
        "raise findings the signature never spoke to, and which one is "
        "authoritative is the finding-aware gate's call, not this boundary's. "
        "Re-run the merge so the gate selects against the current set, and "
        "re-sign if it chooses a different verdict. (hstack#1748)"
    )
PY
    then
      cleanup_final_operator_signoff_files
      trap - RETURN EXIT
      return 1
    fi
    # The verifier itself decides whether a signature carries the token, over
    # bytes it just authenticated. Nothing between the two processes is trusted.
    operator_signoff_args+=(--require-statement-token "$required_discharge_token")
  fi
  run_operator_signoff_verifier "${operator_signoff_args[@]}" || operator_signoff_rc=$?
  if [[ "$operator_signoff_rc" -ne 0 ]]; then
    printf 'REFUSED: PR #%s operator authorization changed or no longer verifies at the final merge boundary (rc=%s). Detected claim(s):\n%s\n' \
      "$pr_number" "$operator_signoff_rc" "$has_claims_output" >&2
    if [[ -n "$required_discharge_token" ]]; then
      printf 'This merge depended on a DESIGN_CONFLICT discharge, so the verifier was additionally required to find %s in the statement of a record that verified. A record that verifies but does not NAME this verdict is not a decision about it. (hstack#1748)\n' \
        "$required_discharge_token" >&2
    fi
    cleanup_final_operator_signoff_files
    trap - RETURN EXIT
    return 1
  fi

  printf 'guarded-gh-pr-merge: revalidated signed operator claims at the final merge boundary for PR #%s head %s.\n' \
    "$pr_number" "${validated_head_sha:0:12}" >&2
  cleanup_final_operator_signoff_files
  trap - RETURN EXIT
}


# Emit the ``--check-only`` JSON report and exit with the status a real merge
# invocation would have produced. Every point at which a check-only run reaches
# a merge VERDICT routes through here, so the shape is identical on the hold
# path, the stub-follow-up path, a blocked verdict and a clean pass.
#
# Operational errors (bad arguments, an unreachable PR, a helper that failed to
# run) deliberately do NOT route here: they are not verdicts about whether the
# PR may merge, and the exit status remains the contract in every case.
#
# $1 = exit status, $2 = held marker (may be empty), $3.. = blocker strings.
emit_check_only_report() {
  local _rc="$1" _held="$2"
  shift 2
  local -a _blockers=("$@")
  GUARDED_CHECK_ONLY_RC="$_rc" \
  GUARDED_CHECK_ONLY_HELD="$_held" \
    python3 -c 'import json, os, sys
print(json.dumps({
    "would_merge": os.environ["GUARDED_CHECK_ONLY_RC"] == "0",
    "held": os.environ["GUARDED_CHECK_ONLY_HELD"],
    "blockers": [str(item) for item in sys.argv[1:]],
}, indent=2, sort_keys=True))' ${_blockers+"${_blockers[@]}"}
  exit "$_rc"
}


# Run one merge-boundary verifier in THIS shell (its traps, cleanup and status behave as on a direct call), with its
# stderr captured in the file named by $1, for the caller's blocker string, and replayed in full.
# $1 = diagnostic capture path, $2.. = the verifier command and its arguments.
run_merge_boundary_verifier() {
  local _diag_path="$1"
  shift
  local _verifier_rc=0
  : >"$_diag_path"
  "$@" 2>"$_diag_path" || _verifier_rc=$?
  cat "$_diag_path" >&2
  return "$_verifier_rc"
}


# Flatten a captured merge-boundary diagnostic into ONE line for the ``--check-only`` JSON blocker list, so a reader of
# that JSON sees the expected and observed values (hstack#1594). Truncated: it is one JSON list entry.
merge_boundary_diag_summary() {
  GUARDED_BOUNDARY_DIAG_PATH="$1" python3 -c 'import os
path = os.environ["GUARDED_BOUNDARY_DIAG_PATH"]
try:
    with open(path, encoding="utf-8", errors="replace") as handle:
        raw = handle.read()
except OSError as exc:
    # Never an empty string: it would read as "the verifier emitted no diagnostic" when this reader
    # could not open the capture file (hstack#1594).
    raw = "diagnostic unreadable: {}: {} ({})".format(type(exc).__name__, exc.strerror or exc, path)
flat = " ".join(raw.split())
if len(flat) > 800:
    flat = flat[:800] + " ...(truncated)"
print(flat)'
}


# Danger plan row H2, ONE TRUSTED TREE (the redesign DECIDED on #6657 after the
# review round cap): extract ``git archive`` of the pinned BASE commit $2 into
# "$URGENT_LANE_TREE_HOME/tree", the private 0700 directory the top level made
# for this run and its EXIT trap removes. Every program the lane runs comes from
# that tree (urgent_lane.py and its modules, urgent_lane_audit.py included since
# row H3, the consumer verifier, the incident
# hook), never from the PR checkout. A base commit missing from the local object
# store, a failed extraction, or a lane module the base tree lacks (or that
# resolves out of it) refuses (rc 2). Prints the tree path.
URGENT_LANE_MODULES=(urgent_lane.py urgent_lane_audit.py urgent_lane_facts.py urgent_lane_ledger.py tests_green_predicate.py)
urgent_lane_extract_tree() {
  local root="$1" base_sha="$2" tree missing="" rc=0
  if [[ -z "${URGENT_LANE_TREE_HOME:-}" || ! -d "$URGENT_LANE_TREE_HOME" || -e "$URGENT_LANE_TREE_HOME/tree" ]]; then
    printf 'REFUSED: the urgent lane has no fresh private directory for its trusted base tree (URGENT_LANE_TREE_HOME=%q). Nothing merged. (danger plan row H2)\n' \
      "${URGENT_LANE_TREE_HOME:-}" >&2
    return 2
  fi
  tree="$URGENT_LANE_TREE_HOME/tree"
  if ! git -C "$root" cat-file -e "${base_sha}^{commit}" || ! mkdir -m 700 "$tree"; then
    printf 'REFUSED: the urgent lane cannot pin base commit %s: it is not in the object store of %s (or %s cannot be made). Nothing merged. (danger plan row H2)\n' \
      "$base_sha" "$root" "$tree" >&2
    return 2
  fi
  ( set -o pipefail; git -C "$root" archive --format=tar "$base_sha" | tar -x -f - -C "$tree" ) || rc=$?
  if (( rc == 0 )); then
    missing="$(python3 -I -B -c 'import pathlib, sys
tree = pathlib.Path(sys.argv[1]).resolve()
paths = [tree / "scripts" / name for name in sys.argv[2:]]
print(" ".join(str(p.relative_to(tree)) for p in paths if not p.resolve().is_relative_to(tree) or not p.is_file()))' \
      "$tree" "${URGENT_LANE_MODULES[@]}")" || rc=$?
  fi
  if (( rc != 0 )) || [[ -n "$missing" ]]; then
    printf 'REFUSED: the urgent lane cannot load its program from the trusted tree of base commit %s (extraction rc=%s; missing or out-of-tree: %s); it never runs the copy in the PR checkout. Nothing merged. (danger plan row H2)\n' \
      "$base_sha" "$rc" "${missing:-<none>}" >&2
    return 2
  fi
  printf '%s\n' "$tree"
}

# Danger plan row H2: run ``urgent_lane.py <command>`` for this PR from the
# trusted tree urgent_lane_extract_tree made at admission, with the tree as the
# working directory and python3 -I -B (no PYTHONPATH, no user site, neither the
# script directory nor the cwd on sys.path, no bytecode written). The admitted
# base branch and base commit travel with every call. Prints the script's stdout
# and returns its exit status unchanged.
urgent_lane_run() {
  local command="$1" pr_number="$2" repo_full_name="$3" base_branch="$4" base_sha="$5" pr_json="$6"
  shift 6
  local tree="${URGENT_LANE_TREE_HOME:-}/tree" pr_file rc=0
  if [[ -z "${URGENT_LANE_TREE_HOME:-}" || ! -f "$tree/scripts/urgent_lane.py" ]]; then
    printf 'REFUSED: PR #%s: the urgent lane trusted tree %s is missing; the lane never runs a copy from the PR checkout. (danger plan row H2)\n' \
      "$pr_number" "$tree" >&2
    return 2
  fi
  pr_file="$(mktemp)" || return 2
  printf '%s' "$pr_json" >"$pr_file"
  ( cd "$tree" && python3 -I -B "$tree/scripts/urgent_lane.py" "$command" \
      --repo "$repo_full_name" --pr "$pr_number" --pr-json "$pr_file" \
      --tree "$tree" --base-branch "$base_branch" --base-sha "$base_sha" "$@" ) || rc=$?
  rm -f "$pr_file"
  return "$rc"
}

# Danger plan row H2, DEFAULT BRANCH ONLY (founders' decision 2026-12-17,
# DECIDED on #6657): only the repository's default branch, read from GitHub
# (defaultBranchRef, never a hardcoded name), may supply the lane's trusted
# tree. A PR on any other base, or a default branch GitHub does not name,
# refuses here (rc 3), before anything is extracted or run; the PR takes the
# normal gate.
urgent_lane_default_branch_check() {
  local repo_full_name="$1" base_ref_name="$2" default_branch=""
  if default_branch="$(gh repo view "$repo_full_name" --json defaultBranchRef --jq '.defaultBranchRef.name')" \
    && [[ -n "$default_branch" && "$base_ref_name" == "$default_branch" ]]; then
    return 0
  fi
  printf 'URGENT-LANE REFUSED: base: the PR targets %s, not the default branch (%s) of %s; the urgent lane only takes PRs into the default branch (founders'"'"' decision 2026-12-17), so this PR takes the normal gate\n' \
    "$base_ref_name" "${default_branch:-unreadable}" "$repo_full_name" >&2
  return 3
}

# The lane's admission: check the base is the default branch, pin the base
# commit, extract the trusted tree from it, and refuse the merge (exit 1)
# unless the tree's urgent_lane.py accepts the PR. Runs before any validation,
# so a refused lane costs no gate work.
urgent_lane_admit() {
  local pr_number="$1" repo_full_name="$2" base_ref_name="$3" base_sha="$4" pr_json="$5" comments_json="$6"
  local check_only="$7" reviews_json="$8" comments_file diagnostic="" rc=0
  comments_file="$(mktemp)"
  # A verdict is an issue comment or a PR review object (hstack#651): the lane reads both lists.
  printf '[%s,%s]' "$comments_json" "$reviews_json" >"$comments_file"
  # The lane's own words (the clause it refused on) are captured, replayed on
  # stderr and carried into the --check-only blocker (review MEDIUM on #6657).
  diagnostic="$({ urgent_lane_default_branch_check "$repo_full_name" "$base_ref_name" \
    && urgent_lane_extract_tree "$(git rev-parse --show-toplevel)" "$base_sha" >/dev/null \
    && urgent_lane_run check "$pr_number" "$repo_full_name" "$base_ref_name" "$base_sha" "$pr_json" \
    --comments-json "$comments_file"; } 2>&1)" || rc=$?
  rm -f "$comments_file"
  if [[ -n "$diagnostic" ]]; then
    printf '%s\n' "$diagnostic" >&2
  fi
  (( rc == 0 )) && return 0
  printf 'REFUSED: PR #%s asked for the urgent lane (--urgent-lane) and the lane refused it (rc=%s, reason above). Nothing merged; without --urgent-lane the PR takes the normal gate and waits for its Agent Review verdict. (danger plan row H2)\n' \
    "$pr_number" "$rc" >&2
  if [[ "$check_only" == "1" ]]; then
    emit_check_only_report 1 "" \
      "PR #${pr_number}: the urgent lane refused the PR (lane admission rc=${rc}): ${diagnostic:-no diagnostic}"
  fi
  exit 1
}

# The lane's slot, taken right before gh pr merge from a FRESH read of the PR, its
# comments and its PR reviews: a base branch or base commit other than admitted, an operator
# hold, a moved head, a red mandatory check, a review that completed or an
# edited Danger: line refuses with no ledger entry, and a verdict published while
# the verifier ran sends the PR back to the normal gate. Prints the reservation
# id; refuses the merge (exit 1) otherwise.
urgent_lane_reserve() {
  local pr_number="$1" repo_full_name="$2" base_ref_name="$3" base_sha="$4" pr_json="$5"
  local comments_file fresh_file fresh_pr_json="" comments_json="" reviews_json="" reservation="" rc=0
  comments_file="$(mktemp)"
  fresh_file="$(mktemp)"
  if ! fresh_pr_json="$(fetch_pr_json "$pr_number" "$repo_full_name")" \
    || ! comments_json="$(fetch_issue_comments_json "$repo_full_name" "$pr_number")" \
    || ! reviews_json="$(fetch_pr_reviews_json "$repo_full_name" "$pr_number")"; then
    rm -f "$comments_file" "$fresh_file"
    printf 'REFUSED: PR #%s: the urgent lane cannot re-read the PR, its comments and its reviews before its reservation. Nothing merged. (danger plan row H2)\n' \
      "$pr_number" >&2
    exit 1
  fi
  printf '%s' "$fresh_pr_json" >"$fresh_file"
  printf '[%s,%s]' "$comments_json" "$reviews_json" >"$comments_file"
  reservation="$(urgent_lane_run reserve "$pr_number" "$repo_full_name" "$base_ref_name" "$base_sha" "$pr_json" \
    --comments-json "$comments_file" --fresh-pr-json "$fresh_file")" || rc=$?
  rm -f "$comments_file" "$fresh_file"
  if (( rc != 0 )) || [[ -z "$reservation" ]]; then
    printf 'REFUSED: PR #%s: the urgent lane refused the reservation (rc=%s, reason above). Nothing merged. (danger plan row H2)\n' \
      "$pr_number" "$rc" >&2
    exit 1
  fi
  printf '%s\n' "$reservation"
}

# The lane merges NOW or not at all: --auto would arm a server-side merge that
# lands later, past the incident window or a blocking verdict, with no lane
# check and no audit. Refuses (exit 1) before any gate work.
urgent_lane_refuse_auto() {
  local pr_number="$1" check_only="$2"
  printf 'REFUSED: PR #%s: --urgent-lane merges immediately and never arms --auto (a server-side merge would land later without the lane check or its audit). Nothing merged. (danger plan row H2)\n' \
    "$pr_number" >&2
  if [[ "$check_only" == "1" ]]; then
    emit_check_only_report 1 "" "PR #${pr_number}: --urgent-lane cannot be combined with --auto"
  fi
  exit 1
}

main() {
  if [[ "${1:-}" =~ ^(-h|--help)$ ]]; then
    usage
    exit 0
  fi

  # Strip ``--check-only`` out of the argument vector before anything else
  # reads it: the remainder is forwarded verbatim to ``gh pr merge`` further
  # down, and gh would reject an unknown flag. Accepted in any position so a
  # caller can append it to an existing invocation (hstack#1588).
  #
  # The mode is driven by the PARSED FLAG ONLY. ``check_only_mode`` is a LOCAL
  # initialised to 0 here, BEFORE any argument is read, so no inherited or
  # exported environment variable of any name can put this run into check-only
  # mode. There is deliberately NO environment override: the failure direction
  # of an env-readable mode switch is "the merge you believed happened did not",
  # which is the worst possible way for the fleet merge gate to be wrong. Absent
  # the flag the behaviour is a normal merge, whatever the environment holds
  # (hstack#1594 MEDIUM).
  #
  # The scan is ARITY-AWARE and stops at ``--``. A bare token scan also matched
  # the VALUE of a forwarded gh flag: ``--body --check-only`` asks gh for that
  # literal merge body, and reading it as the wrapper flag put the run into
  # check-only mode, returned 0, and never merged -- a merge the caller believed
  # had happened, silently not happening (hstack#1594 HIGH). Only a token in
  # OPTION position can select the mode now.
  local check_only_mode=0 urgent_lane_mode=0 urgent_auto_requested=0
  local -a _guarded_args=()
  local _guarded_arg _guarded_expect_value=0 _guarded_positional_only=0
  for _guarded_arg in "$@"; do
    if [[ "$_guarded_positional_only" == 1 || "$_guarded_expect_value" == 1 ]]; then
      # Everything after ``--``, and every separated option VALUE, is data:
      # forwarded verbatim and never read as a wrapper flag.
      _guarded_expect_value=0
      _guarded_args+=("$_guarded_arg")
      continue
    fi
    if [[ "$_guarded_arg" == "--" ]]; then
      _guarded_positional_only=1
      _guarded_args+=("$_guarded_arg")
      continue
    fi
    if [[ "$_guarded_arg" == "--check-only" ]]; then
      check_only_mode=1
      continue
    fi
    # Danger plan row H2: like --check-only, a PARSED flag only, never an env var.
    if [[ "$_guarded_arg" == "--urgent-lane" ]]; then
      urgent_lane_mode=1
      continue
    fi
    # An --auto in OPTION position (never a value such as ``--body --auto``)
    # is recorded: the urgent lane refuses it below.
    case "$_guarded_arg" in
      --auto|--auto=*) urgent_auto_requested=1 ;;
    esac
    if merge_arg_takes_a_separate_value "$_guarded_arg"; then
      _guarded_expect_value=1
    fi
    _guarded_args+=("$_guarded_arg")
  done
  set -- ${_guarded_args+"${_guarded_args[@]}"}

  if [[ $# -lt 1 ]]; then
    usage >&2
    exit 2
  fi

  require_command gh
  require_command python3

  local pr_ref="$1"
  shift || true

  local pr_number
  if ! pr_number="$(normalize_pr_ref "${pr_ref}")"; then
    echo "Unsupported PR reference: ${pr_ref}" >&2
    exit 2
  fi
  if [[ "$urgent_lane_mode" == "1" && "$urgent_auto_requested" == "1" ]]; then
    urgent_lane_refuse_auto "$pr_number" "$check_only_mode"
  fi

  local required_checks_json required_checks_rc
  if required_checks_json="$(resolve_configured_required_checks_json)"; then
    :
  else
    required_checks_rc=$?
    if [[ $required_checks_rc -ne 2 ]]; then
      exit "$required_checks_rc"
    fi
  fi

  local repo_full_name
  repo_full_name="$(resolve_repo_full_name "$@")" || exit $?

  local pr_json review_threads_json issue_comments_json pr_reviews_json pr_review_comments_json review_threads_has_nodes
  if ! pr_json="$(fetch_pr_json "$pr_number" "$repo_full_name")"; then
    exit 1
  fi
  # Label gates ride this existing fail-closed PR JSON fetch: if gh/network
  # lookup fails, the merge refuses rather than guessing labels fail-open.
  if pr_json_has_do_not_merge_label "$pr_json"; then
    # The hold is a MERGE VERDICT, not an operational error, so a check-only
    # caller gets it as JSON rather than the legacy line. Without this the
    # documented rc=9 input emitted unparseable text and every JSON reporter
    # broke on the one refusal it is most likely to meet (round-2 HIGH on
    # hstack#1588).
    #
    # The stderr diagnostic is emitted BEFORE the check-only report, because
    # ``emit_check_only_report`` exits: leaving it below meant a check-only run
    # returned 9 with the reason on JSON stdout and NOTHING on the diagnostic
    # log surface an operator or a daemon log reads. Both surfaces are required
    # (hstack#1594 MEDIUM). Only the legacy ``held=do-not-merge`` STDOUT line
    # stays below, so a check-only stdout remains pure JSON.
    printf 'REFUSED: PR #%s carries do-not-merge (operator hold). Remove the label to release.\n' "$pr_number" >&2
    if [[ "$check_only_mode" == "1" ]]; then
      emit_check_only_report 9 do-not-merge \
        "PR #${pr_number} carries the do-not-merge label (operator hold); remove the label to release"
    fi
    printf '%s\n' "held=do-not-merge"
    exit 9
  fi

  # Stub-follow-up guard — refuse merging a deferral follow-up that has
  # not yet landed its fix (mirrors pr-merge-preflight.sh exit 10).
  local stub_diag="" stub_rc=0
  stub_diag="$(pr_json_stub_followup_diag "$pr_json" "$repo_full_name" "$pr_number")" || stub_rc=$?
  if [[ "$stub_rc" -eq 7 ]]; then
    local stub_title="${stub_diag%%$'\t'*}"
    local stub_paths="${stub_diag#*$'\t'}"
    {
      printf 'REFUSED: PR #%s is a deferral follow-up ("%s") whose diff contains NO real fix.\n' "$pr_number" "$stub_title"
      printf '  changed paths: %s\n' "$stub_paths"
      printf 'Every changed path is bookkeeping-only (.followups.d/, coordination/, changelog.d/,\n'
      printf 'docs/dispositions/) or the diff is empty.\n'
      case "$stub_paths" in
        docs/dispositions/*|*' docs/dispositions/'*)
          printf 'This diff carries a docs/dispositions/ record. A disposition record ARGUES that an issue\n'
          printf 'is closable; it is never the deferred fix and cannot discharge this follow-up. Land the\n'
          printf 'real fix here and open the disposition as its own doc-only issue-disposition PR.\n'
          ;;
      esac
      printf 'A follow-up PR exists to LAND the deferred fix, NOT to restate it. Merging a stub silently\n'
      printf 'drops the deferred finding (hstack#1073 merged empty -> #1074 redid the #1072 MEDIUMs;\n'
      printf 'QuantTradingPoule#2742 carried only a coordination spec). Commit the deferred fix on this\n'
      printf 'branch, or CLOSE the PR if the finding was a false positive — never merge it empty.\n'
    } >&2
    if [[ "$check_only_mode" == "1" ]]; then
      # Also a merge verdict, not an operational error, so it reports in the
      # same shape as the hold above rather than as bare text (hstack#1588).
      emit_check_only_report 10 "" \
        "PR #${pr_number} is a deferral follow-up (${stub_title}) whose diff contains no real fix; changed paths are bookkeeping-only"
    fi
    exit 10
  elif [[ "$stub_rc" -ne 0 ]]; then
    echo "ERROR: stub-follow-up guard helper failed (rc=$stub_rc) for PR #${pr_number}" >&2
    exit 1
  fi

  if [[ -z "${required_checks_json:-}" ]] && ! required_checks_json="$(resolve_required_checks_json "$pr_number" "$repo_full_name")"; then
    exit 1
  fi

  if ! review_threads_json="$(fetch_review_threads "${repo_full_name%%/*}" "${repo_full_name#*/}" "${pr_number}")"; then
    exit 1
  fi
  if ! issue_comments_json="$(fetch_issue_comments_json "${repo_full_name}" "${pr_number}")"; then
    exit 1
  fi
  if ! pr_reviews_json="$(fetch_pr_reviews_json "${repo_full_name}" "${pr_number}")"; then
    exit 1
  fi
  # The inline-comments endpoint is needed only when GraphQL already proved
  # that this PR has review threads. Avoid making a sign-off-only REST request
  # on the overwhelmingly common no-thread PR: a claim-free PR must not become
  # unmergeable because an irrelevant endpoint is rate-limited or unavailable.
  # When a thread DOES exist, the complete REST collection remains mandatory
  # so a claim hidden in any inline comment cannot bypass verification.
  if ! review_threads_has_nodes="$(printf '%s' "$review_threads_json" | review_threads_json_has_nodes)"; then
    printf 'ERROR: failed to inspect review-thread JSON before operator sign-off claim scanning for PR #%s.\n' "$pr_number" >&2
    exit 1
  fi
  if [[ "$review_threads_has_nodes" == "1" ]]; then
    if ! pr_review_comments_json="$(fetch_pr_review_comments_json "${repo_full_name}" "${pr_number}")"; then
      exit 1
    fi
  else
    pr_review_comments_json='[]'
  fi

  # Disposition-clearance freshness (hstack#1533). The verdict RECORDS the
  # sha256 of the issue text it judged; this is where that binding is actually
  # CHECKED against the live issue, so an issue narrowed for the review and
  # restored afterwards cannot keep a green clearance on an untouched head.
  local disposition_pr_json_file disposition_comments_file disposition_reviews_file
  local disposition_report_file disposition_rc=0
  disposition_pr_json_file="$(mktemp)"
  disposition_comments_file="$(mktemp)"
  disposition_reviews_file="$(mktemp)"
  disposition_report_file="$(mktemp)"
  printf '%s' "$pr_json" >"$disposition_pr_json_file"
  printf '%s' "$issue_comments_json" >"$disposition_comments_file"
  printf '%s' "$pr_reviews_json" >"$disposition_reviews_file"
  verify_disposition_issue_digests "$repo_full_name" "$pr_number" "$disposition_pr_json_file" \
    "$disposition_report_file" "$disposition_comments_file" "$disposition_reviews_file" \
    || disposition_rc=$?
  if [[ "$disposition_rc" -ne 0 ]]; then
    printf 'REFUSED: an Agent Review verdict on PR #%s records an issue-disposition clearance that no longer matches the live issue text, or that could not be re-verified:\n' "$pr_number" >&2
    cat "$disposition_report_file" >&2
    printf 'A docs/dispositions/ record argues that a named issue is closable, and the verdict records the sha256 of the exact issue text it judged. Push to the branch so a fresh Agent Review grades the disposition against the CURRENT issue text, or restore the text the recorded clearance was granted against. (hstack#1533)\n' >&2
    # A merge VERDICT, like the hold and the stub guard above, so it reports in
    # the same JSON shape rather than exiting with stdout empty. Without this,
    # check-only promised JSON for every merge verdict and emitted none on
    # exactly the PRs it blocks -- a dashboard parsing the documented payload
    # failed precisely when it had something to show (hstack#1594).
    #
    # The summary is read and the temporary files removed BEFORE the report,
    # because ``emit_check_only_report`` exits: any cleanup written after it
    # never runs.
    local disposition_summary=""
    if [[ "$check_only_mode" == "1" ]]; then
      disposition_summary="$(merge_boundary_diag_summary "$disposition_report_file")"
    fi
    rm -f "$disposition_pr_json_file" "$disposition_comments_file" "$disposition_reviews_file" "$disposition_report_file"
    if [[ "$check_only_mode" == "1" ]]; then
      emit_check_only_report 11 "" \
        "PR #${pr_number} records an issue-disposition clearance that no longer matches the live issue text, or that could not be re-verified: ${disposition_summary}"
    fi
    exit 11
  fi
  # Announce the POSITIVE result too, and only when a clearance was actually
  # re-verified: a security check that leaves no trace in the merge log cannot
  # be shown to have run at all. Silent on the overwhelmingly common PR that
  # records no disposition digest.
  if grep -q '^verified ' "$disposition_report_file"; then
    printf 'PR #%s: ' "$pr_number" >&2
    cat "$disposition_report_file" >&2
  fi
  rm -f "$disposition_pr_json_file" "$disposition_comments_file" "$disposition_reviews_file" "$disposition_report_file"

  # Resolved once here; reused by the tests-green gate (hstack#1182)
  # below and the ``<PREFIX>_GUARDED_PR_MERGE`` env var at merge time.
  local env_var_prefix tests_green_presence_raw tests_green_exempt_raw medium_blocks_merge_raw base_ref_name base_ref_oid
  env_var_prefix="$(resolve_env_var_prefix)"
  tests_green_presence_raw="$(resolve_tests_green_presence_raw "$env_var_prefix")"
  tests_green_exempt_raw="$(resolve_tests_green_exempt_raw "$env_var_prefix")"
  local tests_green_waive_failed_raw
  tests_green_waive_failed_raw="$(resolve_tests_green_waive_failed_raw "$env_var_prefix")"
  # hstack#1331: base-branch ``review.medium_blocks_merge`` (1/0), passed into
  # the finding-gate below as an env var so a MEDIUM finding gates merge exactly
  # like a HIGH under the canonical strict default. Read from
  # ``origin/<baseRef>`` so a PR cannot flip its own gate; explicit false leaves
  # MEDIUM advisory. An INVALID
  # sentinel (key present, value not a clean YAML bool) refuses the merge loudly
  # rather than silently disagreeing with the authoritative PyYAML config load.
  local base_identity base_identity_stderr base_identity_rc=0
  base_identity_stderr="$(mktemp)"
  if base_identity="$(printf '%s' "$pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,re,sys
row=json.load(sys.stdin)
name=row.get("baseRefName")
oid=row.get("baseRefOid")
if not isinstance(name,str) or not name or "|" in name or "\n" in name:
    raise ValueError(f"baseRefName must be one non-empty branch name, got {name!r}")
if not isinstance(oid,str) or re.fullmatch(r"[0-9a-f]{40}",oid) is None:
    raise ValueError(f"baseRefOid must be one lowercase 40-hex commit, got {oid!r}")
print(name+"|"+oid)' 2>"$base_identity_stderr")"; then
    base_identity_rc=0
  else
    base_identity_rc=$?
  fi
  if [[ "$base_identity_rc" -ne 0 ]]; then
    printf 'REFUSED: PR #%s base identity extraction failed (rc=%s): %s\n' \
      "$pr_number" "$base_identity_rc" "$(tr '\n' ' ' <"$base_identity_stderr")" >&2
    rm -f "$base_identity_stderr"
    exit 1
  fi
  rm -f "$base_identity_stderr"
  IFS='|' read -r base_ref_name base_ref_oid <<<"$base_identity"
  medium_blocks_merge_raw="$(resolve_medium_blocks_merge "$base_ref_name")"
  if [[ "$medium_blocks_merge_raw" == INVALID:* ]]; then
    case "$medium_blocks_merge_raw" in
      INVALID:base-ref-unreadable:*|INVALID:base-ref-stale:*|INVALID:base-tree-unreadable:*|INVALID:base-config-unreadable:*|INVALID:base-config-read-failed:*)
        printf 'REFUSED: PR #%s base branch (origin/%s) review.medium_blocks_merge policy is unresolvable: %s\n' \
          "$pr_number" "$base_ref_name" "${medium_blocks_merge_raw#INVALID:}" >&2
        printf 'The base-owned .hstack.yaml must be readable to decide whether MEDIUM findings block this merge; the gate refuses rather than guessing. Restore access to origin/%s and retry.\n' "$base_ref_name" >&2
        ;;
      INVALID:base-config-contains-nul:*|INVALID:base-config-not-utf8:*|INVALID:base-config-unparseable:*|INVALID:base-config-not-mapping:*|INVALID:review-not-mapping:*|INVALID:review-block-unlexable:*)
        printf 'REFUSED: PR #%s base branch (origin/%s) .hstack.yaml could not be resolved to a review.medium_blocks_merge policy: %s\n' \
          "$pr_number" "$base_ref_name" "${medium_blocks_merge_raw#INVALID:}" >&2
        printf 'The authoritative hstack.config.load_config parses this file with PyYAML; the merge gate refuses rather than guessing the base-owned MEDIUM policy from an unparseable or non-mapping config (or, on a runner without PyYAML, a construct the fallback lexer cannot prove). Fix the base .hstack.yaml (or install PyYAML on the runner).\n' >&2
        ;;
      *)
        printf 'REFUSED: PR #%s base branch (origin/%s) .hstack.yaml sets review.medium_blocks_merge to %s, which is not a YAML boolean (expected true/false/yes/no/on/off).\n' \
          "$pr_number" "$base_ref_name" "${medium_blocks_merge_raw#INVALID:}" >&2
        printf 'The authoritative hstack.config.load_config raises on a non-boolean here, so the merge gate refuses rather than silently treating it as advisory. Fix the value on the base branch.\n' >&2
        ;;
    esac
    exit 1
  fi

  # Danger plan row H2: the urgent lane is decided here, once the base ref is
  # refreshed (the knob and the verifier are read from it, never from the PR).
  local urgent_lane_accepted=0
  if [[ "$urgent_lane_mode" == "1" ]]; then
    urgent_lane_admit "$pr_number" "$repo_full_name" "$base_ref_name" "$base_ref_oid" "$pr_json" \
      "$issue_comments_json" "$check_only_mode" "$pr_reviews_json"
    urgent_lane_accepted=1
  fi

  # Pass JSON payloads via tempfiles, not argv. ``required_checks_json``
  # + ``pr_json`` + ``review_threads_json`` + ``issue_comments_json`` +
  # ``pr_reviews_json`` routinely exceed the OS argv length cap on busy
  # PRs (large statusCheckRollup, hundreds of comments) — argv-based
  # passing silently truncated or refused execution. File-based passing
  # has no such ceiling. Cleanup happens via ``trap RETURN EXIT`` so an
  # early ``return`` or signal still drops the temp files.
  local required_checks_file pr_json_file review_threads_file issue_comments_file pr_reviews_file pr_review_comments_file
  local operator_signoff_temp_dir=""
  required_checks_file="$(mktemp)"
  pr_json_file="$(mktemp)"
  review_threads_file="$(mktemp)"
  issue_comments_file="$(mktemp)"
  pr_reviews_file="$(mktemp)"
  pr_review_comments_file="$(mktemp)"
  cleanup_validation_files() {
    rm -f \
      "$required_checks_file" \
      "$pr_json_file" \
      "$review_threads_file" \
      "$issue_comments_file" \
      "$pr_reviews_file" \
      "$pr_review_comments_file"
    [[ -z "${pr_body_file:-}" ]] || rm -f "$pr_body_file"
    [[ -z "${operator_signers_file:-}" ]] || rm -f "$operator_signers_file"
    [[ -z "$operator_signoff_temp_dir" ]] || rm -rf "$operator_signoff_temp_dir"
    [[ -z "${test_high_dir:-}" ]] || rm -rf "$test_high_dir"
  }
  trap cleanup_validation_files RETURN EXIT
  printf '%s' "$required_checks_json" >"$required_checks_file"
  printf '%s' "$pr_json" >"$pr_json_file"
  printf '%s' "$review_threads_json" >"$review_threads_file"
  printf '%s' "$issue_comments_json" >"$issue_comments_file"
  printf '%s' "$pr_reviews_json" >"$pr_reviews_file"
  printf '%s' "$pr_review_comments_json" >"$pr_review_comments_file"

  # hstack#4702 (OPERATOR RULING 2026-11-23): a deferral follow-up may defer its
  # NEW MEDIUMs like any parent, but never the tracker's originals, and not past
  # depth 1. ``followup_deferral_gate.py`` answers 0 with no gh call only for a
  # PR proven not to be a follow-up (``closingIssuesReferences``, fetched above,
  # empty; title and branch ordinary); 3 is a refusal (an UNRESOLVED original
  # blocks as a HIGH does; under the strict MEDIUM policy the classifier route
  # decides: an incomplete grading, a depth-2 chain or deferral round 3 cannot
  # discharge a MEDIUM by deferral); anything else is a failed read.
  local followup_gate_out="" followup_gate_rc=0
  followup_gate_out="$(python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/followup_deferral_gate.py" \
    --repo "$repo_full_name" --pr "$pr_number" --pr-json "$pr_json_file" \
    --medium-blocks-merge "$medium_blocks_merge_raw" 2>&1)" || followup_gate_rc=$?
  if [[ "$followup_gate_rc" -eq 3 ]]; then
    printf 'REFUSED: %s\n' "$followup_gate_out" >&2
    if [[ "$check_only_mode" == "1" ]]; then
      emit_check_only_report 1 "" "$followup_gate_out"
    fi
    exit 1
  elif [[ "$followup_gate_rc" -ne 0 ]]; then
    printf 'REFUSED: PR #%s: the hstack#4702 follow-up deferral check failed (rc=%s): %s\n' \
      "$pr_number" "$followup_gate_rc" "$followup_gate_out" >&2
    exit 1
  fi

  # Operator sign-off verification (hstack#1427).
  #
  # A DESIGN_CONFLICT is a user-decision escalation resolved by "explicit user
  # sign-off in the PR thread" — but that sign-off was PROSE, and every agent
  # posts under the operator's own gh credentials, so an agent could satisfy the
  # gate that exists to constrain it by typing a sentence (QTP #4871: "The
  # operator authorized this wind-down relaxation" — no such authorization
  # existed; QTP #4927: a sign-off recorded on a false premise).
  #
  # This gate does NOT widen anything: a verified sign-off never clears a
  # DESIGN_CONFLICT block (that stays absolute). It only adds a refusal — a PR
  # that ASSERTS operator authorization must back the assertion with a signature
  # over (repo, PR, head SHA) from a key enrolled on the BASE branch. A PR that
  # claims nothing skips trust-root and signature work, while the final boundary
  # still refreshes every mutable prose surface and fails closed on incomplete
  # coverage. The cryptographic obligation itself is created by the claim.
  local operator_signers_raw operator_signers_file=""
  local operator_signers_sha256="" head_sha_for_signoff base_oid_for_signoff
  local body_sha256 comments_sha256 reviews_sha256 review_comments_sha256
  if ! prepare_operator_signoff_verifier; then
    printf 'REFUSED: PR #%s cannot authenticate the operator sign-off verifier.\n' \
      "$pr_number" >&2
    exit 1
  fi
  # The body rides the existing ``pr_json`` fetch (no extra API round-trip) and
  # is written to its own file: bodies routinely exceed the argv cap.
  local pr_body_file pr_title
  pr_body_file="$(mktemp)"
  if ! body_sha256="$(printf '%s' "$pr_json" | \
    operator_signoff_extract_json_string_snapshot body "$pr_body_file")" || \
    [[ ! "$body_sha256" =~ ^[0-9a-f]{64}$ ]]; then
    rm -f "$pr_body_file"
    printf 'REFUSED: PR #%s body extraction failed; refusing a partial or malformed operator-authorization snapshot.\n' \
      "$pr_number" >&2
    exit 1
  fi
  if ! pr_title="$(printf '%s' "$pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys
value=json.load(sys.stdin).get("title")
if value is not None and not isinstance(value, str): raise TypeError("title must be a string or null")
sys.stdout.write(value or "")')"; then
    rm -f "$pr_body_file"
    printf 'REFUSED: PR #%s title extraction failed; refusing a partial or malformed operator-authorization snapshot.\n' \
      "$pr_number" >&2
    exit 1
  fi
  comments_sha256="$(operator_signoff_sha256_stdin <"$issue_comments_file")"
  reviews_sha256="$(operator_signoff_sha256_stdin <"$pr_reviews_file")"
  review_comments_sha256="$(operator_signoff_sha256_stdin <"$pr_review_comments_file")"
  # Claim check FIRST — the cryptographic obligation is created by the claim, so
  # a PR that asserts nothing must not resolve the signer trust root. Resolving
  # the trust root first (the original order) meant a transient signer fetch
  # failure REFUSED a claim-free PR even though no signature was relevant.
  # has-claims is local-only: no network, no trust root, no signature check.
  # It scans title + body + issue comments + reviews + inline review comments
  # (every author-controlled PR surface), so a claim in a diff thread cannot
  # bypass verification.
  #
  # rc contract: 10 = evaluated, NO claim; 0 = claim present (verify below);
  # ANYTHING ELSE = a scan failure, treated as fail-CLOSED. rc=10 (not the
  # historical rc=1) is deliberate: Python exits 1 for pre-main crashes
  # (syntax/import/argparse), so overloading 1 for "no claim" would turn a
  # crashed scanner into a silent fail-open. Reserving 10 sends every crash
  # path to the refusal branch by construction.
  local has_claims_rc=0 has_claims_output=""
  # hstack#1750: whether a SIGNED operator sign-off verifies on THIS head. It is
  # the only thing that discharges a DESIGN_CONFLICT block, and it is a GLOBAL
  # (not local) because the final merge boundary must know that the merge
  # depended on it -- see verify_operator_signoff_at_merge_boundary.
  OPERATOR_SIGNOFF_VERIFIED=0
  has_claims_output="$(run_operator_signoff_verifier has-claims \
    --title="$pr_title" \
    --body-file "$pr_body_file" --body-sha256 "$body_sha256" \
    --comments-file "$issue_comments_file" --comments-sha256 "$comments_sha256" \
    --reviews-file "$pr_reviews_file" --reviews-sha256 "$reviews_sha256" \
    --review-comments-file "$pr_review_comments_file" \
    --review-comments-sha256 "$review_comments_sha256")" || has_claims_rc=$?
  if [[ "$has_claims_rc" -eq 10 ]]; then
    rm -f "$pr_body_file"
  elif [[ "$has_claims_rc" -ne 0 ]]; then
    rm -f "$pr_body_file"
    printf 'REFUSED: PR #%s operator-authorization claim scan failed (operator_signoff.py has-claims rc=%s; expected 0=claim or 10=no-claim; see the named errors above). Refusing rather than assuming the PR claims nothing. (hstack#1427)\n' \
      "$pr_number" "$has_claims_rc" >&2
    exit 1
  else
    head_sha_for_signoff="$(printf '%s' "$pr_json" | "$OPERATOR_SIGNOFF_PYTHON" -I -c 'import json,sys; value=json.load(sys.stdin).get("headRefOid"); print(value if isinstance(value,str) else "")')"
    if [[ ! "$head_sha_for_signoff" =~ ^[0-9a-f]{40}$ ]]; then
      rm -f "$pr_body_file"
      printf 'REFUSED: PR #%s JSON carries no canonical headRefOid — an operator sign-off is bound to the exact head SHA and cannot be verified without it. Detected claim(s):\n%s\n(hstack#1427)\n' \
        "$pr_number" "$has_claims_output" >&2
      exit 1
    fi
    base_oid_for_signoff="$base_ref_oid"
    if [[ ! "$base_oid_for_signoff" =~ ^[0-9a-f]{40}$ ]]; then
      rm -f "$pr_body_file"
      printf 'REFUSED: PR #%s JSON carries malformed baseRefOid %q — the operator signer trust root must be authenticated against an exact GitHub base commit.\n' \
        "$pr_number" "$base_oid_for_signoff" >&2
      exit 1
    fi
    if ! assert_checkout_repo_matches_target "$repo_full_name"; then
      rm -f "$pr_body_file"
      printf 'The operator sign-off trust root and the PR target must belong to the same repository. Run this merge from a checkout of %s, or remove the mismatched --repo argument. (hstack#1427)\n' \
        "$repo_full_name" >&2
      exit 1
    fi
    operator_signers_raw="$(resolve_operator_allowed_signers "$repo_full_name" "$base_oid_for_signoff")"
    if [[ "$operator_signers_raw" == INVALID:* ]]; then
      rm -f "$pr_body_file"
      printf 'REFUSED: PR #%s head SHA %s operator sign-off trust root (GitHub %s@%s:%s) is unresolvable: %s\n' \
        "$pr_number" "$head_sha_for_signoff" "$base_ref_name" "$base_oid_for_signoff" "$OPERATOR_ALLOWED_SIGNERS_PATH" "${operator_signers_raw#INVALID:}" >&2
      printf 'Detected operator-authorization claim(s) requiring verification:\n%s\n' \
        "$has_claims_output" >&2
      printf 'The base-owned allowed-signers file decides whether an asserted operator sign-off is genuine; the gate refuses rather than treating an unreadable GitHub trust root as "no signers configured". Restore API access to %s@%s and retry. (hstack#1427)\n' \
        "$base_ref_name" "$base_oid_for_signoff" >&2
      exit 1
    fi
    local -a operator_signoff_args=(
      verify
      --repo "$repo_full_name"
      --pr "$pr_number"
      --head-sha "$head_sha_for_signoff"
      --title="$pr_title"
      --body-file "$pr_body_file" --body-sha256 "$body_sha256"
      --comments-file "$issue_comments_file" --comments-sha256 "$comments_sha256"
      --reviews-file "$pr_reviews_file" --reviews-sha256 "$reviews_sha256"
      --review-comments-file "$pr_review_comments_file"
      --review-comments-sha256 "$review_comments_sha256"
    )
    if [[ "$operator_signers_raw" != "ABSENT" ]]; then
      operator_signers_file="$(mktemp)"
      printf '%s' "$operator_signers_raw" >"$operator_signers_file"
      operator_signers_sha256="$(printf '%s' "$operator_signers_raw" | operator_signoff_sha256_stdin)"
      operator_signoff_args+=(
        --allowed-signers "$operator_signers_file"
        --allowed-signers-sha256 "$operator_signers_sha256"
      )
    fi
    local operator_signoff_rc=0
    run_operator_signoff_verifier "${operator_signoff_args[@]}" || operator_signoff_rc=$?
    # The body and signers snapshots are NOT deleted here any more. A
    # DESIGN_CONFLICT discharge is decided by re-running this same authenticated
    # verify with the demanded token once the finding-aware gate has produced it
    # (hstack#1748 round 5), and that re-run reads the identical inputs, each
    # still pinned by the sha256 already computed above. Both files are released
    # by ``cleanup_validation_files`` instead.
    if [[ "$operator_signoff_rc" -ne 0 ]]; then
      printf 'REFUSED: PR #%s asserts operator authorization that could not be verified (operator_signoff.py rc=%s; see the named errors above). An unverifiable operator sign-off is not a sign-off — this is the exact forgery class of QTP #4871/#4927. Either attach a signed record for head %s, or drop the claim and escalate with "USER DECISION REQUIRED:". (hstack#1427)\n' \
        "$pr_number" "$operator_signoff_rc" "${head_sha_for_signoff:0:12}" >&2
      exit 1
    fi
    # Reaching here means BOTH: has-claims found an authorization claim (rc=0)
    # and verify accepted every one of them against the base-owned trust root,
    # bound to this exact head. No new output channel is needed to learn that a
    # signed sign-off exists -- the conjunction of the two exit codes IS the
    # fact, and both are already fail-closed on every error path.
    OPERATOR_SIGNOFF_VERIFIED=1
  fi

  _load_verdict_helpers_py
  # hstack#1651: the tests-green predicate is one file shared with the pre-push
  # deferral probe. A missing copy is refused by name, never merged around.
  local tests_green_predicate_py
  tests_green_predicate_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/tests_green_predicate.py"
  if [[ ! -f "$tests_green_predicate_py" ]]; then
    printf 'REFUSED: the shared tests-green predicate %s is missing, so the tests-green gate cannot judge this head. Re-run hstack sync to restore it. (hstack#1651)\n' \
      "$tests_green_predicate_py" >&2
    exit 1
  fi
  # hstack#6433: the one bounded retry of a throttled or timed-out gh read, shared with the push hooks.
  local gh_backoff_py
  gh_backoff_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_backoff.py"
  if [[ ! -f "$gh_backoff_py" ]]; then
    printf 'REFUSED: the shared gh retry helper %s is missing, so this gate cannot read the upstream issues with its backoff. Re-run hstack sync to restore it. (hstack#6433)\n' \
      "$gh_backoff_py" >&2
    exit 1
  fi
  # The one bounded read of this gate: a slow host is told as a read failure, never as an unhandled finding.
  local gh_bounded_read_py
  gh_bounded_read_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/gh_bounded_read.py"
  if [[ ! -f "$gh_bounded_read_py" ]]; then
    printf 'REFUSED: the shared bounded read helper %s is missing, so this gate cannot read the deferral targets. Re-run hstack sync to restore it.\n' \
      "$gh_bounded_read_py" >&2
    exit 1
  fi
  # hstack#1616: the ONE parser and issue-body matcher of REDIRECT_TO_HSTACK
  # entries, shared with hstack-sync-review-feedback.py so the filer and this
  # gate cannot read one comment two ways. Refused by name when missing.
  local redirect_entry_ingest_py
  redirect_entry_ingest_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/redirect_entry_ingest.py"
  if [[ ! -f "$redirect_entry_ingest_py" ]]; then
    printf 'REFUSED: the shared REDIRECT_TO_HSTACK ingest %s is missing, so this gate cannot read the redirect entries of a verdict comment. Re-run hstack sync to restore it. (hstack#1616)\n' \
      "$redirect_entry_ingest_py" >&2
    exit 1
  fi
  # Round 6 of #4704: the ONE finding-record extraction, shared with the
  # deferral originals manifest writers. Refused by name when missing.
  local verdict_finding_records_py
  verdict_finding_records_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/_own_pr_review_state_records.py"
  if [[ ! -f "$verdict_finding_records_py" ]]; then
    printf 'REFUSED: the shared finding-record extraction %s is missing, so this gate cannot validate a deferral tracker against its verdict. Re-run hstack sync to restore it. (hstack#4702)\n' \
      "$verdict_finding_records_py" >&2
    exit 1
  fi
  # theme-medium-trackers PR 1: the theme tracker section reader, shared with
  # the theme append path. Refused by name when missing.
  local deferral_theme_sections_py
  deferral_theme_sections_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/_deferral_theme_sections.py"
  # hstack#6591: the ONE MEDIUM-deferral anchor rule, shared with the merge janitor.
  local deferral_anchor_py
  deferral_anchor_py="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/_deferral_anchor.py"
  if [[ ! -f "$deferral_anchor_py" ]]; then
    printf 'REFUSED: the deferral anchor rule %s is missing, so this gate cannot tell a current MEDIUM deferral from a superseded one. Re-run hstack sync to restore it. (hstack#6591)\n' \
      "$deferral_anchor_py" >&2
    exit 1
  fi
  if [[ ! -f "$deferral_theme_sections_py" ]]; then
    printf 'REFUSED: the theme tracker section reader %s is missing, so this gate cannot find a parent section in a theme deferral tracker. Re-run hstack sync to restore it. (theme-medium-trackers)\n' \
      "$deferral_theme_sections_py" >&2
    exit 1
  fi
  # The base-owned merge_gate knobs (pre-merge hook directory, never-waived and
  # advisory checks). Refused, never defaulted, when they cannot be read.
  local merge_gate_knobs merge_gate_checks_dir merge_gate_never_waived merge_gate_advisory
  local merge_gate_focus_shed fast_platform_rule merge_gate_mode
  fast_platform_rule=false
  if ! merge_gate_knobs="$(resolve_merge_gate_knobs "$base_ref_name")"; then
    printf 'REFUSED: PR #%s base branch (origin/%s) merge_gate knobs could not be resolved (cause above); the gate refuses rather than guess which checks it may stop judging.\n' \
      "$pr_number" "$base_ref_name" >&2
    exit 1
  fi
  # Line by line with sed, not ``read``: the command substitution above strips
  # the trailing empty lines, and a ``read`` at EOF would trip ``set -e``.
  merge_gate_checks_dir="$(sed -n 1p <<<"$merge_gate_knobs")"
  merge_gate_never_waived="$(sed -n 2p <<<"$merge_gate_knobs")"
  merge_gate_advisory="$(sed -n 3p <<<"$merge_gate_knobs")"
  merge_gate_focus_shed="$(sed -n 4p <<<"$merge_gate_knobs")"
  fast_platform_rule="$(sed -n 5p <<<"$merge_gate_knobs")"
  # Line 6: the base merge.gate (hstack#6696). Under review_and_no_conflict the reader already emptied the
  # never-waived and focus-shed lines and shed every lane, so only the review, conflict, hold and lease gates stay.
  merge_gate_mode="$(sed -n 6p <<<"$merge_gate_knobs")"
  if [[ "$merge_gate_mode" == "review_and_no_conflict" ]]; then
    printf 'NOTICE: base merge.gate is review_and_no_conflict (origin/%s:.hstack.yaml, hstack#6696): a green Agent Review on the exact head plus no conflict merges; quality, managed-drift-guard and the test lanes are not merge gates, and whatever is red is fixed after the merge.\n' \
      "$base_ref_name" >&2
  fi
  # review.test_only_high (founders' decision 2026-12-23), only where the base names it: a deferrable HIGH is read as a
  # MEDIUM that needs its deferral, also where the base leaves MEDIUM advisory. In copies: the operator sign-off hashed
  # the files as GitHub served them. Without the helper nothing moves, so every HIGH blocks.
  local test_high_dir="" test_high_moved=0 verdict_comments_file="$issue_comments_file" verdict_reviews_file="$pr_reviews_file"
  local test_high_gate test_high_root
  test_high_gate="$(dirname "${BASH_SOURCE[0]}")/review_test_high_gate.sh"
  if [[ -f "$test_high_gate" ]]; then
    test_high_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd -P)"
    test_high_dir="$(mktemp -d)"
    test_high_moved="$(bash "$test_high_gate" moved "$(base_read_ref "$test_high_root" "$base_ref_name")" "$test_high_root" \
      "$pr_number" "$repo_full_name" "$base_ref_name" "$pr_json_file" "$issue_comments_file" "$pr_reviews_file" "$test_high_dir")" || exit 1
  fi
  if [[ "$test_high_moved" -gt 0 ]]; then
    medium_blocks_merge_raw=1 verdict_comments_file="$test_high_dir/comments.json" verdict_reviews_file="$test_high_dir/reviews.json"
  fi
  local validation
  validation="$(FAST_PLATFORM_RULE="$fast_platform_rule" MERGE_GATE_MODE="$merge_gate_mode" GH_BACKOFF_PY="$gh_backoff_py" REDIRECT_ENTRY_INGEST_PY="$redirect_entry_ingest_py" VERDICT_FINDING_RECORDS_PY="$verdict_finding_records_py" DEFERRAL_THEME_SECTIONS_PY="$deferral_theme_sections_py" DEFERRAL_ANCHOR_PY="$deferral_anchor_py" TESTS_GREEN_PREDICATE_PY="$tests_green_predicate_py" MERGE_GATE_NEVER_WAIVED="$merge_gate_never_waived" MERGE_GATE_ADVISORY="$merge_gate_advisory" MERGE_GATE_FOCUS_SHED="$merge_gate_focus_shed" VERDICT_HELPERS_PY="$VERDICT_HELPERS_PY" MEDIUM_BLOCKS_MERGE="$medium_blocks_merge_raw" OPERATOR_SIGNOFF_VERIFIED="$OPERATOR_SIGNOFF_VERIFIED" URGENT_LANE_ACCEPTED="$urgent_lane_accepted" python3 - "$required_checks_file" "$pr_json_file" "$review_threads_file" "$verdict_comments_file" "$repo_full_name" "$verdict_reviews_file" "$tests_green_presence_raw" "$env_var_prefix" "$tests_green_exempt_raw" "$tests_green_waive_failed_raw" <<'PY'
import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Optional
# The verdict helpers this program shares with the other merge boundary are
# defined ONCE, in _load_verdict_helpers_py; the script sets VERDICT_HELPERS_PY
# from that text at the call site (hstack#1748 round 30).
exec(compile(os.environ["VERDICT_HELPERS_PY"], "<verdict-helpers>", "exec"))
# The tests-green predicate is shared with the pre-push unconsummatable-deferral
# probe, so the two cannot disagree about which head this gate accepts
# (hstack#1651). Loaded by the path bash resolved beside this script, never
# from sys.path.
import importlib.util
_tgp_spec = importlib.util.spec_from_file_location(
    "tests_green_predicate", os.environ["TESTS_GREEN_PREDICATE_PY"]
)
_tgp = importlib.util.module_from_spec(_tgp_spec)
_tgp_spec.loader.exec_module(_tgp)
# hstack#1616: REDIRECT_TO_HSTACK entries are parsed, and matched against the
# upstream issues, ONLY by this module -- the one the filer imports too. Loaded
# by the path bash resolved beside this script, never from sys.path.
_rei_spec = importlib.util.spec_from_file_location(
    "redirect_entry_ingest", os.environ["REDIRECT_ENTRY_INGEST_PY"]
)
_rei = importlib.util.module_from_spec(_rei_spec)
# Registered BEFORE exec: the module declares dataclasses, and the dataclass
# machinery resolves annotations through sys.modules[cls.__module__].
sys.modules["redirect_entry_ingest"] = _rei
_rei_spec.loader.exec_module(_rei)
# The one bounded retry of a throttled or timed-out gh read (hstack#6433), loaded by the path bash resolved beside this
# script, never from sys.path.
_ghb_spec = importlib.util.spec_from_file_location("gh_backoff", os.environ["GH_BACKOFF_PY"])
_ghb = importlib.util.module_from_spec(_ghb_spec)
sys.modules["gh_backoff"] = _ghb
_ghb_spec.loader.exec_module(_ghb)
# The one bounded read of this gate, beside the retry helper bash resolved (its presence was checked above).
_gbr_spec = importlib.util.spec_from_file_location(
    "gh_bounded_read", os.path.join(os.path.dirname(os.environ["GH_BACKOFF_PY"]), "gh_bounded_read.py")
)
_gbr = importlib.util.module_from_spec(_gbr_spec)
_gbr_spec.loader.exec_module(_gbr)
# Round 6 of #4704: the ONE finding-record extraction, shared with the
# deferral originals manifest. Loaded by the path bash resolved beside this
# script, never from sys.path.
_vfr_spec = importlib.util.spec_from_file_location(
    "_own_pr_review_state_records", os.environ["VERDICT_FINDING_RECORDS_PY"]
)
_vfr = importlib.util.module_from_spec(_vfr_spec)
sys.modules["_own_pr_review_state_records"] = _vfr
_vfr_spec.loader.exec_module(_vfr)
# theme-medium-trackers PR 1: the ONE theme tracker format (a section comment
# per parent PR), loaded by the path bash resolved beside this script.
_dts_spec = importlib.util.spec_from_file_location(
    "_deferral_theme_sections", os.environ["DEFERRAL_THEME_SECTIONS_PY"]
)
_dts = importlib.util.module_from_spec(_dts_spec)
sys.modules["_deferral_theme_sections"] = _dts
_dts_spec.loader.exec_module(_dts)
# hstack#6591: the ONE MEDIUM-deferral anchor rule; the merge janitor reads the same module, so it never
# calls a deferral current while this gate refuses it.
_dan_spec = importlib.util.spec_from_file_location("_deferral_anchor", os.environ["DEFERRAL_ANCHOR_PY"])
_dan = importlib.util.module_from_spec(_dan_spec)
sys.modules["_deferral_anchor"] = _dan
_dan_spec.loader.exec_module(_dan)

with open(sys.argv[1], encoding="utf-8") as fh:
    required_check_items = json.load(fh)
required_checks = []
for item in required_check_items:
    if isinstance(item, str):
        name = item.strip()
    else:
        name = (item.get("name") or "").strip()
    if name:
        required_checks.append(name)
with open(sys.argv[2], encoding="utf-8") as fh:
    pr = json.load(fh)
with open(sys.argv[3], encoding="utf-8") as fh:
    thread_pages = json.load(fh)
with open(sys.argv[4], encoding="utf-8") as fh:
    issue_comments = json.load(fh)
repo_full = sys.argv[5]
# hstack#1331: base-branch review.medium_blocks_merge, resolved in bash from
# origin/main and passed via env (1 = MEDIUM findings gate merge exactly like
# HIGH; 0 = MEDIUM stays advisory per hstack#1301). No apostrophes here — see
# the quote-balance warning above the hstack#593 block.
MEDIUM_BLOCKS_MERGE_ENABLED = os.environ.get("MEDIUM_BLOCKS_MERGE") == "1"
# hstack#1750: 1 IFF has-claims found an authorization claim AND verify accepted
# every one of them against the base-owned trust root for this exact head. The
# caller sets it only on that conjunction, and every error path there is
# fail-closed, so an unset or malformed value here means NOT verified.
# No apostrophes or backticks in this section - see the quote-balance warning
# above the hstack#593 block.
OPERATOR_SIGNOFF_VERIFIED = os.environ.get("OPERATOR_SIGNOFF_VERIFIED") == "1"


def _design_conflict_signing_remedy(token: str, verdict_ref: str, unedited: bool) -> str:
    """The signing instruction for an undischarged DESIGN_CONFLICT.

    Only a verdict that proves it was never edited can be discharged (see the
    VERIFIED-sign-off branches that consume this), so telling the operator to
    sign the token of an EDITABLE verdict would cost a signing round the next
    run is guaranteed to refuse.
    """
    if token and verdict_ref and unedited:
        return (
            f"The statement MUST contain [{token}] so the signature names the verdict it "
            f"clears. Any push voids it"
        )
    return (
        "But the authoritative verdict carries no proof that it is still the text the "
        "reviewer posted (a /pulls/N/reviews verdict, an edited issue comment, or one "
        "with no usable API id), so no signature can discharge it: re-run the review so "
        "a fresh unedited verdict is posted, then sign the token that refusal names, or "
        "resolve the DESIGN_CONFLICT in-PR (hstack#1748)"
    )


# hstack#1182: tests-green presence config. Raw comma-separated check
# names resolved by resolve_tests_green_presence_raw in bash; the
# literal value none is the explicit loud opt-out. The prefix only
# feeds the messages so refusals name the exact configuration knob.
# NOTE: no apostrophes or backticks in this section — see the quote-
# balance warning above the hstack#593 block.
tests_green_presence_raw = sys.argv[7].strip() if len(sys.argv) > 7 else "ci,CI gate"
tests_green_env_prefix = sys.argv[8].strip() if len(sys.argv) > 8 else ""
if tests_green_env_prefix:
    tests_green_knob = tests_green_env_prefix + "_TESTS_GREEN_PRESENCE_CHECKS"
else:
    tests_green_knob = "TESTS_GREEN_PRESENCE_CHECKS"
if tests_green_presence_raw.lower() == "none":
    tests_green_presence_names = []
    print(
        "NOTICE: tests-green presence gate explicitly disabled via "
        + tests_green_knob
        + "=none — this consumer declares it runs no CI test aggregate. "
        "Non-green status rollup rows still refuse the merge.",
        file=sys.stderr,
    )
else:
    tests_green_presence_names = [
        name.strip().lower()
        for name in tests_green_presence_raw.split(",")
        if name.strip()
    ]
    if not tests_green_presence_names:
        print(
            "ERROR: "
            + tests_green_knob
            + " resolved to an empty check-name list — set it to the "
            "consumer test-aggregate check name(s), or to the literal "
            "value none to explicitly opt out (hstack#1182).",
            file=sys.stderr,
        )
        sys.exit(1)
# hstack#1414: consumer-specific tests-green exemptions. Raw comma-separated
# check-row names resolved by resolve_tests_green_exempt_raw in bash. Each
# name is a whole-name exact match; a name ending in "/" is a PREFIX match so
# a dynamic per-PR context family is coverable by one entry. Merged ON TOP of
# the built-in review-row exemptions, never replacing them. The prefix only
# feeds the loud announcement so it names the exact configuration knob.
# NOTE: no apostrophes or backticks in this section — see the quote-balance
# warning above the hstack#593 block.
tests_green_exempt_raw = sys.argv[9].strip() if len(sys.argv) > 9 else ""
if tests_green_env_prefix:
    tests_green_exempt_knob = tests_green_env_prefix + "_TESTS_GREEN_EXEMPT_CHECK_NAMES"
else:
    tests_green_exempt_knob = "TESTS_GREEN_EXEMPT_CHECK_NAMES"
tests_green_exempt_exact, tests_green_exempt_prefixes = _tgp.parse_name_list(
    tests_green_exempt_raw
)
# hstack#1919: focus-window waive-FAILED names. Non-empty ONLY when bash saw a
# complete required focus generation (resolve_tests_green_waive_failed_raw),
# which the merge boundary then re-verifies ACTIVE. Same grammar as the exempt
# knob above. No apostrophes or backticks in this section.
tests_green_waive_failed_raw = sys.argv[10].strip() if len(sys.argv) > 10 else ""
tests_green_waive_failed_exact, tests_green_waive_failed_prefixes = _tgp.parse_name_list(
    tests_green_waive_failed_raw
)
# hstack#651: reviews-format consumers (e.g. QTP) post the agent
# verdict via /pulls/N/reviews instead of /issues/N/comments. The
# script accepts both shapes; reviews are normalized to look enough
# like comments that downstream code can iterate one unified list.
try:
    with open(sys.argv[6], encoding="utf-8") as fh:
        pr_reviews_raw = json.load(fh)
except (IndexError, FileNotFoundError):
    pr_reviews_raw = []
pr_reviews = []
for r in pr_reviews_raw if isinstance(pr_reviews_raw, list) else []:
    if not isinstance(r, dict):
        continue
    submitted_at = r.get("submitted_at") or r.get("submittedAt") or ""
    if not submitted_at:
        # hstack#672: malformed/unsubmitted PR-review payloads have no
        # durable ordering timestamp. Ignore them before they can affect
        # same-SHA latest-review selection or MEDIUM-deferral anchors.
        continue
    user = r.get("user") if isinstance(r.get("user"), dict) else {}
    pr_reviews.append({
        "id": r.get("id"),
        "user": user,
        "body": r.get("body") or "",
        # /pulls/N/reviews uses submitted_at; comments use created_at.
        # Normalize so downstream sort by createdAt / created_at works.
        "created_at": submitted_at,
        "createdAt": submitted_at,
        "_source": "review",
    })

errors = []
# Danger plan row H2: "1" only when the parsed --urgent-lane flag was given AND
# urgent_lane.py accepted this PR; the script sets it on this command line, so an
# inherited value never reaches here. It skips ONLY the wait for a review row
# that has not COMPLETED; every verdict, finding and check rule still applies.
urgent_lane_accepted = os.environ.get("URGENT_LANE_ACCEPTED") == "1"

state = pr.get("state") or ""
if state == "MERGED":
    errors.append("PR is already merged")
elif state != "OPEN":
    errors.append(f"PR state is {state!r}, not 'OPEN'")

if pr.get("isDraft"):
    errors.append("PR is still a draft")

mergeable = pr.get("mergeable") or ""
if state == "OPEN":
    if mergeable == "UNKNOWN":
        errors.append("PR mergeable state is 'UNKNOWN' after retry window")
    elif mergeable not in {"MERGEABLE", "CLEAN", "HAS_HOOKS", "UNSTABLE"}:
        errors.append(f"PR mergeable state is {mergeable!r}")

merge_state = pr.get("mergeStateStatus") or ""
if state == "OPEN":
    if merge_state == "UNKNOWN":
        errors.append("PR mergeStateStatus is 'UNKNOWN' after retry window")
    # A conflict-free BEHIND branch merges fine as-is and must NOT be blocked.
    # Fleet repos have no "require branches up to date" protection, so GitHub
    # merges a BEHIND head by bringing the base in. The canonical anti-treadmill
    # doctrine (own-pr.md) forbids rebasing on a bare main-advance, so blocking
    # BEHIND here left the ownership loop no path to merge an otherwise-green
    # PR (hstack#1404). DIRTY (a real merge conflict — also surfaced as
    # mergeable=CONFLICTING above) and BLOCKED (a branch-protection refusal)
    # still block.
    elif merge_state in {"BLOCKED", "DIRTY"}:
        errors.append(f"PR mergeStateStatus is {merge_state!r}")

review_decision = pr.get("reviewDecision") or ""
review_decision_error = ""
if review_decision in {"CHANGES_REQUESTED", "REVIEW_REQUIRED"}:
    review_decision_error = f"PR reviewDecision is {review_decision!r}"

checks = {}
# hstack#1392: a GitHub Actions JOB url is
# ``.../actions/runs/<run_id>/job/<job_id>``. The job id is REGENERATED on every
# re-run attempt of the same run (GITHUB_RUN_ID is preserved across attempts but
# each attempt spawns a fresh job), so the job id uniquely identifies
# (run, attempt) where a bare run id does NOT. The same shape appears in a
# CheckRun ``detailsUrl`` and in the job link agent-review.sh embeds in its
# verdict comment, so this pattern binds a comment to the EXACT attempt that
# produced it — distinguishing a re-run verdict from the prior attempt.
_ACTIONS_JOB_ID_RE = re.compile(r"/actions/runs/\d+/job/(\d+)")
# The run id is the COARSER fallback binding used when a job id is unavailable —
# e.g. the reviewer token lacked ``actions: read`` and could not resolve its job
# id, so the comment carries only ``.../actions/runs/<run_id>``. Run-id binding
# still pins the comment to the right RUN (it cannot distinguish attempts of that
# run), which is strictly better than dropping to the time-window when attempts
# overlap. A job-id match, when both sides carry one, always takes precedence.
_ACTIONS_RUN_ID_RE = re.compile(r"/actions/runs/(\d+)")
# hstack#1392 (HIGH): the job/run id of the comment MUST be read ONLY from the
# dedicated ``**Run:**`` metadata line that agent-review.sh emits — never from
# the whole verdict body. The body also contains LLM-authored FINDINGS that can
# QUOTE an unrelated ``.../actions/runs/<r>/job/<j>`` URL (e.g. a finding citing
# a different PR run). A whole-body search would then bind THIS comment to the
# quoted job id and reject the real selected attempt (run-only fallback + a
# finding quoting ``.../runs/700/job/7001`` would shadow the genuine run-800
# link). The emitter writes exactly one line ``**Run:** <url>[ (attempt N)]``
# (agent-review.sh), so anchoring on ``^\*\*Run:\*\*`` isolates the
# authoritative link and ignores job/run ids appearing anywhere else. ``(.+)``
# already stops at the newline (``.`` excludes it), so no ``$`` end-anchor is
# needed — and omitting it avoids a dollar sign before a double quote, which the macOS
# /bin/bash 3.2 command-substitution+heredoc scanner mis-reads as a locale string.
_RUN_METADATA_LINE_RE = re.compile(r"^\*\*Run:\*\*[ \t]+(.+)", re.MULTILINE)
# hstack#1182: the tests-green gate iterates EVERY raw rollup row, not
# the name-keyed dict below — keying by name lets a twin row (push-event
# duplicate, rerun) mask an IN_PROGRESS or FAILURE sibling, exactly the
# class of hidden failure the gate exists to refuse.
all_check_rows = []
all_check_row_details = []
for source_index, item in enumerate(pr.get("statusCheckRollup") or []):
    # One translation for both callers of the tests-green predicate: a
    # StatusContext state enum becomes the CheckRun-shaped (status, conclusion)
    # pair, an unknown state fails closed, and a non-check entry is skipped.
    _row_state = _tgp.rollup_row_state(item)
    if _row_state is None:
        continue
    typename, name, _row_status, _row_conclusion = _row_state
    row = {"status": _row_status, "conclusion": _row_conclusion}
    # A StatusContext timestamp is its publication time, not an attempt start.
    started_at = ""
    completed_at = ""
    published_at = ""
    # ``job_id`` is the CI JOB that produced this row, extracted from a CheckRun
    # ``detailsUrl`` (``.../actions/runs/<run_id>/job/<job_id>``). Because the job
    # id is regenerated per re-run attempt, it is the deterministic key that
    # binds a verdict comment to the EXACT attempt that posted it — a re-run of
    # the same run gets a new job id, so attempt 1 cannot authenticate attempt 2
    # (hstack#1392).
    job_id = ""
    run_id = ""
    if typename == "CheckRun":
        started_at = item.get("startedAt") or ""
        if item.get("status") == "COMPLETED":
            completed_at = item.get("completedAt") or ""
        _details_url = item.get("detailsUrl") or ""
        _job_m = _ACTIONS_JOB_ID_RE.search(_details_url)
        if _job_m:
            job_id = _job_m.group(1)
        _run_m = _ACTIONS_RUN_ID_RE.search(_details_url)
        if _run_m:
            run_id = _run_m.group(1)
    elif typename == "StatusContext":
        published_at = item.get("startedAt") or ""
    checks[name] = row
    all_check_rows.append((name, row["status"], row["conclusion"]))
    all_check_row_details.append({
        "name": name,
        "status": row["status"],
        "conclusion": row["conclusion"],
        "typename": typename,
        "index": source_index,
        "started_at": started_at,
        "completed_at": completed_at,
        "published_at": published_at,
        "job_id": job_id,
        "run_id": run_id,
    })


# A manual ``workflow_dispatch`` review is surfaced by GitHub as the
# composite check-run name ``Agent PR Review / review``.  It is a real
# review attempt, not a test lane, and may be newer than the automatic
# ``agent-review`` check on the same exact head.  Keep the selection in one
# place so required-check enforcement and the hard review gate cannot
# disagree about which attempt is authoritative (hstack#1391).
_AGENT_REVIEW_CHECK_NAMES = {"agent pr review", "agent-review", "agent review"}
# The manual-dispatch Agent-Review CheckRun name(s). The hstack canonical manual
# workflow (templates/ci/workflows/agent-pr-review.yml.j2) names its job
# ``Agent PR Review (manual)``, so GitHub exposes the CheckRun ``.name`` as
# ``agent pr review (manual)`` (the rollup ``.name`` is the JOB name, proven by
# the bare ``agent pr review`` automatic match above). QTP instead creates its
# dispatch check-run via the API with the composite ``Agent PR Review / review``
# name (QTP#1155). Recognize BOTH so a newer manual re-review is honored on every
# consumer, not only the composite-named one (hstack#1392 review HIGH 3).
_MANUAL_AGENT_REVIEW_CHECK_NAMES = {
    "agent pr review / review",
    "agent pr review (manual)",
}
_AGENT_REVIEW_RUNNING_STATUSES = {
    "IN_PROGRESS", "QUEUED", "PENDING", "EXPECTED", "WAITING", "REQUESTED"
}


def _review_row_recency(row):
    # GitHub ``startedAt`` timestamps are ISO-8601 UTC strings, so lexical
    # ordering is chronological.  Completion time and rollup array order do
    # not prove which attempt STARTED later and must never resolve conflicting
    # verdicts (hstack#1392 review round 2).
    return row["started_at"]


def _review_row_is_success(row):
    return row["status"] == "COMPLETED" and row["conclusion"] == "SUCCESS"


def _review_row_is_skipped(row):
    return row["status"] == "COMPLETED" and row["conclusion"] == "SKIPPED"


def _review_row_block_rank(row):
    # Every non-success outcome blocks.  The rank only makes ambiguous
    # equal/missing-timestamp selection deterministic and independent of the
    # GraphQL rollup order; it never turns one blocker into permission.
    if row["status"] in _AGENT_REVIEW_RUNNING_STATUSES:
        return 3
    if not _review_row_is_success(row) and not _review_row_is_skipped(row):
        return 2
    if _review_row_is_skipped(row):
        return 1
    return 0


def _select_fail_closed_review_row(rows):
    # A SKIPPED twin is non-authoritative when a real row exists (hstack#803),
    # but all-SKIPPED still blocks.  Among real rows, any blocker wins when
    # timestamps cannot establish attempt order.  Prefer a canonical automatic
    # row over the legacy manual composite only when all outcomes are
    # equivalent successes, avoiding a needless manual-verdict dependency.
    real_rows = [row for row in rows if not _review_row_is_skipped(row)]
    candidates = real_rows or rows
    blockers = [row for row in candidates if not _review_row_is_success(row)]
    has_blocker = bool(blockers)
    selected = blockers or candidates
    return max(
        selected,
        key=lambda row: (
            _review_row_block_rank(row),
            # Prefer a canonical automatic row over a manual one ONLY when every
            # candidate is an equivalent success (the documented intent above,
            # avoiding a needless manual-verdict dependency). When selecting
            # among BLOCKERS, prefer the manual row instead: otherwise a
            # deferrable automatic FAILURE could win this tie and mask a
            # same-timestamp manual blocker (e.g. an infrastructure FAILURE with
            # no deferral comment) that must fail closed. A manual review is not
            # part of the MEDIUM-deferral mechanism, so preferring it can only
            # tighten the gate, never wave a block through (hstack#1392 HIGH 2).
            (row["name"].strip().lower() in _MANUAL_AGENT_REVIEW_CHECK_NAMES)
            if has_blocker
            else (row["name"].strip().lower() not in _MANUAL_AGENT_REVIEW_CHECK_NAMES),
            row["typename"] == "CheckRun",
            row["name"].strip().lower(),
            row["status"],
            row["conclusion"],
        ),
    )


def _select_authoritative_review_row(rows):
    if not rows:
        return None
    # Drop SKIPPED twins before comparing attempt recency.  A newer
    # push-event SKIPPED row is never allowed to hide the real completed
    # review on the same head (hstack#803/#1395).
    real_rows = [row for row in rows if not _review_row_is_skipped(row)]
    candidates = real_rows or rows
    # Attempt recency is authoritative before state.  This lets a newer
    # completed rerun supersede an older stuck row, while a newer active or
    # failed rerun blocks an older PASS.  If every row has a real start time,
    # select the latest timestamp group and resolve only an equal-time tie
    # fail-closed.  Any missing timestamp makes cross-row recency unprovable,
    # so resolve the whole set fail-closed instead of trusting list order.
    if all(row["started_at"] for row in candidates):
        latest_started_at = max(
            _review_row_recency(row) for row in candidates
        )
        latest_rows = [
            row for row in candidates
            if _review_row_recency(row) == latest_started_at
        ]
        return _select_fail_closed_review_row(latest_rows)
    return _select_fail_closed_review_row(candidates)


_direct_agent_review_rows = [
    row for row in all_check_row_details
    # Automatic review authority may be either a CheckRun or the normalized
    # ``agent-review`` StatusContext mirror.  Dropping the latter would turn a
    # PENDING status into an absent review and allow a fail-open merge.
    if row["name"].strip().lower() in _AGENT_REVIEW_CHECK_NAMES
]
_manual_agent_review_rows = [
    row for row in all_check_row_details
    if row["typename"] == "CheckRun"
    and row["name"].strip().lower() in _MANUAL_AGENT_REVIEW_CHECK_NAMES
]
_all_agent_review_rows = _direct_agent_review_rows + _manual_agent_review_rows
_real_agent_review_rows = [
    row for row in _all_agent_review_rows
    if not _review_row_is_skipped(row)
]
_comment_binding_review_rows = (
    _real_agent_review_rows or _all_agent_review_rows
)
agent_review_rollup_entry = _select_authoritative_review_row(
    _all_agent_review_rows
)
# FALLBACK binding (hstack#1392): the job-id / run-id binding below is
# authoritative whenever the selected attempt AND the verdict comment both expose
# a CI job id (attempt-precise) or run id (run-precise). This publication-window
# proof is the coarsest path, used when NEITHER id is available on both sides — a
# comment posted by a reviewer build that predates the run/job link emission, or a
# status-only authority (an ``agent-review`` StatusContext has no detailsUrl id at
# all). Time is then the only signal: it binds the comment only when every other
# review row completed, or published, strictly before the selected authority
# reference time. Equal GitHub timestamps are ambiguous at one-second precision,
# so they remain overlapping and this proof stays False (fail closed). Unlike the
# id paths, this fallback NEVER merges a newer attempt over an unresolved older
# one — overlap always fails closed (hstack#1395).
#
# hstack#1392 (HIGH 2): the reference time is the CheckRun attempt start OR, for a
# SUCCESS StatusContext authority (which carries no attempt-start and no job-id
# detailsUrl), its publication time. Requiring a CheckRun here (as the round-1
# code did) made a lone legacy ``agent-review`` StatusContext SUCCESS + its valid
# exact-head bot PASS comment rejected as unbound, breaking the status-only
# fallback the gate promises.
#
# The publication-window binding is enabled for a StatusContext ONLY when it is a
# SUCCESS. A StatusContext has no attempt window, so its publication time cannot
# prove a comment is not a STALE one from an earlier review of the same SHA; for
# a SUCCESS that is harmless (the status already says pass, and any bound
# HIGH/MEDIUM only tightens the gate), but for a non-SUCCESS it would let a stale
# deferral comment authenticate the failure. A non-SUCCESS StatusContext
# therefore stays fail-closed (ref time empty → unbound), preserving the
# round-1 protection.
_selected_authority_ref_time = (
    agent_review_rollup_entry["started_at"]
    if agent_review_rollup_entry
    and agent_review_rollup_entry["typename"] == "CheckRun"
    else (
        agent_review_rollup_entry["published_at"]
        if agent_review_rollup_entry
        and agent_review_rollup_entry["typename"] == "StatusContext"
        and agent_review_rollup_entry["status"] == "COMPLETED"
        and agent_review_rollup_entry["conclusion"] == "SUCCESS"
        else ""
    )
)
_selected_review_comment_window_proven = bool(
    agent_review_rollup_entry
    and _selected_authority_ref_time
    and (
        len(_comment_binding_review_rows) == 1
        or all(
            row["index"] == agent_review_rollup_entry["index"]
            or (
                (
                    row["typename"] == "CheckRun"
                    and row["completed_at"]
                    and row["completed_at"] < _selected_authority_ref_time
                )
                or (
                    row["typename"] == "StatusContext"
                    and row["published_at"]
                    and row["published_at"] < _selected_authority_ref_time
                )
            )
            for row in _comment_binding_review_rows
        )
    )
)
# A lone selected CheckRun still needs attempt-local comment binding. Without
# this gate, an older same-SHA verdict/deferral comment can authenticate a
# newer infrastructure failure merely because no sibling review row remains
# in the rollup. StatusContext authority has no attempt-start timestamp, so it
# continues to rely on its fail-closed publication selection above.
_selected_review_comment_window_required = bool(
    _comment_binding_review_rows
)
# Verdict mirrors are StatusContexts, so their exported ``startedAt`` is a
# publication timestamp.  That timestamp is invalid for cross-kind review
# attempt ordering above, but it is exactly the recency key needed among
# homogeneous verdict publications.  Feed copies with that dedicated key into
# the common fail-closed selector so newer verdict mirrors supersede older ones.
_agent_review_verdict_rows = []
for row in all_check_row_details:
    if (
        row["typename"] == "StatusContext"
        and row["name"].strip().lower() == "agent-review/verdict"
    ):
        verdict_row = dict(row)
        verdict_row["started_at"] = row["published_at"]
        _agent_review_verdict_rows.append(verdict_row)
_agent_review_verdict_entry = (
    _select_authoritative_review_row(_agent_review_verdict_rows)
    if _agent_review_verdict_rows
    else None
)
_manual_review_success_selected = bool(
    agent_review_rollup_entry
    and agent_review_rollup_entry["name"].strip().lower()
        in _MANUAL_AGENT_REVIEW_CHECK_NAMES
    and agent_review_rollup_entry["status"] == "COMPLETED"
    and agent_review_rollup_entry["conclusion"] == "SUCCESS"
)

if os.environ.get("FAST_PLATFORM_RULE") == "true":
    sys.path.insert(0, str(__import__("pathlib").Path(os.environ["TESTS_GREEN_PREDICATE_PY"]).parent))
    from fast_platform_rule import retained_rows

    _rule_required = retained_rows([{"name": name, "typename": "CheckRun"} for name in required_checks],
                                   os.environ.get("MERGE_GATE_NEVER_WAIVED", "").split(","))
    required_checks = [row["name"] for row in _rule_required]

required_check_errors = []
for name in required_checks:
    normalized_required_name = name.strip().lower()
    if normalized_required_name in _AGENT_REVIEW_CHECK_NAMES:
        required_row = agent_review_rollup_entry
        if urgent_lane_accepted and (required_row is None or required_row["status"] != "COMPLETED"):
            # Danger plan row H2: the lane merges before the review; a COMPLETED row is judged below.
            continue
        if required_row is None:
            required_check_errors.append(
                (name, "", "", "required check missing: " + name)
            )
            continue
        status = required_row["status"]
        conclusion = required_row["conclusion"]
    elif name not in checks:
        required_check_errors.append(
            (name, "", "", "required check missing: " + name)
        )
        continue
    else:
        status = checks[name]["status"]
        conclusion = checks[name]["conclusion"]
    if status != "COMPLETED":
        required_check_errors.append(
            (
                name,
                status,
                conclusion,
                f"required check not completed: {name} status={status!r}",
            )
        )
    elif conclusion != "SUCCESS":
        required_check_errors.append(
            (
                name,
                status,
                conclusion,
                f"required check not successful: {name} conclusion={conclusion!r}",
            )
        )

unresolved = []
for page in thread_pages:
    nodes = (
        page.get("data", {})
        .get("repository", {})
        .get("pullRequest", {})
        .get("reviewThreads", {})
        .get("nodes", [])
    )
    for node in nodes:
        if node.get("isOutdated"):
            continue
        if not node.get("isResolved"):
            unresolved.append(node.get("path") or "<unknown>")

if unresolved:
    errors.append("unresolved review threads remain: " + ", ".join(sorted(set(unresolved))))

# Agent-review finding-aware gate: every HIGH and, by
# default, MEDIUM finding to be addressed before merge. An explicit base-owned
# false keeps MEDIUM advisory (hstack#1301).
#
# Why this exists: the CHECK conclusion (SUCCESS/FAILURE) tracks the
# OVERALL verdict (HIGH≥1 or DESIGN_CONFLICT≥1 → FAIL, else PASS —
# MEDIUM does not fail the verdict). But the reviewer occasionally
# produces a verdict=PASS label whose per-severity sections still list
# a HIGH/MEDIUM/DESIGN_CONFLICT finding — the label is rolled up at the top
# and the CHECK is rendered green on the label alone. This block
# re-parses the counts so a mislabelled BLOCKING finding cannot ride a
# green check to merge.
#
# This block parses the most recent ``## Agent Review —`` comment
# matching the current PR head SHA, extracts the HIGH and
# MEDIUM/DESIGN_CONFLICT counts from the per-severity section headers, and
# blocks merge unless:
#   (a) HIGH=0 AND DESIGN_CONFLICT=0, OR
#   (b) the HIGH-ultramerge deferral path applies (unchanged), OR
#   (c) the PR metadata looks like an HStack sync propagation (sync
#       title plus `.hstack.yaml` / `.hstack-rendered-hashes.json` in the
#       changed-file list, OR the `hstack-sync` label — an explicit
#       operator/tooling propagation marker, honored unless
#       HSTACK_SYNC_LABEL_DISABLED=1), the current bot-authored Agent Review has only
#       REDIRECT_TO_HSTACK canonical candidates (no HIGH/MEDIUM/
#       DESIGN_CONFLICT findings), and those candidates have been filed
#       upstream by a top-level "HStack sync Agent Review redirected to
#       hstack#<N>" comment whose referenced hstack issues cite the exact
#       current redirect entries from this PR.
#
# A stale comment (SHA != current head) is treated as "no review for
# this head". A comment whose verdict is INFRASTRUCTURE is skipped by
# this block, which reads findings. Both are refused further down: a
# head merges only on a PASS or FAIL verdict (hstack#4158).
agent_review_ultramerge_deferred = False
# Set ONLY by a fully-validated medium-only deferral cross-link (see
# DEFERRED_FIRST_LINE_RE below) and ONLY when high_n == 0 and
# design_conflict_n == 0. A malformed, stale, forged, or unmatched-SHA
# cross-link leaves this False and appends a loud error — never fails open.
agent_review_medium_only_deferred = False
agent_review_hstack_sync_pr = False
agent_review_hstack_sync_redirected = False
hstack_sync_redirect_candidates: list[tuple[str, int, list[str]]] = []
HSTACK_REPO = "hadrien-de-march/hstack"
HIGH_HEADER_RE = re.compile(r"^### HIGH \((\d+)\)", re.MULTILINE)
MEDIUM_HEADER_RE = re.compile(r"^### MEDIUM \((\d+)\)", re.MULTILINE)
LOW_HEADER_RE = re.compile(r"^### LOW \((\d+)\)", re.MULTILINE)
DESIGN_CONFLICT_HEADER_RE = re.compile(
    r"^### DESIGN_CONFLICT \((\d+)\)", re.MULTILINE
)
# The ONE definition, shared with the entry parser: the count this gate reads
# off the header and the entries it parses below the header come from one
# pattern, so they cannot disagree about where the section is (hstack#1616).
REDIRECT_TO_HSTACK_HEADER_RE = _rei.SECTION_HEADER_RE
INFRASTRUCTURE_TITLE_RE = re.compile(r"^## Agent Review — INFRASTRUCTURE")
# Deferral cross-link first-line shapes. The ``(?P<kind>issue )?`` group
# lets the verification branch on whether the target is a tracking ISSUE
# (verify via ``gh issue view``, accept OPEN/CLOSED) or a follow-up PR
# (verify via ``gh pr view``, accept OPEN/MERGED).
# ``DEFERRED_FIRST_LINE_RE`` (the ``MEDIUMs deferred to …`` shape) drives
# the medium-only deferral exemption: when a consumer opts into strict
# MEDIUM (``review.medium_blocks_merge: true``) a MEDIUM blocks the merge
# UNLESS a VALIDATED medium-only deferral cross-link is present for the
# current head. That is the third mode — neither "block, no deferral" nor
# "advisory, silently droppable" — and it is the lived QTP policy this
# gate now implements: any HIGH means every HIGH and every MEDIUM is fixed
# in-parent (no deferral); a MEDIUM-only verdict defers to a deferred-medium
# follow-up issue and the parent merges. The shape stays in lock-step with
# pr-finish-deferred-merge.sh, which already validates it before handing
# off to this gate. The ULTRAMERGE_* shapes below drive the separate
# HIGH/mixed ultramerge deferral path.
DEFERRED_FIRST_LINE_RE = re.compile(
    r"^MEDIUMs deferred to (?P<kind>issue )?#(\d+)$"
)
ULTRAMERGE_HIGH_DEFERRED_FIRST_LINE_RE = re.compile(
    r"^HIGHs deferred \(ultramerge\) to (?P<kind>issue )?#(\d+)$"
)
ULTRAMERGE_MIXED_DEFERRED_FIRST_LINE_RE = re.compile(
    r"^findings deferred \(ultramerge\) to (?P<kind>issue )?#(\d+)$"
)
HSTACK_SYNC_REDIRECT_FIRST_LINE_RE = re.compile(
    r"^HStack sync Agent Review redirected to "
    r"(?P<refs>hstack#\d+(?:,\s*hstack#\d+)*)$"
)
# hstack#651: QTP / "Automated <name>/<engine> review" body shape.
# These bodies live in ``/pulls/N/reviews`` instead of
# ``/issues/N/comments``; the verdict label is ``Verdict: **FAIL**``
# (no em-dash), and findings are listed inline with bracketed-severity
# tags rather than per-severity section headers.
LOSEIT_REVIEW_HEADER_RE = re.compile(r"^Automated [\w-]+/[\w-]+ review for #\d+", re.MULTILINE)
LOSEIT_VERDICT_RE = re.compile(r"^\s*Verdict:\s*\*\*(FAIL|PASS)\*\*", re.MULTILINE)
LOSEIT_INLINE_FINDING_RE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?"
    r"\[(DESIGN[_ ]CONFLICT|HIGH|MEDIUM|LOW)\](?:[ \t]+|$)(.*)$",
    re.IGNORECASE | re.MULTILINE,
)
AGENT_REVIEW_BOT_LOGINS = {"github-actions[bot]", "github-actions"}
SYNC_TITLE_RE = re.compile(r"^(?:chore:\s*hstack sync|Sync HStack)\b", re.IGNORECASE)
_hstack_issue_body_cache: dict[tuple[int, str], tuple[Optional[list[str]], Optional[str]]] = {}

def _comment_author_login(comment: dict) -> str:
    user = comment.get("user")
    if isinstance(user, dict):
        login = user.get("login")
        if isinstance(login, str):
            return login
    author = comment.get("author")
    if isinstance(author, dict):
        login = author.get("login")
        if isinstance(login, str):
            return login
    return ""

def _is_canonical_agent_review_body(body: str) -> bool:
    return body.lstrip().startswith("## Agent Review")

def _is_qtp_agent_review_body(body: str) -> bool:
    # hstack#651: ``Automated <agent>/<engine> review for #N`` style.
    return bool(LOSEIT_REVIEW_HEADER_RE.match(body.lstrip()))

def _is_agent_review_comment(comment: dict, body: str) -> bool:
    if not (
        _is_canonical_agent_review_body(body)
        or _is_qtp_agent_review_body(body)
    ):
        return False
    return _comment_author_login(comment) in AGENT_REVIEW_BOT_LOGINS

def _changed_paths(pr: dict) -> set[str]:
    paths: set[str] = set()
    for item in pr.get("files") or []:
        if isinstance(item, str):
            path = item
        elif isinstance(item, dict):
            path = item.get("path") or ""
        else:
            path = ""
        if path:
            paths.add(path)
    return paths

# ``**Source SHA:** `<40-hex>` `` — the line both the tracking-issue body and
# the parent defer comment stamp with the head SHA the deferred findings were
# captured on. Matching them is how the close-currency check (below) confirms a
# CLOSED tracking issue body still describes the CURRENT findings.
# NB (macOS bash 3.2): this ``$( ... <<PY ... )`` command-substitution heredoc
# is re-lexed by bash 3.2, which tracks quote spans — so this added code keeps
# the apostrophe count it contributes EVEN (here and below: zero). The existing
# block keeps its own apostrophe parity even; new prose avoids the character.
_SOURCE_SHA_RE = re.compile(r"(?im)^\s*\*\*Source SHA:\*\*\s*`([0-9a-f]{7,40})`")

def _parse_source_sha(text: str) -> str:
    match = _SOURCE_SHA_RE.search(text or "")
    return match.group(1).lower() if match else ""


def _gh_stdout(argv: list) -> str:
    """Run gh at the class this gate exports (HSTACK_GH_CLASS=critical); a failed call raises naming it."""
    proc = _gbr.bounded_read(["gh", *argv], f"gh {argv[0]} {argv[-1]}"[:200])
    if proc.returncode != 0:
        detail = _gbr.read_failure(proc) or (proc.stderr or proc.stdout or "").strip()[:200]
        raise RuntimeError(f"gh {argv[0]} {argv[-1]} exited {proc.returncode}: {detail}")
    return proc.stdout

def _closing_pr_refs(repo_full: str, target: str) -> tuple[list, Optional[str]]:
    """The closing PRs of issue #target, through GraphQL (_closing_refs_graphql beside this gate); (refs, error)."""
    scripts_dir = os.path.dirname(os.environ["DEFERRAL_THEME_SECTIONS_PY"])
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import _closing_refs_graphql as crg
    except ImportError as exc:
        return [], (f"the closing-links reader _closing_refs_graphql beside this gate cannot load ({exc}); "
                    "re-run hstack sync")
    try:
        refs = crg.closing_refs(_gh_stdout, repo=repo_full, number=int(target))
    except crg.ClosingRefsError as exc:
        return [], str(exc)
    for ref in refs:
        try:
            owner_login = ref["repository"]["owner"]["login"]
            repo_name = ref["repository"]["name"]
        except (KeyError, TypeError):
            return [], f"the closing links of {repo_full}#{target}: missing PR repository identity in {ref!r}"
        if not all(isinstance(part, str) and part.strip() for part in (owner_login, repo_name)):
            return [], f"the closing links of {repo_full}#{target}: invalid PR repository identity in {ref!r}"
        ref["repo"] = f"{owner_login}/{repo_name}"
    return refs, None


def _commit_closed_refs(repo_full: str, target: str) -> tuple[list, Optional[str]]:
    """The merged PRs whose COMMIT closed tracker #target, read only when closedByPullRequestsReferences
    is empty: a closing keyword in a PR TITLE reaches the squash commit message, GitHub closes the issue
    by that commit and links no PR (QTP #23379 by #24478, refused on QTP #24276). The ONE reading the
    MEDIUM-defer watchdog shares (_tracker_commit_close.commit_closing_prs): a merged PR into the
    default branch naming the issue with a closing keyword. Returns (refs, error)."""
    scripts_dir = os.path.dirname(os.environ["DEFERRAL_THEME_SECTIONS_PY"])
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import _tracker_commit_close as tcc
    except ImportError as exc:
        return [], (f"the closing-commit reader _tracker_commit_close beside this gate cannot load ({exc}); "
                    "re-run hstack sync")
    try:
        found = tcc.commit_closing_prs(_gh_stdout, repo=repo_full, issue_number=int(target))
    except tcc.CommitCloseError as exc:
        return [], str(exc)
    return [{"number": close.number, "repo": close.repo, "note": close.render()} for close in found], None


def _closed_by_current_merged_pr(
    *,
    target: str,
    head_sha: str,
    severity_label: str,
    deferred_shape: str,
    repo_full: str,
    closing_prs: list,
    defer_comment_created_at: str,
) -> tuple[bool, Optional[str]]:
    """Close-currency leg (b) of HIGH-2 (hstack#1104).

    A CLOSED tracking issue is accepted only when it was closed by a MERGED PR
    whose ``mergedAt`` is at or after the parent defer comment ``created_at``.
    A stale in-flight fixer PR (created for an EARLIER head, before this
    deferral was filed) merges BEFORE ``defer_comment_created_at`` — rejected. A
    non-PR/manual close has no ``closedByPullRequestsReferences`` entry —
    rejected. Returns ``(ok, error)``; ``error`` is None on success.
    """
    # NB: the whole ``$( ... <<PY ... )`` block is re-lexed by macOS bash 3.2,
    # which tracks quote spans, so this added code keeps its contributed
    # apostrophe count EVEN (here zero) — prose and error strings avoid them.
    if not defer_comment_created_at:
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a [{deferred_shape}] cross-link to deferred-medium issue "
            f"#{target} which is CLOSED, but the parent defer comment carries "
            "no timestamp to verify the close is current — cannot prove the "
            "close corresponds to the CURRENT findings; refusing to merge the "
            "parent (hstack#1104 HIGH-2)"
        )
    if not closing_prs:
        closing_prs, commit_error = _commit_closed_refs(repo_full, target)
        if commit_error:
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link to deferred-medium issue "
                f"#{target} which is CLOSED with no linked closing pull request, "
                f"and its closing commit could not be read ({commit_error}); "
                "refusing to merge the parent (hstack#1104 HIGH-2)"
            )
    if not closing_prs:
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a [{deferred_shape}] cross-link to deferred-medium issue "
            f"#{target} which is CLOSED, but no closing pull request is "
            "recorded (closedByPullRequestsReferences is empty) — a manual or "
            "non-PR close cannot have landed the deferred fix; refusing to "
            "merge the parent (hstack#1104 HIGH-2)"
        )
    seen: list[str] = []
    unread_prs: list[str] = []
    for ref in closing_prs:
        if not isinstance(ref, dict):
            continue
        pr_number = ref.get("number")
        if pr_number is None:
            continue
        try:
            view = _gbr.bounded_read(
                ["gh", "pr", "view", str(pr_number), "--repo", ref.get("repo") or repo_full,
                 "--json", "state,mergedAt,createdAt"],
                f"gh pr view {pr_number}",
            )
        except OSError as exc:
            seen.append(f"#{pr_number}[view-failed {exc}]")
            continue
        unread = _gbr.read_failure(view)
        if unread:
            unread_prs.append(unread)
            seen.append(f"#{pr_number}[view-failed {unread}]")
            continue
        if view.returncode != 0:
            err_clip = (view.stderr or view.stdout or "").strip()[:200]
            seen.append(
                f"#{pr_number}[view-failed rc={view.returncode} {err_clip!r}]"
            )
            continue
        try:
            pr_obj = json.loads(view.stdout or "{}")
        except Exception:  # pragma: no cover - surface JIT
            seen.append(f"#{pr_number}[unparseable]")
            continue
        pr_state = str(pr_obj.get("state") or "").strip().upper() or "UNKNOWN"
        merged_at = str(pr_obj.get("mergedAt") or "").strip()
        created_at = str(pr_obj.get("createdAt") or "").strip()
        merged_at_render = merged_at or "none"
        created_at_render = created_at or "none"
        seen.append(
            f"#{pr_number}[state={pr_state} createdAt={created_at_render} "
            f"mergedAt={merged_at_render}]"
        )
        if pr_state != "MERGED" or not merged_at or not created_at:
            continue
        # The closing PR must have been OPENED at or after the parent defer
        # comment. A PR created after this deferral was filed was necessarily
        # produced FOR the current findings. A stale fixer OPENED for an
        # EARLIER head (created before this defer) can still MERGE after it, so
        # mergedAt alone is insufficient (hstack#1104 HIGH-2 round-2): an old
        # fixer cannot have been OPENED after a defer that did not yet exist.
        # ISO-8601 ``Z`` timestamps compare correctly as strings (fixed-width,
        # UTC); ``>=`` lets a PR opened in the same second as the defer pass.
        if created_at >= defer_comment_created_at:
            note = ref.get("note")
            if note:
                print(f"deferred-medium issue #{target}: {note}", file=sys.stderr)
            earlier = ", ".join(seen[:-1])
            if earlier:  # a closing PR whose read failed is said even when another one proves the fix
                print(f"deferred-medium issue #{target}: closed by #{pr_number}; closing PRs that proved nothing "
                      f"before it: {earlier}", file=sys.stderr)
            return True, None
    seen_render = ", ".join(seen) or "none"
    if unread_prs:  # a closing PR nobody could read may be the very one that proves the fix: refuse, and say so
        return False, (
            f"could not read the closing PRs of deferred-medium issue #{target}, so the close is not proven "
            f"(closing PRs: {seen_render}); refusing to merge the parent until the read succeeds"
        )
    return False, (
        f"Agent Review for head {head_sha[:8]} has {severity_label} "
        f"and a [{deferred_shape}] cross-link to deferred-medium issue #{target} "
        "which is CLOSED, but no closing PR is MERGED and was OPENED at or "
        f"after the parent defer comment time {defer_comment_created_at!r} "
        f"(closing PRs: {seen_render}) — the close may be a STALE in-flight "
        "fixer OPENED for an EARLIER deferral that merged later, so the "
        "current findings fix has not been proven to land; refusing to merge "
        "the parent (hstack#1104 HIGH-2)"
    )

def _theme_parent_section(deferred, *, parent_pr: str, source_sha: str, tracker: int, repo_full: str):
    """The counted section of THIS parent in a theme tracker, read through the ONE writer check
    (_deferral_theme_sections.writer_checked_bodies with _own_pr_review_state_chain.repo_permission): a
    section or seal up to the first seal by an author without write, maintain or admin permission on
    *repo_full*, or a permission lookup that fails, is a ValueError naming the author and the repository.
    Only the theme branch calls it, so a per-parent tracker never asks for a permission. The VOID seal
    of a partial follow-up is read past exactly as the deferral poster reads it (_theme_void_bodies.counted_parent_section,
    QTP #26756): a section posted after it counts; a genuine seal still ends the counted sections."""
    if not str(parent_pr).isdigit():
        raise ValueError(f"the parent PR number is unknown ({parent_pr!r})")
    scripts_dir = os.path.dirname(os.environ["DEFERRAL_THEME_SECTIONS_PY"])
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        from _own_pr_review_state_chain import repo_permission
        from _theme_void_bodies import counted_parent_section
    except ImportError as exc:
        raise ValueError(f"a theme tracker reader beside this gate cannot load ({exc}); re-run hstack sync") from exc
    try:
        return counted_parent_section(
            list(deferred.get("comments") or []), repo_permission(repo_full), run_gh=_gh_stdout, repo=repo_full,
            tracker=tracker, parent=int(parent_pr), source_sha=source_sha,
        )
    except RuntimeError as exc:  # _gh_stdout: a sealer PR that cannot be read never reads as void or as a seal
        raise ValueError(f"a sealer of theme tracker #{tracker} cannot be read ({exc})") from exc

def _verify_deferral_target(
    *,
    target: str,
    is_issue: bool,
    repo_full: str,
    head_sha: str,
    severity_label: str,
    deferred_shape: str,
    expected_deferral_base: str,
    require_head_source_sha_match: bool,
    defer_comment_source_sha: str = "",
    defer_comment_created_at: str = "",
    required_finding_citations: Optional[list[str]] = None,
    required_finding_records: Optional[list[tuple[str, str]]] = None,
    parent_pr: str = "",
) -> tuple[bool, Optional[str]]:
    """Verify a deferral cross-link target is in an acceptable state.

    Returns ``(ok, error)``:
      * ``(True, None)`` — the target is a healthy deferral target and
        the merge may proceed.
      * ``(False, "...")`` — the target is in a blocking state; the
        string is the merge-gate error to surface.

    ``require_head_source_sha_match`` selects the head fence, and the two
    call sites differ DELIBERATELY:
      * MEDIUM site -> True. It drops the ``head_sha in body`` substring test
        during comment selection (that test false-blocks the canonical
        abbreviated-SHA deferral), so the head tie is proven here instead by
        prefix-matching the defer comment ``**Source SHA:**`` against the head.
      * ultramerge site -> False. It keeps its own ``head_sha in body`` fence,
        and its legacy PR form is not required to carry a ``**Source SHA:**``
        line at all, so enabling the fence there would newly refuse valid
        deferrals. Left as-is.

    Two target kinds (A1b), shared by the HIGH-ultramerge and
    MEDIUM verification sites (DRY — same code in 2 sites with drift risk):

      * ISSUE (canonical A1b): a ``deferred-medium`` tracking issue verified via
        ``gh issue view``. The issue MUST carry the ``deferred-medium`` label AND
        declare a resolvable owner, and its state gates as follows:

        - OPEN: accepted only when the tracking issue labels, owner, and
          ``**Source SHA:**`` match the parent defer comment. The
          ``deferred-medium`` label fires ``a follow-up PR`` to produce the real-fix
          PR, so a cross-link to a non-``deferred-medium`` issue (a malformed or
          hand-written reference) means the fix workflow never runs and the
          deferral is untracked — refuse it (hstack#1104 agent-review MEDIUM).
          ``the deferred-medium follow-up`` ALSO refuses an ownerless issue, so an
          ownerless ``deferred-medium`` issue would pass the label check yet produce
          no fix — require a resolvable owner too (hstack#1104 agent-review
          HIGH-1). The Source SHA match prevents a stale or unrelated OPEN
          issue from satisfying the parent merge gate.
        - CLOSED: accepted ONLY when the close is CURRENT for the deferred
          findings. CLOSED nominally means the real-fix PR auto-produced by
          ``a follow-up PR`` already landed and closed the issue (terminal
          success). But with the OPEN-issue reuse+refresh path, a STALE
          in-flight fixer PR (started for an EARLIER head) can close a tracking
          issue that was just refreshed for the CURRENT head — the gate would
          then read CLOSED and merge the parent before the re-triggered fix for
          the current findings lands (hstack#1104 agent-review HIGH-2). The
          close is accepted only when BOTH hold:
            (a) the issue body ``**Source SHA:**`` equals the parent defer
                comment ``**Source SHA:**`` (the refreshed body still
                describes the CURRENT findings — a never-refreshed or
                hand-written cross-link to an unrelated closed issue is
                rejected here); AND
            (b) the issue was closed by a MERGED PR whose ``createdAt`` is at
                or after the parent defer comment ``created_at`` (the closing
                fix was OPENED for THIS deferral, not an earlier one — a stale
                fixer OPENED for an earlier head that merges later, or a
                non-PR/manual close, is rejected here). ``createdAt`` not
                ``mergedAt``: an old fixer can MERGE after a newer defer, but
                cannot have been OPENED after a defer that did not yet exist.
          Both legs are conservative: when the close cannot be PROVEN current,
          the gate FAILS rather than merges (the right direction — a false
          block costs a re-poll, a false merge ships an unfixed parent). The
          tiny tradeoff is clock-skew at the (a)+(b) boundary: a legitimate fix
          OPENED in the same second as the defer comment is timestamp-compared
          with ``>=``, so it passes; only a PR opened strictly BEFORE the defer
          comment is treated as stale.
        Drafts/base-ref do not apply to issues.
      * PR (legacy form): a follow-up PR verified via ``gh pr view``.
        Accept OPEN (non-draft, on ``expected_deferral_base``) or MERGED
        (hstack#938 — MERGED is terminal-success). CLOSED is abandoned.
    """
    # ``obj_word`` is the human noun in prose ("issue" / "PR"); ``gh_subcmd``
    # is the literal lowercase gh subcommand used in the ``gh <subcmd> view``
    # diagnostic. The legacy PR-form message used ``gh pr view`` (lowercase),
    # so keep that exact shape for backward-compat with existing tests.
    obj_word = "issue" if is_issue else "PR"
    gh_subcmd = "issue" if is_issue else "pr"
    # Head fence. Callers that do NOT substring-test ``head_sha in body`` during
    # comment selection (the MEDIUM path) must prove HERE that the defer comment
    # describes the CURRENT head, or nothing anywhere ties the cross-link to it.
    #
    # This is a REAL comparison, not the substring test it replaces: the old
    # test only proved the head appeared somewhere in the prose, so a comment
    # naming the head in prose while carrying a STALE ``**Source SHA:**``, plus
    # an issue carrying that SAME stale SHA, agreed with each other and merged —
    # stale TOGETHER. Prefix-match both directions because ``_SOURCE_SHA_RE``
    # accepts 7-40 hex by design (an abbreviated SHA is canonical, and the QTP
    # recipe mandates a bold-backtick ``**Source SHA:**`` in BOTH the issue and
    # the parent comment, so this is satisfiable for every valid deferral).
    # A MISSING Source SHA cannot prove currency and fails closed.
    if require_head_source_sha_match:
        _comment_sha = (defer_comment_source_sha or "").lower()
        _head_sha_lower = (head_sha or "").lower()
        if not _comment_sha or not _head_sha_lower or not (
            _head_sha_lower.startswith(_comment_sha)
            or _comment_sha.startswith(_head_sha_lower)
        ):
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link to {obj_word} #{target}, "
                f"but the parent defer comment Source SHA "
                f"[{_comment_sha or 'MISSING'}] is not the current head "
                f"[{_head_sha_lower or 'MISSING'}] — the deferral describes a "
                "different (stale) head, so it cannot discharge the findings on "
                "THIS head; re-post the defer comment with the current "
                "**Source SHA:** before merging"
            )
    view_args = (
        # Issue form ALSO fetches ``labels`` (require ``deferred-medium`` — state
        # alone would let any OPEN/CLOSED issue satisfy the gate), ``body``
        # (owner resolution + the close-currency Source-SHA match), and the
        # close metadata (``closedByPullRequestsReferences`` to identify the
        # closing PR for the close-currency check), plus ``url`` — the ONLY
        # field in this payload that proves the resolved target is an ISSUE and
        # not a PULL REQUEST (see the kind fence below).
        ["gh", "issue", "view", target, "--repo", repo_full,
         "--json", "state,labels,body,url,title,comments"]
        if is_issue
        else [
            "gh", "pr", "view", target, "--repo", repo_full,
            "--json", "state,isDraft,baseRefName",
        ]
    )
    try:
        result = _gbr.bounded_read(view_args, f"gh {gh_subcmd} view {target}")
    except Exception as exc:  # pragma: no cover - surface JIT
        return False, (
            f"could not verify deferral {obj_word} #{target} state: {exc!r}"
        )
    unread = _gbr.read_failure(result)
    if unread:
        return False, f"could not read deferral {obj_word} #{target}, so the merge is refused for now. {unread}"
    if result.returncode != 0:
        stderr_text = (result.stderr or "").strip() or "no stderr"
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a '{deferred_shape}' cross-link to {obj_word} #{target}, "
            f"but `gh {gh_subcmd} view #{target}` failed "
            f"(rc={result.returncode}): {stderr_text}"
        )
    try:
        deferred = json.loads(result.stdout or "{}")
    except Exception as exc:  # pragma: no cover - surface JIT
        return False, (
            f"could not parse deferral {obj_word} #{target} state: {exc!r}"
        )
    deferred_state = str(deferred.get("state") or "").strip().upper()
    if is_issue:
        # KIND FENCE — runs FIRST: every issue-form check below is meaningless
        # until the target is PROVEN to be an issue.
        #
        # ``is_issue`` is decided SOLELY by the word ``issue`` in the defer
        # comment, which the SAME untrusted author writes — it states an intent,
        # it does not establish a fact. And GitHub numbers issues and PRs in ONE
        # sequence, so ``gh issue view <pr-number>`` RESOLVES: it exits 0 and
        # returns state/labels/body/closedByPullRequestsReferences for the PULL
        # REQUEST, in the SAME SHAPE an issue returns — every key present, so
        # nothing here can tell the two apart. Verified live against this repo:
        # ``gh issue view 1426`` -> rc=0 state MERGED, ``gh issue view 1427``
        # -> rc=0 state OPEN; both are PRs. (Those two happen to carry empty
        # ``labels``, so they would fail the deferred-medium check below on their own
        # — the reachable case is a PR that DOES carry deferred-medium, which this
        # kind fence is what stops.) ``url`` is the ONE field that
        # discriminates: ``/issues/<n>`` vs ``/pull/<n>``.
        #
        # This is not only a spoof surface. ``a follow-up PR`` triggers on
        # ``issues: [labeled, reopened]``. A PR carrying ``deferred-medium`` emits
        # ``pull_request.labeled`` and NEVER ``issues.labeled``, so the stated
        # invariant this whole fence exists to enforce — that a follow-up PR
        # produces the real-fix PR — would silently NOT hold, and the deferral
        # would discharge with no fix workflow ever running. Fail closed.
        # NB (macOS bash 3.2): keep the contributed apostrophe count EVEN
        # (here zero) — see the seam notes above.
        deferred_url = str(deferred.get("url") or "")
        url_render = deferred_url or "MISSING"
        if "/issues/" not in deferred_url:
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link naming issue #{target}, "
                f"but #{target} resolves to [{url_render}] — that is a PULL "
                "REQUEST, not an issue (GitHub numbers issues and PRs in one "
                "sequence, so gh issue view answers rc=0 for a PR number and "
                "the payload cannot be told apart). a follow-up PR triggers on "
                "[issues: labeled, reopened]; a PR labelled deferred-medium emits "
                "pull_request.labeled and NEVER issues.labeled, so no real-fix "
                f"PR would ever be produced for {severity_label} and the "
                "deferred findings would stay unfixed; re-post the defer "
                "comment naming a real deferred-medium tracking ISSUE before merging"
            )
        # Issue form: the issue MUST carry the ``deferred-medium`` label. The
        # label is the tracking marker that a MEDIUM was deferred; without it a
        # cross-link to an arbitrary OPEN/CLOSED issue (malformed or
        # hand-written) would satisfy the gate while the deferral stays
        # untracked (hstack#1104 agent-review MEDIUM). No owner / no auto-fixer
        # is required (operator directive 2026-07-21: medium-defer is codex-free
        # — a plain ``deferred-medium`` tracking issue is the whole artifact; the
        # deferred finding is resolved by a later follow-up PR at the discretion
        # of the owner). The Source-SHA anti-staleness proof below still applies.
        deferred_label_names = [
            str(lbl.get("name") if isinstance(lbl, dict) else lbl)
            for lbl in (deferred.get("labels") or [])
        ]
        deferred_labels = set(deferred_label_names)
        deferred_body = str(deferred.get("body") or "")
        if deferred_state not in {"OPEN", "CLOSED"}:
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a '{deferred_shape}' cross-link, but tracking issue "
                f"#{target} state is {deferred_state or 'UNKNOWN'!r} (must be "
                "OPEN or CLOSED — a missing/404 issue means the deferral is "
                "untracked)"
            )
        # Accept the new ``deferred-medium`` label OR the legacy ``codex:fix``
        # label. The rename (2026-07-21) is rolled out canonically-first then
        # synced into consumers, so during the migration window a
        # correctly-cross-linked tracker created BEFORE a consumer sync still
        # carries the old label — refusing it would make a valid current-head
        # deferral unmergeable purely on a label-name transition. Once all
        # consumers have synced and no ``codex:fix`` trackers remain OPEN, the
        # legacy alias can be dropped.
        _deferral_tracking_labels = {"deferred-medium", "codex:fix"}
        if not (deferred_labels & _deferral_tracking_labels):
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a '{deferred_shape}' cross-link to issue #{target}, but "
                "that issue does not carry the 'deferred-medium' label (labels: "
                f"{sorted(deferred_labels) or 'none'}) — a non-deferred-medium "
                "cross-link leaves the deferral untracked; refusing to merge "
                "the parent"
            )
        # HIGH-2 (hstack#1104): both OPEN and CLOSED tracking issues must
        # describe THIS deferral. Otherwise a stale or unrelated OPEN issue can
        # satisfy the cross-link while its real-fix run works on old findings.
        # CLOSED adds a second proof below: a current merged closing PR.
        # theme-medium-trackers PR 1 (QTP DECIDED #18222 c7273961784 and
        # c7273970531): a THEME tracker holds one section comment per parent PR,
        # so every check below reads THIS parent section (its Source SHA equal
        # to the defer comment, posted before the first seal), never the first
        # Source SHA anywhere in the issue. A legacy per-parent tracker keeps
        # its body. No such section is a refusal naming what the tracker holds.
        # A section or seal counts only from a writer on the repository.
        if _dts.is_theme_tracker(str(deferred.get("title") or ""), deferred_body):
            try:
                _theme_section = _theme_parent_section(
                    deferred, parent_pr=parent_pr, source_sha=(defer_comment_source_sha or ""),
                    tracker=int(target), repo_full=repo_full,
                )
            except ValueError as exc:
                if _gbr.READ_FAILURE in str(exc):  # no answer says nothing about the section
                    return False, f"could not read theme tracker #{target}, so the merge is refused for now. {exc}"
                return False, (
                    f"Agent Review for head {head_sha[:8]} has {severity_label} and a [{deferred_shape}] cross-link to "
                    f"theme tracker #{target} in {repo_full} which is {deferred_state}, but {exc}; post this parent "
                    "section with codex_own_pr.deferral_theme_tracker before merging (theme-medium-trackers)"
                )
            deferred_body = _theme_section.body
        issue_source_sha = _parse_source_sha(deferred_body)
        comment_source_sha = (defer_comment_source_sha or "").lower()
        issue_sha_render = issue_source_sha or "MISSING"
        comment_sha_render = comment_source_sha or "MISSING"
        if not comment_source_sha or not issue_source_sha or not (
            issue_source_sha.startswith(comment_source_sha)
            or comment_source_sha.startswith(issue_source_sha)
        ):
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link to deferred-medium issue "
                f"#{target} which is {deferred_state}, but its body Source SHA "
                f"[{issue_sha_render}] does not match the parent "
                f"defer comment Source SHA [{comment_sha_render}] "
                "— cannot prove the issue corresponds to the CURRENT deferred "
                "findings; refusing to merge the parent "
                "(hstack#1104 HIGH-2)"
            )
        # The issue must RECORD the findings, not merely carry matching
        # metadata. A1b requires each deferred finding citation and description
        # in the body; a matching Source SHA + owner on an otherwise empty issue
        # gives a follow-up PR nothing to fix, so the deferred findings would
        # stay unaddressed while the parent merges (hstack#1428). Empty lists
        # (the ultramerge caller default) skip these checks.
        # Parse the issue into bounded finding records before comparing it with
        # the review. Substring counts are unsafe even after whitespace
        # normalization: ``[foo.py:10] alpha`` is a prefix of
        # ``[foo.py:10] alpha extended``, so repeating only the longer record
        # could falsely discharge both findings. Counter subtraction gives an
        # exact multiset comparison while preserving duplicate co-located
        # findings (hstack#1428 round-6 HIGH).
        required_citations = [c for c in (required_finding_citations or []) if c]
        observed_citations = _extract_finding_citations(deferred_body)
        missing_citations = sorted(
            (Counter(required_citations) - Counter(observed_citations)).elements()
        )
        if missing_citations:
            missing_render = ", ".join(missing_citations)
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link to deferred-medium issue "
                f"#{target} which is {deferred_state}, but its body is missing "
                f"the deferred finding citation(s) [{missing_render}] that the "
                "A1b protocol requires verbatim (each deferred finding as "
                "file:line) — a metadata-only tracking issue gives a follow-up PR "
                "no findings to fix, so the deferred findings would stay "
                "unaddressed; refusing to merge the parent. Add each deferred "
                "finding file:line to the tracking issue body (hstack#1428)"
            )
        # A citation alone does not identify what a follow-up PR must change.
        # Require the exact normalized record beside every citation as well.
        # ``_extract_finding_records`` owns record boundaries and whitespace
        # normalization for BOTH sides, so descriptions that merely prefix one
        # another remain distinct Counter keys.
        required_records = [
            (citation, " ".join(description.split()))
            for citation, description in (required_finding_records or [])
            if citation and description.strip()
        ]
        observed_records = _extract_finding_records(deferred_body)
        missing_record_counts = Counter(required_records) - Counter(observed_records)
        missing_records = sorted(
            f"{citation} {description}"
            for citation, description in missing_record_counts.elements()
        )
        if missing_records:
            missing_render = "; ".join(missing_records)
            return False, (
                f"Agent Review for head {head_sha[:8]} has {severity_label} "
                f"and a [{deferred_shape}] cross-link to deferred-medium issue "
                f"#{target} which is {deferred_state}, but its body is missing "
                f"the deferred finding record(s) [{missing_render}] — repeated "
                "file:line tokens without the corresponding finding text give "
                "a follow-up PR no defect description to implement; refusing to "
                "merge the parent. Copy each deferred finding citation and "
                "description into the tracking issue body (hstack#1428)"
            )
        if deferred_state == "OPEN":
            # Issue-only contract (medium-defer decouple 2026-07-21): an OPEN
            # deferred-medium tracking issue whose body carries the finding
            # record(s) + a Source-SHA matching the current head is the WHOLE
            # artifact. There is no auto-fixer, so we do NOT require a scheduled
            # ``*/fix-issue-N-*`` branch or a live real-fix PR — the finding is
            # resolved by a normal follow-up PR at the discretion of the owner.
            return True, None
        # CLOSED is accepted ONLY when the close is CURRENT for these findings.
        # A stale in-flight fixer PR (started for an EARLIER head) can close a
        # tracking issue that was just refreshed for the CURRENT head; reading
        # CLOSED naively would merge the parent before the re-triggered fix for
        # the current findings lands. Require a MERGED PR whose createdAt is at
        # or after the parent defer comment created_at (the closing fix was
        # opened for THIS deferral, not an earlier one, and not a non-PR/manual
        # close). When the close cannot be PROVEN current, FAIL.
        # The closing PRs come through GraphQL: a gh older than the --json field rejects it (hstack#6193).
        closing_prs, closing_error = _closing_pr_refs(repo_full, target)
        if closing_error:
            return False, closing_error
        close_is_current, close_error = _closed_by_current_merged_pr(
            target=target,
            head_sha=head_sha,
            severity_label=severity_label,
            deferred_shape=deferred_shape,
            repo_full=repo_full,
            closing_prs=closing_prs,
            defer_comment_created_at=defer_comment_created_at,
        )
        if not close_is_current:
            return False, close_error
        return True, None
    # Legacy PR form.
    deferred_is_draft = bool(deferred.get("isDraft"))
    deferred_base_ref = str(deferred.get("baseRefName") or "").strip()
    if deferred_state not in {"OPEN", "MERGED"}:
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a '{deferred_shape}' cross-link, but #{target} state is "
            f"{deferred_state or 'UNKNOWN'!r} (must be OPEN or MERGED at "
            "parent merge time per Rule 3 — CLOSED means the follow-up "
            "was abandoned)"
        )
    if deferred_state == "OPEN" and deferred_is_draft:
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a '{deferred_shape}' cross-link, but #{target} is still "
            "a draft (must be ready for review at parent merge time per Rule 3)"
        )
    if deferred_state == "OPEN" and deferred_base_ref != expected_deferral_base:
        return False, (
            f"Agent Review for head {head_sha[:8]} has {severity_label} "
            f"and a '{deferred_shape}' cross-link, but #{target} base is "
            f"{deferred_base_ref or 'UNKNOWN'!r} (must stay on durable base "
            f"{expected_deferral_base!r} per Rule 3, not the parent head "
            "branch or any temporary retarget)"
        )
    return True, None

def _has_label(pr: dict, wanted: str) -> bool:
    for label in pr.get("labels") or []:
        name = label.get("name") if isinstance(label, dict) else label
        if name == wanted:
            return True
    return False

def _has_ultramerge_label(pr: dict) -> bool:
    return _has_label(pr, "ultramerge")

def _has_hstack_sync_label(pr: dict) -> bool:
    # ``hstack-sync`` is an explicit operator (or hstack-sync tooling)
    # assertion that a PR is pure canonical propagation — accepted as
    # an ALTERNATIVE to the sync-title + manifest-files heuristic (either
    # one is enough) so an operator can mark a propagation PR whose title is
    # not the conventional ``chore: hstack sync`` shape. The branch (c)
    # preconditions below (redirect-only review, HIGH=MEDIUM=
    # DESIGN_CONFLICT=0, verified upstream issues) still gate the actual
    # exemption, so a mislabeled PR carrying real findings is never
    # waved through. Honors the ``HSTACK_SYNC_LABEL_DISABLED`` escape
    # hatch (legacy behavior: ignore the label, title-only detection).
    if os.environ.get("HSTACK_SYNC_LABEL_DISABLED") == "1":
        return False
    return _has_label(pr, "hstack-sync")


def _hstack_issue_body(number: int, pr_url: str) -> tuple[Optional[list[str]], Optional[str]]:
    # Returns the ENTRY BLOCKS of the issue (hstack#4841): its body, plus every
    # marker-led block of its comments, where a per-release canonical-findings
    # issue keeps one consumer section per comment. ``_rei.issue_entry_blocks``
    # is the one splitter, shared with the filer.
    cache_key = (number, pr_url)
    cached = _hstack_issue_body_cache.get(cache_key)
    if cached is not None:
        return cached
    verify_env = os.environ.copy()
    verify_token = verify_env.get("HSTACK_REVIEW_VERIFY_TOKEN", "").strip()
    if verify_token:
        # Cross-org consumers may need one token to merge their repo and a
        # different read-only token to inspect private hstack issues. Keep the
        # override scoped to this subprocess so consumer gh calls still use the
        # active merge token.
        verify_env["GH_TOKEN"] = verify_token
    # A GitHub slowdown timed this 30 s read out once (2026-12-17 ~23:58 Paris) and stopped a consumer sync; the same
    # read took 2.6 s ten minutes later. It is retried a bounded number of times with backoff, then fails loud naming
    # the call, by the helper every gh reader shares.
    issue_view_argv = [
        "gh",
        "issue",
        "view",
        str(number),
        "--repo",
        HSTACK_REPO,
        "--json",
        "number,body,comments",
    ]
    result = _gbr.bounded_read(
        issue_view_argv,
        f"gh issue view {HSTACK_REPO}#{number}",
        env=verify_env,
        # The quota of the account that made the read, never that of the merge account (hstack#6676 review).
        probe=lambda: _ghb.graphql_bucket(
            lambda argv: subprocess.run(
                argv, check=False, capture_output=True, text=True, timeout=30, env=verify_env
            )
        ),
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip() or "no stderr"
        reader_note = "" if verify_token else (
            ". HSTACK_REVIEW_VERIFY_TOKEN is not set, so the merge account made this read; when that account cannot "
            f"read {HSTACK_REPO}, set it to a token that can, or merge a sync PR through "
            "scripts/pr-finish-sync-redirect-merge.sh, which resolves one"
        )
        error = (
            f"failed to verify hstack#{number} for {pr_url or '<unknown PR URL>'} "
            f"in {HSTACK_REPO}: {stderr}{reader_note}"
        )
        _hstack_issue_body_cache[cache_key] = (None, error)
        return None, error
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        error = (
            f"failed to parse gh issue view output for hstack#{number} "
            f"for {pr_url or '<unknown PR URL>'} in {HSTACK_REPO}"
        )
        _hstack_issue_body_cache[cache_key] = (None, error)
        return None, error
    if payload.get("number") != number:
        error = (
            f"gh issue view returned hstack#{payload.get('number')} while verifying "
            f"hstack#{number} for {pr_url or '<unknown PR URL>'} in {HSTACK_REPO}"
        )
        _hstack_issue_body_cache[cache_key] = (None, error)
        return None, error
    body = str(payload.get("body") or "")
    # ``gh issue view --json comments`` always answers the key; an absent key
    # is a payload that asked for none (the fakes of older tests), read as no
    # comment. A PRESENT key of the wrong shape is refused, never read as none.
    comments = payload.get("comments", [])
    comment_bodies = _rei.comment_bodies_or_none(comments)
    if comment_bodies is None:
        error = (
            f"gh issue view returned an unreadable comments list for hstack#{number} "
            f"while verifying {pr_url or '<unknown PR URL>'} in {HSTACK_REPO}: "
            f"expected a list of objects with a string body, observed {comments!r}"
        )
        _hstack_issue_body_cache[cache_key] = (None, error)
        return None, error
    blocks = _rei.issue_entry_blocks(body, comment_bodies)
    _hstack_issue_body_cache[cache_key] = (blocks, None)
    return blocks, None


def _verify_hstack_sync_redirect_issues(
    issue_numbers: set[int],
    pr_url: str,
    redirect_entries: list[_rei.RedirectEntry],
) -> tuple[int, list[str]]:
    matched_entries: dict[int, int] = {}
    issue_errors: list[str] = []
    unread: list[str] = []
    for number in sorted(issue_numbers):
        blocks, issue_error = _hstack_issue_body(number, pr_url)
        if issue_error or blocks is None:
            unread.append(f"hstack#{number}")
            issue_errors.append(issue_error or (
                f"failed to verify hstack#{number} for {pr_url or '<unknown PR URL>'} "
                f"in {HSTACK_REPO}: empty issue body payload"
            ))
            continue
        # The SAME matcher the filer uses (hstack#1616), over the SAME entry
        # blocks (hstack#4841): EVERY entry is matched to a block of its own,
        # one cited release issue carrying them all.
        for index in _rei.match_entries_to_blocks(
            blocks, pr_url, redirect_entries, set(matched_entries)
        ):
            matched_entries[index] = number

    # An issue that could not be read may hold the entry: "no match" is said only when every cited one was read.
    finding = (
        f"{', '.join(unread)} could not be read, so nothing verifies" if unread else "no cited hstack issue matches"
    )
    for index, entry in enumerate(redirect_entries):
        if index in matched_entries:
            continue
        # PER-ENTRY, never body-wide (hstack#1507 round 27): an entry with an empty or withheld title had no exact bytes
        # for the sizing to drop. redirect_entry_ingest records which entries lost theirs.
        lossy_note = (
            " NOTE: this verdict comment dropped the exact-bytes suggested-issue title channels for size, and THIS "
            "entry is one of those that lost one, so the title above is the LOSSY rendered cell (a literal | renders "
            "as &#124;). An issue filed from an earlier body that still carried the channel holds the reviewer exact "
            "title, which is why it may not match."
            if entry.title_from_lossy_cell
            else ""
        )
        issue_errors.append(
            f"{finding} current REDIRECT_TO_HSTACK entry "
            f"{entry.entry_index} for {pr_url or '<unknown PR URL>'} in {HSTACK_REPO}: "
            f"path={entry.path!r}, title={entry.title!r}.{lossy_note}"
        )

    return len(matched_entries), issue_errors

def _extract_section(body: str, header_re: re.Pattern[str]) -> str:
    # Pull a single ``### ...`` section from a review body. The block
    # starts at the matching header and ends at the next ``### `` header
    # or end-of-body. Callers compare literal section text because the
    # merge gate anchors to the exact findings set, not just the count.
    m_start = header_re.search(body)
    if not m_start:
        return ""
    tail = body[m_start.start():]
    m_next = re.search(r"\n### ", tail[1:])
    if m_next:
        return tail[:m_next.start() + 1]
    return tail

def _extract_medium_section(body: str) -> str:
    # hstack#651: dual-format. Canonical bodies have ``### MEDIUM (N)``
    # sections; QTP-style bodies have inline ``[MEDIUM]`` tags inside
    # the Findings list. For canonical, return the section block.
    # For QTP, return the concatenation of the structured MEDIUM lines.
    # A severity token in free-form description prose is not a finding tag.
    # That is enough for the same-SHA-MEDIUMs-equal comparison
    # in the deferral-anchor logic, which only needs to determine
    # whether two reviews list the SAME mediums.
    if _is_qtp_agent_review_body(body):
        return "\n".join(
            match.group(0).strip()
            for match in LOSEIT_INLINE_FINDING_RE.finditer(body)
            if match.group(1).upper().replace(" ", "_") == "MEDIUM"
        )
    return _dan.canonical_medium_section(body)

# The finding-record extraction (citation regex, severity denylist, record
# boundaries) lives in _own_pr_review_state_records.py, loaded above from
# beside this script: the deferral originals manifest reads a verdict with
# the SAME records this filing check validates (round 6 of #4704,
# hstack#1428, hstack#3375).
_FINDING_CITATION_RE = _vfr.FINDING_CITATION_RE
_SEVERITY_TOKEN_RE = _vfr.SEVERITY_TOKEN_RE
_extract_finding_citations = _vfr.extract_finding_citations
_extract_finding_records = _vfr.extract_finding_records

def _extract_redirect_signature(body: str) -> str:
    parts = [
        _extract_section(body, DESIGN_CONFLICT_HEADER_RE),
        _extract_section(body, HIGH_HEADER_RE),
        _extract_section(body, MEDIUM_HEADER_RE),
        _extract_section(body, REDIRECT_TO_HSTACK_HEADER_RE),
    ]
    return "\n".join(part for part in parts if part)

def _extract_ultramerge_deferral_signature(body: str) -> str:
    if _is_qtp_agent_review_body(body):
        return "\n".join(
            match.group(0).strip()
            for match in LOSEIT_INLINE_FINDING_RE.finditer(body)
            if match.group(1).upper().replace(" ", "_")
            in {"HIGH", "MEDIUM", "LOW"}
        )
    parts = [
        _extract_section(body, HIGH_HEADER_RE),
        _extract_section(body, MEDIUM_HEADER_RE),
        _extract_section(body, LOW_HEADER_RE),
    ]
    return "\n".join(part for part in parts if part)

head_sha = pr.get("headRefOid") or ""
changed_paths = _changed_paths(pr)
pr_title = str(pr.get("title") or "")
agent_review_hstack_sync_pr = bool(
    (
        SYNC_TITLE_RE.match(pr_title)
        and ".hstack.yaml" in changed_paths
        and ".hstack-rendered-hashes.json" in changed_paths
    )
    or _has_hstack_sync_label(pr)
)
# Rule 3 follow-ups must always target ``main`` so deleting the
# parent head branch cannot auto-close a deferred MEDIUM cleanup PR.
expected_deferral_base = "main"
same_sha_reviews = []
unbound_same_sha_review_comments = []
# Every exact-head verdict, bound to the authoritative attempt or not. Only the
# hstack#1798 established-findings rule below reads it.
every_same_sha_review = []
# hstack#651: iterate BOTH issue comments AND PR reviews so the
# verdict is found regardless of where the consumer workflow posted
# it. Canonical hstack workflows post to /issues/N/comments; QTP and
# any other consumer using ``gh pr review --comment`` post to
# /pulls/N/reviews. Same-SHA selection still uses
# (created_at, source_index) as the stable sort key.
_iter_sources = list(issue_comments) + list(pr_reviews)
_selected_authority_is_check_run = bool(
    agent_review_rollup_entry
    and agent_review_rollup_entry["typename"] == "CheckRun"
)
_selected_review_attempt_start = (
    agent_review_rollup_entry["started_at"]
    if _selected_authority_is_check_run
    else ""
)
# hstack#1392: the CI JOB id of the selected authoritative attempt. When both
# this and the job id embedded in a comment are known, comment-to-attempt
# binding is a deterministic job-id equality — it does NOT depend on which
# comments happen to exist at scan time, on whether older attempts overlap the
# selected one, or on which ATTEMPT of a re-run posted the comment (a re-run of
# the same run has a distinct job id).
_selected_review_attempt_job_id = (
    agent_review_rollup_entry["job_id"]
    if _selected_authority_is_check_run and agent_review_rollup_entry
    else ""
)
# The COARSER run-id fallback (hstack#1392 HIGH 1): used only when the comment
# carries no job id (e.g. the reviewer token lacked ``actions: read`` and could
# not resolve the job id, so it emitted a run-only link). Run-id binding pins the
# comment to the right RUN — it cannot distinguish attempts, but that is strictly
# better than the time-window when attempts overlap. The job-id tier always wins
# when both sides carry a job id.
_selected_review_attempt_run_id = (
    agent_review_rollup_entry["run_id"]
    if _selected_authority_is_check_run and agent_review_rollup_entry
    else ""
)
# hstack#2025: an exact-job rerun of a SIBLING job starts a new run attempt, and
# GitHub carries every job that already finished into it under a NEW job id
# WITHOUT executing it again. The carried row keeps the same name, started_at,
# completed_at and runner_name (measured on run 35992660962: attempt-1 job
# 107611868563 and attempt-2 job 107621676119 are one execution). The verdict
# comment names the job that actually RAN, so binding it to the carried id
# alone refuses a genuine verdict forever. The resolver walks the earlier
# attempts of the run back to the attempt that executed the selected job. A job
# that genuinely re-ran has new timestamps, matches nothing earlier, and still
# binds to its own id only. The same rule is mirrored in pr-merge-preflight.sh
# (resolve_carried_over_origin_job_id). None of this runs unless an exact-head
# comment job id already differs from the selected one.
# No apostrophes or backticks in this section - see the quote-balance warning
# above the hstack#593 block.
# The resolver lives in _deferral_anchor.py, which the merge janitor reads too.
resolve_carried_over_origin_job_id = _dan.resolve_carried_over_origin_job_id


def _carried_over_origin_note(selected_job_id, origin):
    """The refusal suffix naming what the hstack#2025 resolution found, if it ran."""
    if origin is None:
        return ""
    origin_job_id, diagnostic = origin
    if diagnostic:
        return (
            " Carried-over resolution was UNDECIDED, so only the selected job id "
            f"binds (hstack#2025): {diagnostic}."
        )
    if origin_job_id != selected_job_id:
        return (
            f" Job {selected_job_id} was carried over unchanged from job "
            f"{origin_job_id} of an earlier attempt, which also binds (hstack#2025)."
        )
    return f" Job {selected_job_id} executed in its own attempt; it was not carried over (hstack#2025)."


# (origin job id, diagnostic) of the selected attempt, resolved at most once and
# only when a comment job id differs from the selected one (hstack#2025).
_selected_review_origin = None
for source_index, comment in enumerate(_iter_sources):
    body = comment.get("body") or ""
    if not _is_agent_review_comment(comment, body):
        continue
    canonical_sha_m = SHA_RE.search(body)
    qtp_sha_m = LOSEIT_SHA_RE.search(body) if canonical_sha_m is None else None
    if canonical_sha_m is not None:
        review_matches_head = canonical_sha_m.group(1) == head_sha
    elif qtp_sha_m is not None:
        review_matches_head = _bounded_qtp_sha_matches(qtp_sha_m.group(1), head_sha)
    else:
        review_matches_head = False
    if not review_matches_head:
        continue
    created_at = comment.get("created_at") or comment.get("createdAt") or ""
    updated_at = comment.get("updated_at") or comment.get("updatedAt") or ""
    every_same_sha_review.append(
        (created_at, source_index, body, max(created_at, updated_at))
    )
    # hstack#1392 (HIGH): read the job/run id ONLY from the dedicated
    # ``**Run:**`` metadata line, never the whole body — a finding quoting a
    # different ``/actions/runs/<r>/job/<j>`` URL must not be mistaken for the
    # attempt id of this comment. When no ``**Run:**`` line exists (legacy comment
    # / GITHUB_RUN_ID unset locally) both ids stay empty and the publication
    # window governs, exactly as before.
    _run_meta_m = _RUN_METADATA_LINE_RE.search(body)
    _run_meta_line = _run_meta_m.group(1) if _run_meta_m else ""
    _comment_job_m = _ACTIONS_JOB_ID_RE.search(_run_meta_line)
    _comment_job_id = _comment_job_m.group(1) if _comment_job_m else ""
    _comment_run_m = _ACTIONS_RUN_ID_RE.search(_run_meta_line)
    _comment_run_id = _comment_run_m.group(1) if _comment_run_m else ""
    # Bind this same-SHA comment to the authoritative attempt, tiered by how
    # precisely the two sides can be matched (hstack#1392):
    #   1. JOB id (both sides carry one) — per-attempt-unique, so a re-run
    #      comment carries the newer job id and supersedes while the prior
    #      attempt OLD job id never authenticates the newer attempt (even
    #      though they share a run id). Single-valued regardless of scan timing.
    #   2. RUN id (fallback, when a job id is absent on either side) — pins the
    #      comment to the right run when the job id could not be resolved; it
    #      cannot distinguish attempts, but beats failing closed on overlap.
    #   3. publication-window proof (a legacy comment / status-only authority
    #      exposing neither id) — fails closed on ANY attempt overlap.
    if _selected_review_attempt_job_id and _comment_job_id:
        _comment_bound = _comment_job_id == _selected_review_attempt_job_id
        if not _comment_bound:
            # hstack#2025: the selected job may be a carried-over copy of an
            # earlier attempt; the comment then names that originating job.
            if _selected_review_origin is None:
                _selected_review_origin = resolve_carried_over_origin_job_id(
                    repo_full, _selected_review_attempt_job_id
                )
            _comment_bound = _comment_job_id == _selected_review_origin[0]
    elif (
        _selected_review_attempt_run_id
        and _comment_run_id
        and _comment_run_id != _selected_review_attempt_run_id
    ):
        # The comment explicitly cites a DIFFERENT run than the selected attempt.
        # Reject it regardless of job-id precision — a wrong-run comment is never
        # the selected attempt verdict, and it must not fall through to the
        # timing-only window proof, which would bind it by publication accident.
        _comment_bound = False
    elif (
        not _selected_review_attempt_job_id
        and _selected_review_attempt_run_id
        and _comment_run_id
    ):
        # Run ids MATCH and the selected attempt exposes no job id (a status-only
        # authority / a CheckRun whose detailsUrl carries only the run segment):
        # run-id binding is the finest proof available. When the selected attempt
        # IS job-precise, a run-only same-run comment instead degrades to the
        # publication-window proof below — ``GITHUB_RUN_ID`` is reused across
        # reruns, so a shared run id cannot authenticate one attempt over another,
        # and the window proof fails closed on any attempt overlap (hstack#1392
        # HIGH 1).
        _comment_bound = _comment_run_id == _selected_review_attempt_run_id
    elif _selected_review_comment_window_required:
        _comment_bound = _selected_review_comment_window_proven and not (
            _selected_authority_is_check_run
            and (
                not _selected_review_attempt_start
                or not created_at
                # GitHub exposes second-precision timestamps. Equality is
                # ambiguous: a stale attempt may have published earlier
                # within the same second the selected attempt started.
                or created_at <= _selected_review_attempt_start
            )
        )
    else:
        _comment_bound = True
    if not _comment_bound:
        # Record the observed id (hstack#1392 MEDIUM) so the refusal below can
        # name the id mismatch, not just report generic "overlap".
        _observed_comment_id = _comment_job_id or (
            f"run:{_comment_run_id}" if _comment_run_id else "none"
        )
        unbound_same_sha_review_comments.append(
            (created_at, source_index, _observed_comment_id)
        )
        continue
    # ``effective_at`` is the comments last-modified timestamp: the
    # later of ``created_at`` and ``updated_at``. GitHub guarantees
    # ``updated_at >= created_at``, but we ``max()`` defensively in
    # case a fixture provides only one of the two.
    effective_at = max(created_at, updated_at)
    # The LATEST same-SHA review selection sorts by ``created_at`` —
    # i.e. WHICH WORKFLOW RUN posted the comment first vs second —
    # never by ``updated_at``.
    #
    # Why ``created_at`` is the correct primary key (hstack#430,
    # reverting the choice introduced in hstack#392): the Agent Review
    # workflow either (a) posts a fresh comment per run — in which case
    # multiple same-SHA reviews ordered by creation time map exactly
    # onto run-order, OR (b) edits its previous comment in place — in
    # which case there is only ONE same-SHA review and any sort key
    # works. Sorting by ``updated_at`` reopens a real failure mode the
    # workflow never intends: an OLDER same-SHA review whose body was
    # later edited (typo fix, manual annotation, etc.) outranks the
    # NEWER review run that already replaced it. QTP #1758 review
    # surfaced this as a HIGH against v0.10.16.
    #
    # When two same-SHA comments share an identical ``created_at``
    # second, the secondary key uses ``source_index`` (gh API position
    # for the comment, which gh returns in created_at order) — NOT
    # ``updated_at``. ``source_index`` reflects POSTING
    # order even at second granularity and cannot be moved by an edit.
    # ``updated_at`` as the tiebreaker reopens the same failure mode
    # at second-granularity (an older comment edited later wins the
    # secondary sort against a same-second newer comment) — see
    # hstack#432 round-2 review.
    same_sha_reviews.append((created_at, source_index, body, effective_at))

# Pick the LATEST by creation time, with ``source_index`` (gh API
# position) as a stable tiebreaker for same-second comments. Both
# keys are immutable to edits.
same_sha_reviews.sort(key=lambda r: (r[0], r[1]))
matching_review_body = None
matching_review_effective_at = None
matching_review_ref = ""
matching_review_unedited = False


def _verdict_row_at(source_index: int):
    """The (row, surface) pair at a position in ``issue_comments + pr_reviews``.

    One place that maps the concatenated index back to a row, so the identity
    the boundary is told about and the edit proof the discharge rests on are
    read off the SAME row rather than two hand-written index arithmetics.
    """
    if source_index < len(issue_comments):
        return issue_comments[source_index], "issue_comment"
    return pr_reviews[source_index - len(issue_comments)], "review"


def _verdict_row_ref(source_index: int) -> str:
    """The IMMUTABLE API identity of the authoritative verdict row.

    ``source_index`` is a position in ``issue_comments + pr_reviews``, which one
    comment appearing or disappearing would shift, so it cannot name the row to
    another process. The final merge boundary has to re-find THIS row in a
    freshly fetched snapshot in order to notice an edit under the signature, and
    it must not re-SELECT one of its own: this is the only place that can apply
    the job/run attempt binding, and a later unbound duplicate of the original
    text would otherwise be picked and mask the edit (agent-review HIGH on
    hstack#1748). So the row is named by its API id.

    An empty result means no usable identity, which the final boundary treats as
    a refusal rather than as permission to re-select.
    """
    row, kind = _verdict_row_at(source_index)
    identity = row.get("id") if isinstance(row, dict) else None
    if isinstance(identity, bool) or not isinstance(identity, (int, str)):
        return ""
    return kind + ":" + str(identity) if str(identity) else ""


if same_sha_reviews:
    (
        _matching_review_created_at,
        _matching_review_source_index,
        matching_review_body,
        matching_review_effective_at,
    ) = same_sha_reviews[-1]
    matching_review_ref = _verdict_row_ref(_matching_review_source_index)
    matching_review_unedited = _verdict_is_unedited(
        _verdict_row_at(_matching_review_source_index)[0]
    )


def _verdict_blocking_counts(body):
    """(HIGH, MEDIUM, DESIGN_CONFLICT) of a verdict body, or None.

    None means the body establishes nothing this rule may act on: an
    INFRASTRUCTURE verdict, or a canonical body missing its HIGH or MEDIUM
    header. Same two formats and same header regexes as the full parse below.
    """
    if INFRASTRUCTURE_TITLE_RE.match(body):
        return None
    if _is_qtp_agent_review_body(body):
        tags = [
            match.group(1).upper().replace(" ", "_")
            for match in LOSEIT_INLINE_FINDING_RE.finditer(body)
        ]
        return tags.count("HIGH"), tags.count("MEDIUM"), tags.count("DESIGN_CONFLICT")
    high_m = HIGH_HEADER_RE.search(body)
    medium_m = MEDIUM_HEADER_RE.search(body)
    if high_m is None or medium_m is None:
        return None
    dc_m = DESIGN_CONFLICT_HEADER_RE.search(body)
    return int(high_m.group(1)), int(medium_m.group(1)), int(dc_m.group(1)) if dc_m else 0


def _latest_finding_verdict(reviews):
    """The newest exact-head verdict that established a blocking finding."""
    established = [
        review for review in reviews
        if any((_verdict_blocking_counts(review[2]) or (0, 0, 0)))
    ]
    return max(established, key=lambda r: (r[0], r[1])) if established else None


# hstack#1798: a later same-head PASS does not erase findings an earlier review
# of the SAME head established. Re-reviewing an unchanged head is a retry, not a
# second opinion that outvotes the first (QuantTradingPoule#8398: automatic
# review FAIL with MEDIUM=1, then a same-head manual PASS). Latest-wins let that
# PASS merge the head with no discharge at all, and never consulted the valid
# deferral that answered the MEDIUM. So when the bound verdict is a clean PASS
# and any exact-head verdict, bound or not, carries HIGH, MEDIUM or
# DESIGN_CONFLICT, the newest such verdict governs instead: its findings need
# the discharge they always needed (a fix push, a validated MEDIUM deferral,
# ultramerge, or a signed DESIGN_CONFLICT decision).
# The newest SURVIVING one: each verdict is judged against the PASS, so a finding
# on body B never hides an earlier one on the very body the PASS re-read (#6126).
#
# Except when the PR BODY changed: the reviewer reads the body too, so a clean
# re-review whose ``**Body SHA256:**`` differs from that of the finding verdict judged
# different input and replaces those findings (QuantTradingPoule#24668: a
# MEDIUM fixed in the body, the job rerun on the same head, PASS). Whether the
# findings survive is ``_vfr.same_head_findings_survive``, the ONE function the
# classifier (``_own_pr_review_state_locate``) calls too, so the two never
# disagree about which same-head verdict counts.
#
# Why reading an UNBOUND verdict is safe here: attempt binding exists so that a
# stale comment cannot AUTHENTICATE a verdict (hstack#1392/#1395). This rule
# only ever replaces a clean PASS with a verdict carrying findings, so it can add
# refusals and never removes one. The deferral anchor pools below are widened to
# every exact-head verdict for the same reason: an edit of any copy of the
# governing findings keeps the strict anchor. A later FAIL still supersedes an
# earlier FAIL exactly as before; an INFRASTRUCTURE verdict establishes nothing.
_established_verdict = None
if (
    matching_review_body is not None
    and _verdict_blocking_counts(matching_review_body) == (0, 0, 0)
):
    _clean_key = (_matching_review_created_at, _matching_review_source_index)
    _established_verdict = _latest_finding_verdict([
        review for review in every_same_sha_review
        if _vfr.same_head_findings_survive(
            matching_review_body, _clean_key, review[2], (review[0], review[1])
        )
    ])
if _established_verdict is not None:
    print(
        "NOTE (hstack#1798): the newest Agent Review bound to the authoritative "
        f"attempt on head {head_sha[:8]} is a clean PASS, but an earlier review of "
        f"this SAME head (posted {_established_verdict[0]}) established findings "
        "and the PR body it judged is unchanged; a same-head re-review does not "
        "erase them, so that verdict governs.",
        file=sys.stderr,
    )
    (
        _matching_review_created_at,
        _matching_review_source_index,
        matching_review_body,
        matching_review_effective_at,
    ) = _established_verdict
    matching_review_ref = _verdict_row_ref(_matching_review_source_index)
    matching_review_unedited = _verdict_is_unedited(
        _verdict_row_at(_matching_review_source_index)[0]
    )
    same_sha_reviews = sorted(every_same_sha_review, key=lambda r: (r[0], r[1]))

# A successful check/status pair is not a substitute for the finding-aware
# review body. If exact-head comments exist but cannot be bound to the selected
# attempt (for example because an older CheckRun overlaps a newer manual
# SUCCESS), fail closed instead of treating the filtered-out body as though it
# contained zero HIGH/MEDIUM/DESIGN_CONFLICT findings (hstack#1395).
if unbound_same_sha_review_comments and matching_review_body is None:
    _observed_ids = ", ".join(
        sorted({str(entry[2]) for entry in unbound_same_sha_review_comments})
    ) or "none"
    _expected_id = (
        _selected_review_attempt_job_id
        or (
            f"run:{_selected_review_attempt_run_id}"
            if _selected_review_attempt_run_id
            else "unknown (status-only authority)"
        )
    )
    errors.append(
        "exact-head Agent Review comment(s) exist, but none can be bound to "
        "the authoritative review attempt; refusing to bypass the finding-aware "
        f"gate. Expected CI job id {_expected_id}; observed on the exact-head "
        f"comment(s): {_observed_ids}. A differing id is a wrong-attempt/"
        "wrong-run mismatch; an observed id of 'none' is a legacy/status-only "
        "comment whose publication window could not be proven (attempt overlap)."
        + _carried_over_origin_note(_selected_review_attempt_job_id, _selected_review_origin)
    )

# Anchor the deferral check to the LATEST ``effective_at`` across
# ALL same-SHA reviews whose MEDIUM section matches the LATEST review
# body. Rationale (hstack#481, tightening hstack#461):
#
# A deferral cross-link is only valid if it was posted AFTER the
# MEDIUM section of every matching review was observable. We CANNOT prove
# an older same-SHA review carried this MEDIUM section at creation
# time — an in-place edit could have introduced it after the fact.
#
# Attack scenario the prior policy admitted:
#   1. Review A created at 10:00 with MEDIUM set X.
#   2. Deferral posted at 10:30 citing set X.
#   3. Set X gets fixed; review A is now stale.
#   4. New review B at 11:00 surfaces NEW MEDIUM set Y.
#   5. Review A is EDITED at 12:00 to surface set Y verbatim.
#   6. Old policy (anchor at A.created_at = 10:00) accepted the 10:30
#      deferral even though it predates the findings.
#
# New policy: anchor = ``max(effective_at)`` across all matching
# reviews. The latest in-place edit on ANY matching review pushes the
# anchor forward; a post-deferral edit invalidates the deferral and
# the operator must repost. This trades the hstack#461 false-positive
# (a cosmetic typo-fix edit on an older same-section review now
# requires a fresh deferral comment) for closing the much worse
# false-negative the issue describes — letting a stale deferral
# satisfy MEDIUMs it never covered.
#
# The hstack#461 contract is preserved for the legitimate case it
# was designed for (no edits at all on the older review): when no
# matching review has been edited, ``effective_at == created_at`` and
# the anchor lands on the creation time of the older review, so the
# deferral that already covered the latest findings still satisfies
# the gate.
deferral_anchor_effective_at = matching_review_effective_at
# When the anchor is based on an EDIT (findings could have changed AT that
# second), the defer must be STRICTLY after it: at second precision a defer
# sharing that same second as the edit cannot be proven to post-date the
# revised findings, so it fails closed (hstack#1428 round-5 HIGH-1). The
# unedited case keeps the inclusive ``>=`` so a legitimate same-second defer on
# the ORIGINAL review is accepted.
deferral_anchor_requires_strict = False
if matching_review_body is not None:
    latest_medium_section = _extract_medium_section(matching_review_body)
    matching_records = [
        (_created_at, _effective_at)
        for _created_at, _source_index, body, _effective_at in same_sha_reviews
        if _extract_medium_section(body) == latest_medium_section
    ]
    if matching_records:
        # Anchor split, restoring the hstack#461 carve-out for
        # unedited duplicate reruns (regressed in v0.10.32 by #481,
        # surfaced as QTP #1825):
        #
        # When ANY matching review has been edited in place
        # (``effective_at > created_at``), tighten the anchor to
        # ``max(effective_at)`` so a stale deferral cannot satisfy
        # MEDIUMs introduced by a post-deferral edit (the #481
        # attack scenario).
        #
        # When NO matching review has been edited (every record has
        # ``effective_at == created_at``), the v0.10.32 implementation
        # used ``max(created_at)``. That broke pure duplicate-rerun
        # scenarios — agent-review reruns and daemon flake retries
        # land N identical reviews at different ``created_at`` with
        # no new information. Anchoring at the LAST rerun rejected
        # any deferral posted between the first and last rerun even
        # though no findings changed. The hstack#461 contract was
        # ``min(created_at)`` for exactly this case; restore it when
        # nothing has been edited.
        deferral_anchor_effective_at, deferral_anchor_requires_strict = _dan.medium_anchor(matching_records)

ultramerge_deferral_anchor_effective_at = matching_review_effective_at
# Same strict-on-edit rule as the MEDIUM anchor (hstack#1428 round-5 HIGH-1),
# and MORE important here: the ultramerge caller passes NO citation list, so
# there is no finding-content backstop — the anchor is the only guard that a
# same-second-as-edit HIGH defer does not waive post-edit findings.
ultramerge_deferral_anchor_requires_strict = False
if matching_review_body is not None:
    latest_ultramerge_signature = _extract_ultramerge_deferral_signature(
        matching_review_body
    )
    matching_records = [
        (_created_at, _effective_at)
        for _created_at, _source_index, body, _effective_at in same_sha_reviews
        if _extract_ultramerge_deferral_signature(body) == latest_ultramerge_signature
    ]
    if matching_records:
        any_edited = any(_e > _c for _c, _e in matching_records)
        if any_edited:
            ultramerge_deferral_anchor_effective_at = max(
                _e for _c, _e in matching_records
            )
            ultramerge_deferral_anchor_requires_strict = True
        else:
            ultramerge_deferral_anchor_effective_at = min(
                _c for _c, _e in matching_records
            )

redirect_anchor_effective_at = matching_review_effective_at
current_redirect_entries: list[_rei.RedirectEntry] = []
current_redirect_expected_n = 0
# The verbatim marker line when the review body admits it dropped redirect
# entries for size, else the empty string. See redirect_entry_ingest.ENTRIES_OMITTED_RE.
current_redirect_entries_omitted = ""
# Bound here so the result block below can read them on EVERY path: a PR
# with no matching review verdict never enters the block that computes
# them, and an unbound name there is a crash instead of a verdict.
design_conflict_discharge_token = ""
# hstack#1748 round 5: this gate no longer DECIDES the discharge, because it
# cannot decide it honestly. The token is a digest of the verdict THIS code
# selects, so it does not exist until this code has run -- which is why the
# earlier shape had the verifier dump its verified statements to a file and
# searched that file for the token afterwards. A same-UID watcher could write
# the token into that file, so the decision rested on an unauthenticated
# artefact. Instead the conflict is reported as blocking and the token it would
# take to clear it is PUBLISHED; the caller then re-runs the same authenticated
# verify with --require-statement-token, and the verifier exit status -- over
# statement bytes it authenticated itself -- is the decision.
design_conflict_discharge_pending = False
design_conflict_error_index = None
# The agent-review CHECK rows a pending DESIGN_CONFLICT discharge also answers.
# A DESIGN_CONFLICT verdict renders the review check COMPLETED/FAILURE, so a
# discharge that removed only the finding-level blocker left the check error
# standing and the signed PR still unmergeable (agent-review HIGH on
# hstack#1748 round 28). Every sibling answer to a failed review -- ultramerge,
# hstack-sync redirect, medium-only deferral -- clears the check at both sites.
# This one cannot clear it HERE: the discharge is decided by the caller, which
# alone holds the verifier exit status. So the gate records WHICH check errors
# the discharge would answer, and the caller removes them together with the
# finding-level blocker only after the signature naming the verdict verifies.
#
# Why this is safe: HIGH and MEDIUM each still raise their own finding-level
# error, which the discharge never touches, so dropping the check row can only
# unblock a verdict whose sole blocking finding is the discharged conflict.
# Only COMPLETED/FAILURE is covered: CANCELLED, TIMED_OUT, STALE, SKIPPED or a
# running review never established findings on this head, so no signature
# about a verdict can speak for it.
design_conflict_check_error_indices: list[int] = []


def _record_if_discharge_answers_check(name: str, status: str, conclusion: str) -> None:
    if (
        design_conflict_error_index is not None
        and name.strip().lower() in (_AGENT_REVIEW_CHECK_NAMES | _MANUAL_AGENT_REVIEW_CHECK_NAMES)
        and status == "COMPLETED"
        and conclusion == "FAILURE"
    ):
        design_conflict_check_error_indices.append(len(errors))
# The body-wide "channels were dropped" flag used to live here and be handed to
# every consumer of it. It is gone (hstack#1507 round 27): whether a title is a
# lossy recovery is a PER-ENTRY fact, redirect_entry_ingest records it on each
# entry from the producer markers, and a body-wide flag can only be true of the
# body while false of the entry a message attaches it to.
if matching_review_body is not None:
    current_redirect_entries_omitted = _rei.entries_omitted_marker(matching_review_body)
    redirect_to_hstack_m = REDIRECT_TO_HSTACK_HEADER_RE.search(matching_review_body)
    current_redirect_expected_n = (
        int(redirect_to_hstack_m.group(1)) if redirect_to_hstack_m else 0
    )
    if current_redirect_expected_n > 0:
        current_redirect_entries = _rei.parse_redirect_entries(
            matching_review_body, f"the Agent Review verdict comment for head {head_sha}"
        )
    latest_redirect_signature = _extract_redirect_signature(matching_review_body)
    matching_records = [
        (_created_at, _effective_at)
        for _created_at, _source_index, body, _effective_at in same_sha_reviews
        if _extract_redirect_signature(body) == latest_redirect_signature
    ]
    if matching_records:
        any_edited = any(_e > _c for _c, _e in matching_records)
        if any_edited:
            redirect_anchor_effective_at = max(_e for _c, _e in matching_records)
        else:
            redirect_anchor_effective_at = min(_c for _c, _e in matching_records)

for comment in issue_comments:
    body = comment.get("body") or ""
    first_line = body.splitlines()[0].strip() if body.splitlines() else ""
    created_at = comment.get("created_at") or comment.get("createdAt") or ""
    sha_m = SHA_RE.search(body)
    if (
        agent_review_hstack_sync_pr
        and redirect_anchor_effective_at is not None
        and current_redirect_expected_n > 0
        and (redirect_m := HSTACK_SYNC_REDIRECT_FIRST_LINE_RE.match(first_line))
        and sha_m is not None
        and sha_m.group(1) == head_sha
        and created_at >= redirect_anchor_effective_at
    ):
        issue_numbers = {
            int(ref.split("#", 1)[1])
            for ref in re.findall(r"hstack#\d+", redirect_m.group("refs"))
        }
        pr_url = str(pr.get("url") or "")
        issue_count, issue_errors = _verify_hstack_sync_redirect_issues(
            issue_numbers,
            pr_url,
            current_redirect_entries,
        )
        hstack_sync_redirect_candidates.append((created_at, issue_count, issue_errors))

if matching_review_body is not None and not INFRASTRUCTURE_TITLE_RE.match(
    matching_review_body
):
    # hstack#651: dual-format finding counts.
    # Canonical (hstack): per-severity section headers ``### HIGH (N)``
    # / ``### MEDIUM (N)`` / ``### DESIGN_CONFLICT (N)``.
    # QTP-style: inline bracketed tags ``[HIGH]`` / ``[MEDIUM]`` /
    # ``[DESIGN_CONFLICT]`` in the Findings bullet list, with no
    # per-severity sections.
    is_qtp_format = _is_qtp_agent_review_body(matching_review_body)
    parse_errors = []
    if is_qtp_format:
        qtp_verdicts = list(LOSEIT_VERDICT_RE.finditer(matching_review_body))
        if len(qtp_verdicts) != 1:
            parse_errors.append(
                "expected exactly one Verdict: **PASS|FAIL** field in QTP "
                f"publication, found {len(qtp_verdicts)}"
            )
        qtp_severities = [
            match.group(1).upper().replace(" ", "_")
            for match in LOSEIT_INLINE_FINDING_RE.finditer(matching_review_body)
        ]
        high_n = qtp_severities.count("HIGH")
        medium_n = qtp_severities.count("MEDIUM")
        low_n = qtp_severities.count("LOW")
        design_conflict_n = qtp_severities.count("DESIGN_CONFLICT")
        redirect_to_hstack_n = current_redirect_expected_n
        # QTP-format bodies do not emit ``### REDIRECT_TO_HSTACK`` —
        # leave that count to the canonical extractor (which finds
        # 0 on a QTP body). Continue to the gate logic below.
        redirect_to_hstack_m = None
        missing_headers = []
    else:
        header_matches = {
            "HIGH": list(HIGH_HEADER_RE.finditer(matching_review_body)),
            "MEDIUM": list(MEDIUM_HEADER_RE.finditer(matching_review_body)),
            "LOW": list(LOW_HEADER_RE.finditer(matching_review_body)),
            "DESIGN_CONFLICT": list(
                DESIGN_CONFLICT_HEADER_RE.finditer(matching_review_body)
            ),
            "REDIRECT_TO_HSTACK": list(
                REDIRECT_TO_HSTACK_HEADER_RE.finditer(matching_review_body)
            ),
        }
        duplicate_headers = [
            name for name, matches in header_matches.items() if len(matches) > 1
        ]
        if duplicate_headers:
            parse_errors.append(
                "duplicate severity header(s): " + ", ".join(duplicate_headers)
            )
        high_m = header_matches["HIGH"][0] if header_matches["HIGH"] else None
        medium_m = (
            header_matches["MEDIUM"][0] if header_matches["MEDIUM"] else None
        )
        low_m = header_matches["LOW"][0] if header_matches["LOW"] else None
        design_conflict_m = (
            header_matches["DESIGN_CONFLICT"][0]
            if header_matches["DESIGN_CONFLICT"]
            else None
        )
        redirect_to_hstack_m = (
            header_matches["REDIRECT_TO_HSTACK"][0]
            if header_matches["REDIRECT_TO_HSTACK"]
            else None
        )
        redirect_to_hstack_n = (
            int(redirect_to_hstack_m.group(1)) if redirect_to_hstack_m else 0
        )
        missing_headers = []
        if high_m is None:
            missing_headers.append("### HIGH (N)")
        if medium_m is None:
            missing_headers.append("### MEDIUM (N)")
        if (
            design_conflict_m is None
            and "DESIGN_CONFLICT" in matching_review_body
        ):
            missing_headers.append("### DESIGN_CONFLICT (N)")
        if not missing_headers and not parse_errors:
            high_n = int(high_m.group(1))
            medium_n = int(medium_m.group(1))
            low_n = int(low_m.group(1)) if low_m else 0
            design_conflict_n = (
                int(design_conflict_m.group(1)) if design_conflict_m else 0
            )

    if missing_headers or parse_errors:
        parse_details = list(parse_errors)
        if missing_headers:
            parse_details.append(f"missing {', '.join(missing_headers)} header(s)")
        errors.append(
            f"Agent Review for head {head_sha[:8]} is unparsable: "
            f"{'; '.join(parse_details)}; refusing to infer finding counts "
            "from an ambiguous severity layout"
        )
    else:
        # Both ``high_n`` / ``medium_n`` / ``design_conflict_n`` /
        # ``redirect_to_hstack_n`` are now set above in the dual-format
        # extraction block (canonical AND QTP paths).
        # An incomplete body cannot vouch for the entries it does not carry, so
        # NO candidate on it is clean and the refusal is stated once, loudly,
        # even when every entry that IS present matched an hstack issue.
        if agent_review_hstack_sync_pr and current_redirect_entries_omitted:
            errors.append(
                f"Agent Review for head {head_sha[:8]} on an HStack sync PR omitted "
                "REDIRECT_TO_HSTACK entries from its verdict comment for size "
                f"({current_redirect_entries_omitted}), so this gate cannot verify "
                "that every canonical candidate of that review was filed upstream: "
                f"the section header still reads {redirect_to_hstack_n} and the "
                f"comment carries {len(current_redirect_entries)}. Refusing the "
                "sync-redirect merge path. The ONLY way through this gate is a "
                "verdict comment that carries every entry: re-run Agent PR Review "
                "on a body that fits, which in practice means a smaller review -- "
                "split the change across PRs. Filing the omitted entries by hand "
                "does NOT clear this refusal: the gate verifies the entries the "
                "COMMENT carries, and it cannot vouch for entries no body it can "
                "read ever named, so it stays closed however many issues exist. "
                "Every omitted entry is written in full to that review runner log."
            )
        clean_redirect_candidates = [
            candidate
            for candidate in hstack_sync_redirect_candidates
            if candidate[1] >= redirect_to_hstack_n
            and not candidate[2]
            and not current_redirect_entries_omitted
        ]
        if (
            agent_review_hstack_sync_pr
            and clean_redirect_candidates
            and redirect_to_hstack_n > 0
            and high_n == 0
            and medium_n == 0
            and design_conflict_n == 0
        ):
            agent_review_hstack_sync_redirected = True
            # hstack#1507 round 20 MEDIUM. The degradation was surfaced ONLY when
            # a match failed, so the case that actually merges -- every cited
            # issue matched, on titles recovered from the lossy rendered cell --
            # disclosed nothing at all. A merge that SUCCEEDED on lossy titles is
            # exactly the case the inventory rule covers: if it can change what a
            # consumer files or matches, it has to be visible.
            # PER-ENTRY, not body-wide (hstack#1507 round 27 MEDIUM). This said
            # EVERY matched title came from the lossy cell, which is false for an
            # entry marked redirect-title-empty or redirect-title-withheld: those
            # never had exact bytes for the sizing to drop, and the filer stopped
            # saying otherwise a round ago while this copy kept the old wording.
            # The same message in two places, one corrected and its pair left
            # behind -- the half-guard shape, and a small instance of the
            # pairs-must-agree argument in hstack#1616.
            _lossy_entries = [
                str(entry.entry_index)
                for entry in current_redirect_entries
                if entry.title_from_lossy_cell
            ]
            if _lossy_entries:
                _exempt = len(current_redirect_entries) - len(_lossy_entries)
                _exemption = (
                    ""
                    if not _exempt
                    else (
                        f" The other {_exempt} carry no exact-bytes channel for "
                        "their own producer-stated reason, an empty reviewer "
                        "title or one the per-title bound withheld, so their "
                        "titles are NOT affected by the size drop."
                    )
                )
                print(
                    "WARNING: the Agent Review comment for this head dropped "
                    "exact-bytes suggested-issue title channels for size, so the "
                    f"REDIRECT_TO_HSTACK titles of {len(_lossy_entries)} of "
                    f"{len(current_redirect_entries)} entries (entry "
                    + ", ".join(_lossy_entries)
                    + ") came from the LOSSY rendered cell and are not "
                    "guaranteed to be what the reviewer wrote (a literal | "
                    "renders as &#124;). The sync-redirect merge path was "
                    f"cleared on those titles.{_exemption} The reviewer "
                    "originals are in the runner log of that review.",
                    file=sys.stderr,
                )

        if (
            not agent_review_hstack_sync_redirected
            and agent_review_hstack_sync_pr
            and redirect_to_hstack_n > 0
            and high_n == 0
            and medium_n == 0
            and design_conflict_n == 0
        ):
            if hstack_sync_redirect_candidates:
                _created_at, _issue_count, issue_errors = max(
                    hstack_sync_redirect_candidates,
                    key=lambda candidate: (candidate[1], candidate[0]),
                )
                errors.extend(issue_errors)
            else:
                errors.append(
                    f"Agent Review for head {head_sha[:8]} has REDIRECT_TO_HSTACK="
                    f"{redirect_to_hstack_n} on an HStack sync PR, but no current "
                    "'HStack sync Agent Review redirected to hstack#<N>' audit comment "
                    "after that review cites verified hstack issues for every redirect entry"
                )
        elif (
            not agent_review_hstack_sync_redirected
            and agent_review_hstack_sync_pr
            and hstack_sync_redirect_candidates
        ):
            _created_at, _issue_count, issue_errors = max(
                hstack_sync_redirect_candidates,
                key=lambda candidate: (candidate[1], candidate[0]),
            )
            errors.extend(issue_errors)

        if (
            high_n > 0
            and design_conflict_n == 0
            and _has_ultramerge_label(pr)
        ):
            if medium_n > 0 or low_n > 0:
                ultramerge_deferred_re = ULTRAMERGE_MIXED_DEFERRED_FIRST_LINE_RE
                ultramerge_deferred_shape = "findings deferred (ultramerge) to #<followup>"
            else:
                ultramerge_deferred_re = ULTRAMERGE_HIGH_DEFERRED_FIRST_LINE_RE
                ultramerge_deferred_shape = "HIGHs deferred (ultramerge) to #<followup>"
            ultramerge_deferral_target = None
            ultramerge_deferral_is_issue = False
            ultramerge_deferral_created_at = None
            ultramerge_deferral_body = ""
            for comment in issue_comments:
                body = comment.get("body") or ""
                first_line = body.splitlines()[0].strip() if body.splitlines() else ""
                created_at = comment.get("created_at") or comment.get("createdAt") or ""
                m = ultramerge_deferred_re.match(first_line)
                if (
                    m
                    and ultramerge_deferral_anchor_effective_at is not None
                    and (
                        created_at > ultramerge_deferral_anchor_effective_at
                        if ultramerge_deferral_anchor_requires_strict
                        else created_at >= ultramerge_deferral_anchor_effective_at
                    )
                    and head_sha in body
                    and (
                        ultramerge_deferral_created_at is None
                        or created_at > ultramerge_deferral_created_at
                    )
                ):
                    # Group 2 is the bare number; the named ``kind`` group
                    # is ``"issue "`` for the canonical A1b form, else None.
                    ultramerge_deferral_target = m.group(2)
                    ultramerge_deferral_is_issue = m.group("kind") is not None
                    ultramerge_deferral_created_at = created_at
                    # The defer comment ``**Source SHA:**`` + ``created_at``
                    # feed the CLOSED-issue close-currency check (HIGH-2).
                    ultramerge_deferral_body = body
            if ultramerge_deferral_target is None:
                errors.append(
                    f"Agent Review for head {head_sha[:8]} has HIGH={high_n} "
                    f"with the ultramerge label, but no '{ultramerge_deferred_shape}' "
                    "cross-link comment found for the current head SHA; per ultramerge "
                    "the HIGH findings must be deferred via Rule 3 before merging"
                )
            else:
                ok, verify_error = _verify_deferral_target(
                    target=ultramerge_deferral_target,
                    is_issue=ultramerge_deferral_is_issue,
                    repo_full=repo_full,
                    head_sha=head_sha,
                    severity_label=f"HIGH={high_n}",
                    deferred_shape=ultramerge_deferred_shape,
                    expected_deferral_base=expected_deferral_base,
                    defer_comment_source_sha=_parse_source_sha(ultramerge_deferral_body),
                    defer_comment_created_at=ultramerge_deferral_created_at or "",
                    # The ultramerge selection loop above keeps its own
                    # ``head_sha in body`` fence, and the legacy PR form is not
                    # required to carry a ``**Source SHA:**`` line at all, so
                    # demanding a Source-SHA head match here would newly REFUSE
                    # valid ultramerge deferrals. Out of scope for this change.
                    require_head_source_sha_match=False,
                    parent_pr=str(pr.get("number") or ""),
                )
                if ok:
                    agent_review_ultramerge_deferred = True
                elif verify_error is not None:
                    errors.append(verify_error)

        # A verified signature is necessary but NOT sufficient: it must be a
        # decision about THIS finding. The head binding stops a signature
        # moving to new code; it does not stop one discharging a conflict
        # raised, on the SAME code, after the operator signed --- recording the
        # operator as clearing something that did not exist when they looked.
        # That is the QTP #4927 shape (a true signature over a premise the
        # signer never saw), the class this whole subsystem exists to close.
        #
        # The FIRST attempt at this fence compared timestamps: find the comment
        # CARRYING a record and require it to post-date the findings anchor.
        # Agent review refuted it twice over, and both refutations are the same
        # refutation. A comment timestamp proves when the CARRIER was posted,
        # not when the signature was made, so re-posting a pre-finding record
        # after the verdict made it look fresh; and nothing re-established
        # freshness at the final boundary, so deleting the fresh record left an
        # older valid same-head record to carry the merge. Each round closed a
        # narrower window on a question that cannot be answered where it was
        # being asked: every freshness signal outside the signature is written
        # by the same actor the gate is defending against.
        #
        # So the verdict moves INSIDE the signed material. The statement must
        # carry a digest of the verdict text, which the signature commits to via
        # statement_sha256. "Fresh" then stops being a time comparison at all:
        # a signature either names this verdict or it does not, the answer is
        # identical at both boundaries, and a record can no longer be re-posted,
        # re-dated, or swapped for an older sibling into meaning something else.
        #
        # This needs no change to the signed payload FORMAT -- released in
        # v0.11.81, pinned by sha256 in this script and in the lose-it copy of it,
        # and executed on every guarded merge in both. The statement is already
        # signed; it was simply never required to say anything in particular.
        if design_conflict_n > 0 and matching_review_body is not None:
            design_conflict_discharge_token = _design_conflict_discharge_token(
                matching_review_ref, matching_review_body, matching_review_effective_at or ""
            )
            design_conflict_discharge_pending = bool(
                OPERATOR_SIGNOFF_VERIFIED
                and design_conflict_discharge_token
                and matching_review_ref
                and matching_review_unedited
            )
        if design_conflict_n > 0 and design_conflict_discharge_pending:
            # hstack#1750, operator decision 2026-08-25. Until now this block
            # was ABSOLUTE: hstack#1427 built the sign-off verifier but made it
            # additive-only, on the reasoning that a sign-off is prose and prose
            # is agent-forgeable (QTP #4871, #4927). That reasoning holds for
            # PROSE and is why nothing here reads a comment. What clears the
            # block is a VERIFIED SIGNATURE: an ed25519 record under the
            # hstack-operator-signoff namespace, over a payload bound to
            # (repo, PR, head SHA, complete claim-set digest), by a key enrolled
            # in .hstack/operator_allowed_signers read from the BASE ref. Any
            # push voids it, an edited claim voids it, and enrolling a rogue key
            # is a visible reviewed commit to the base branch.
            #
            # Residual, stated rather than hidden: at custody rung 0 the
            # enrolled key is unencrypted in ~/.ssh and an agent can sign with
            # it unattended, so today this is an AUDIT control, not a
            # tamper-proof one -- exactly what docs/operator_signoff.md says.
            # Moving to rung 2 (Secure Enclave + per-use Touch ID) needs no code
            # change here. Second residual: the payload binds the claim SET, not
            # a per-finding decision, so a signature authorizing anything on
            # this head clears the DESIGN_CONFLICT on this head too.
            #
            # Third residual, ACCEPTED by the operator (2026-09-23, DECIDED on
            # hstack#1748): the token is computable in advance by anyone who can
            # predict the API id, body and one-second publication instant of the
            # verdict row, so a signature can pre-date the verdict it names. The
            # exactly-one-token rule (``--require-statement-token``) stops one
            # signature enumerating a window, and the never-edited rule removes
            # the edit path. Closing the rest needs a signing timestamp or a
            # gate-issued challenge INSIDE the signed payload, which changes the
            # released v0.11.81 format lose-it pins. Kept unchanged on purpose;
            # see residual #5 in docs/operator_signoff.md.
            #
            # This is the BLOCKED wording on purpose. It stands unless the
            # caller finds a signature carrying the published token, in which
            # case the caller drops exactly this entry by its recorded index and
            # prints the discharge notice instead. Writing it this way round
            # means the operator-facing remedy is already composed for the case
            # that matters -- a sign-off that verifies but does not name the
            # verdict -- and the discharge can never be granted by anything
            # weaker than a live signature check.
            errors.append(
                f"Agent Review for head {head_sha[:8]} has DESIGN_CONFLICT={design_conflict_n} "
                f"and a VERIFIED operator sign-off, but no verified signature NAMES this verdict, "
                f"so none of them can have been a decision about this conflict. A signature made "
                f"before the finding existed would record the operator clearing something they "
                f"never saw. Re-sign for head {head_sha} with a --statement containing "
                f"[{design_conflict_discharge_token}] "
                f"(the digest of the current verdict row -- its API id, text and publication "
                f"instant; it changes whenever the findings or the row do)"
            )
            design_conflict_error_index = len(errors) - 1
        elif (
            design_conflict_n > 0
            and OPERATOR_SIGNOFF_VERIFIED
            and matching_review_ref
            and not matching_review_unedited
        ):
            # The token binds the verdict BODY and its publication instant. That
            # is unforgeable material ONLY while the row is the one the reviewer
            # bot posted. Editing is the one write a repo-write actor still has
            # over it, so an editable verdict is refused a discharge outright
            # rather than being defended by a freshness comparison -- the lever
            # rounds 15 to 18 proved has no satisfying value (hstack#1748).
            errors.append(
                f"Agent Review for head {head_sha[:8]} has DESIGN_CONFLICT={design_conflict_n} "
                f"and a VERIFIED operator sign-off, but the authoritative verdict "
                f"({matching_review_ref}) carries no proof that it is still the text the "
                f"reviewer posted: an issue comment proves it by an updated stamp equal to its "
                f"created stamp, and the /pulls/N/reviews surface proves it not at all. A "
                f"signature over an EDITABLE verdict is a decision about whatever text the row "
                f"was last made to hold, so no discharge is offered on one. Re-run the review so "
                f"a fresh unedited verdict is posted, or resolve the DESIGN_CONFLICT in-PR "
                f"(hstack#1748)"
            )
        elif design_conflict_n > 0 and OPERATOR_SIGNOFF_VERIFIED and not matching_review_ref:
            errors.append(
                f"Agent Review for head {head_sha[:8]} has DESIGN_CONFLICT={design_conflict_n} "
                f"and a VERIFIED operator sign-off, but the authoritative verdict carries no "
                f"usable API id, so the final merge boundary cannot re-find it to prove it was "
                f"not edited under the signature. Refusing rather than discharging a conflict "
                f"whose evidence cannot be re-identified (hstack#1748)"
            )
        elif design_conflict_n > 0:
            errors.append(
                f"Agent Review for head {head_sha[:8]} has DESIGN_CONFLICT={design_conflict_n}; "
                f"these are user-decision escalations and MUST NOT be merged "
                f"without explicit USER DECISION sign-off. A sign-off here means a VERIFIED "
                f"SIGNATURE, not a sentence in the thread: produce one with "
                f"[python3 scripts/operator_signoff.py sign --repo <owner/name> --pr <n> "
                f"--head-sha {head_sha} --claims-sha256 <digest> --key <key> --statement <why>] "
                f"and paste the emitted block into the PR. "
                + _design_conflict_signing_remedy(
                    design_conflict_discharge_token, matching_review_ref, matching_review_unedited
                )
            )

        if high_n > 0 and not agent_review_ultramerge_deferred:
            errors.append(
                f"Agent Review for head {head_sha[:8]} has HIGH={high_n} unaddressed; "
                f"HIGHs MUST be fixed in-PR (no deferral)"
            )

        # MEDIUM blocks by default (hstack#1381). A consumer may opt out via
        # ``review.medium_blocks_merge: false`` (hstack#1331), read from the
        # base-branch config in bash and passed as MEDIUM_BLOCKS_MERGE. When
        # enabled, a MEDIUM finding gates merge like a HIGH EXCEPT that a
        # MEDIUM-only verdict may be discharged by a VALIDATED medium-only
        # deferral cross-link — the third mode. Neither of the two prior modes
        # matched the lived consumer policy: strict-without-deferral killed the
        # medium_only_defer workflow, and advisory let MEDIUMs be dropped with
        # no deferral at all (the cross-link was never consumed, so the
        # anti-stale/anti-forgery checks failed OPEN).
        #
        # The deferral is offered ONLY on a MEDIUM-only verdict:
        #   - ``high_n > 0``  -> every HIGH *and* every MEDIUM is fixed in the
        #     parent, so the scan is skipped entirely and the flat refusal
        #     below stands (a MEDIUM deferral must never rescue a HIGH).
        #   - ``design_conflict_n > 0`` -> a USER DECISION escalation, never
        #     deferrable.
        # An ultramerge mixed-deferral that already covers MEDIUM keeps its
        # own exemption, so the two paths do not double-block.
        #
        # Validation reuses the ultramerge machinery: the same
        # ``issue_comments`` scan, the same latest-wins selection, the same
        # anchor-timestamp anti-stale fence, and the same
        # ``_verify_deferral_target`` helper (deferred-medium label + resolvable
        # owner + OPEN/CLOSED acceptance + Source-SHA match + close-currency).
        # ``medium_n`` stays parsed and rendered for the audit summary
        # regardless.
        #
        # The head fence differs from ultramerge DELIBERATELY, in both
        # directions, and the two changes are one seam:
        #   - No ``head_sha in body`` substring test. The QTP MEDIUM loop has no
        #     such test (anchor + latest-wins only), and it FALSE-BLOCKS the
        #     canonical QTP deferral: ``_SOURCE_SHA_RE`` accepts 7-40 hex BY
        #     DESIGN and ``_verify_deferral_target`` prefix-matches, so a
        #     comment carrying an ABBREVIATED ``**Source SHA:** `ccb672d9` ``
        #     is correct yet fails a 40-char substring search of the body.
        #   - Instead ``require_head_source_sha_match`` makes
        #     ``_verify_deferral_target`` PROVE the comment Source SHA is the
        #     current head (prefix-match, >=7 hex). The substring test never
        #     proved that: it only proved the head appeared SOMEWHERE in the
        #     prose, so a comment naming the head in prose while carrying a
        #     STALE Source SHA, cross-linked to an issue carrying that SAME
        #     stale SHA, satisfied issue<->comment agreement and MERGED. Both
        #     could be stale TOGETHER; now a real comparison closes that.
        # Net: accepts abbreviated SHAs exactly like QTP, and fails closed on
        # the stale-together shape the substring test let through.
        if (
            MEDIUM_BLOCKS_MERGE_ENABLED
            and medium_n > 0
            and high_n == 0
            and design_conflict_n == 0
            and not agent_review_ultramerge_deferred
        ):
            # Pre-selection: no target is resolved yet, so keep the shape
            # generic. It is rebuilt from the RESOLVED target once selected.
            medium_deferred_shape = "MEDIUMs deferred to issue #<tracking-issue>"
            medium_deferral_target = None
            medium_deferral_is_issue = False
            medium_deferral_created_at = None
            medium_deferral_body = ""
            for comment in issue_comments:
                body = comment.get("body") or ""
                first_line = body.splitlines()[0].strip() if body.splitlines() else ""
                created_at = comment.get("created_at") or comment.get("createdAt") or ""
                m = DEFERRED_FIRST_LINE_RE.match(first_line)
                if (
                    m
                    and deferral_anchor_effective_at is not None
                    and _dan.posted_at_or_after(
                        created_at, deferral_anchor_effective_at, deferral_anchor_requires_strict
                    )
                    and (
                        medium_deferral_created_at is None
                        # >= (not >) so a LATER API entry wins a same-second tie.
                        # GitHub timestamps are second-precision and comments
                        # arrive in ascending order, so on an equal created_at
                        # the later-iterated comment is the newer one; keeping
                        # the earlier candidate (the > form) validated a stale
                        # issue when a newer invalid/legacy cross-link followed
                        # in the same second (hstack#1428 latest-wins fail-closed).
                        or created_at >= medium_deferral_created_at
                    )
                ):
                    # Group 2 is the bare number; the named ``kind`` group
                    # is ``"issue "`` for the canonical A1b form, else None.
                    medium_deferral_target = m.group(2)
                    medium_deferral_is_issue = m.group("kind") is not None
                    medium_deferral_created_at = created_at
                    # The defer comment ``**Source SHA:**`` + ``created_at``
                    # feed the CLOSED-issue close-currency check (HIGH-2).
                    medium_deferral_body = body
            if medium_deferral_target is None:
                errors.append(
                    f"Agent Review for head {head_sha[:8]} has MEDIUM={medium_n} "
                    f"unaddressed and review.medium_blocks_merge is enabled for this "
                    f"repo, but no valid '{medium_deferred_shape}' cross-link comment "
                    f"was found naming the current head SHA at or after the review "
                    f"findings were published; fix the MEDIUMs in-PR or defer them "
                    f"via a deferred-medium tracking issue before merging"
                )
            else:
                # Rebuild the shape from the RESOLVED target so every downstream
                # refusal names the real issue/PR number instead of the literal
                # placeholder "#<followup>" (loud, actionable errors).
                medium_deferred_shape = (
                    "MEDIUMs deferred to "
                    f"{'issue ' if medium_deferral_is_issue else ''}"
                    f"#{medium_deferral_target}"
                )
                # The legacy PR form (``MEDIUMs deferred to #N``, no ``issue``)
                # is REFUSED on this path. ``_verify_deferral_target`` fences
                # the ISSUE form with four checks justified by hstack#1104: the
                # deferred-medium label (without it a follow-up PR never runs and the
                # deferral is untracked), a resolvable owner, issue<->comment
                # Source-SHA agreement, and close-currency. The PR form enforces
                # none of them — only OPEN/MERGED + non-draft + base — so a bare
                # cross-link to ANY unrelated open PR discharged the findings
                # and MERGED. The head fence does not help: whoever writes the
                # comment supplies the SHA. The sibling ultramerge PR form stays
                # reachable because it is gated on the operator-applied
                # ``ultramerge`` label; this MEDIUM path has NO label gate and
                # fires automatically, so the canonical issue form is mandatory
                # here. The QTP reference recipe already mandates exactly that
                # shape, so requiring it costs consumers nothing.
                # NB (macOS bash 3.2): keep the contributed apostrophe count
                # EVEN (here zero) — see the seam notes above.
                if not medium_deferral_is_issue:
                    parent_pr_number = pr.get("number")
                    errors.append(
                        f"Agent Review for PR #{parent_pr_number} head "
                        f"{head_sha[:8]} has MEDIUM={medium_n} and a "
                        f"[{medium_deferred_shape}] cross-link, but "
                        f"#{medium_deferral_target} is named in the legacy PR "
                        "form; a MEDIUM deferral MUST target a deferred-medium "
                        "tracking ISSUE (first comment line: [MEDIUMs deferred "
                        "to issue #N]) so a follow-up PR produces the real-fix "
                        "PR — a bare PR cross-link enforces no deferred-medium label, "
                        "no owner, and no Source-SHA agreement, leaving the "
                        "MEDIUM findings untracked and unfixed"
                    )
                else:
                    # The tracking issue body must record the MEDIUM findings
                    # from THIS review as file:line so a follow-up PR has
                    # something to fix; a metadata-only issue is refused
                    # (hstack#1428).
                    required_medium_citations = _extract_finding_citations(
                        _extract_medium_section(matching_review_body)
                    )
                    required_medium_records = _extract_finding_records(
                        _extract_medium_section(matching_review_body)
                    )
                    if (
                        len(required_medium_citations) != medium_n
                        or len(required_medium_records) != medium_n
                    ):
                        # The declared section count is the authoritative
                        # number of findings. Internal citation/record parity
                        # alone is insufficient: a truncated ``MEDIUM (2)``
                        # section with one complete record would otherwise
                        # validate a one-record issue and silently drop the
                        # second declared finding (hstack#1428).
                        parent_pr_number = pr.get("number")
                        errors.append(
                            f"Agent Review for PR #{parent_pr_number} head "
                            f"{head_sha[:8]} declares MEDIUM={medium_n} but "
                            f"only {len(required_medium_citations)} file:line "
                            f"citation could be parsed and {len(required_medium_records)} "
                            "complete finding record(s) could be parsed from "
                            "its MEDIUM section, so the tracking issue cannot "
                            "be proven to record every finding a follow-up PR "
                            "must fix; refusing to merge the parent "
                            "(hstack#1428)"
                        )
                    else:
                        ok, verify_error = _verify_deferral_target(
                            target=medium_deferral_target,
                            is_issue=medium_deferral_is_issue,
                            repo_full=repo_full,
                            head_sha=head_sha,
                            severity_label=f"MEDIUM={medium_n}",
                            deferred_shape=medium_deferred_shape,
                            expected_deferral_base=expected_deferral_base,
                            defer_comment_source_sha=_parse_source_sha(medium_deferral_body),
                            defer_comment_created_at=medium_deferral_created_at or "",
                            # The MEDIUM path drops the ``head_sha in body``
                            # substring test, so the head fence is PROVEN here by
                            # a real comparison instead. See the seam note above.
                            require_head_source_sha_match=True,
                            required_finding_citations=required_medium_citations,
                            required_finding_records=required_medium_records,
                            parent_pr=str(pr.get("number") or ""),
                        )
                        if ok:
                            agent_review_medium_only_deferred = True
                        elif verify_error is not None:
                            errors.append(verify_error)
        elif (
            MEDIUM_BLOCKS_MERGE_ENABLED
            and medium_n > 0
            and not agent_review_ultramerge_deferred
        ):
            # HIGH and/or DESIGN_CONFLICT present alongside the MEDIUM: no
            # deferral is on offer, so the MEDIUM is a mandatory in-parent fix.
            errors.append(
                f"Agent Review for head {head_sha[:8]} has MEDIUM={medium_n} unaddressed; "
                f"review.medium_blocks_merge is enabled for this repo so MEDIUMs MUST be "
                f"fixed in-PR before merging (no deferral)"
            )

if review_decision_error:
    errors.append(review_decision_error)

for check_name, check_status, check_conclusion, check_error in required_check_errors:
    normalized_check_name = check_name.strip().lower()
    if (
        agent_review_hstack_sync_redirected
        and normalized_check_name in {"agent pr review", "agent-review"}
        and check_status == "COMPLETED"
        and check_conclusion == "FAILURE"
    ):
        continue
    if (
        normalized_check_name in {"agent pr review", "agent-review"}
        and agent_review_ultramerge_deferred
        and check_status == "COMPLETED"
        and check_conclusion == "FAILURE"
    ):
        continue
    # A MEDIUM-only verdict renders the review conclusion FAILURE, so a
    # validated medium-only deferral must clear the CHECK too or the parent
    # stays unmergeable and the deferral discharges nothing. Mirrors the
    # ultramerge exemption directly above; the deferral IS the sanctioned
    # answer to those MEDIUMs. Scoped to the agent-review check alone — a
    # human reviewDecision of CHANGES_REQUESTED is a separate gate and keeps
    # blocking.
    #
    # Match against the canonical ``_AGENT_REVIEW_CHECK_NAMES`` rather than a
    # local 2-name literal: the constant also carries "agent review" (space, no
    # hyphen), so a consumer whose required check is named ``Agent Review`` had
    # a VALID deferral refused. The two sibling exemptions directly above still
    # carry the 2-name literal; that divergence is PRE-EXISTING and is reported
    # rather than fixed here to keep this change scoped.
    if (
        normalized_check_name in (
            _AGENT_REVIEW_CHECK_NAMES | _MANUAL_AGENT_REVIEW_CHECK_NAMES
        )
        and agent_review_medium_only_deferred
        and check_status == "COMPLETED"
        and check_conclusion == "FAILURE"
    ):
        continue
    _record_if_discharge_answers_check(check_name, check_status, check_conclusion)
    errors.append(check_error)

# Hard agent-review enforcement (hstack#593): even when consumer
# branch protection does NOT list ``Agent PR Review`` as a required
# check, the guarded merge script treats it as functionally required
# whenever it appears in the status rollup. Without this, a consumer
# whose branch protection only required CI gates (lint, typecheck,
# drift, etc.) merged PRs while ``Agent PR Review`` was FAILURE on
# the head SHA — see Datasight-Platform/lose-it PRs #172, #173,
# #176 (May 2026), where stale-review races plus a missing branch
# protection entry let real HIGH and MEDIUM findings ship to main.
#
# Skip when:
#   - the existing required-check loop already enforced agent-review
#     (no double-error for the same condition),
#   - the agent-review check is absent from the rollup entirely
#     (preserve consumers that do not run agent-review at all),
#   - a valid HIGH-ultramerge deferral or an hstack-sync redirect is in
#     place for the current head SHA (the checks above already set the
#     ``agent_review_ultramerge_deferred`` /
#     ``agent_review_hstack_sync_redirected`` flags).
#
# A valid medium-only deferral is deliberately NOT in that skip list: it
# suppresses only the FAILURE arm INSIDE the block (see below), so a
# non-COMPLETED status and every non-FAILURE conclusion keep blocking.
#
# NOTE: avoid lone apostrophes in this section because bash parses
# quote balance even inside the surrounding single-quoted heredoc
# when that heredoc is embedded in a ``$(...)`` command substitution;
# an unmatched apostrophe in a comment or string literal here
# causes a runtime parse error at a later line in the surrounding
# bash function (observed during hstack#593 implementation).
_agent_review_already_required = any(
    name.strip().lower() in _AGENT_REVIEW_CHECK_NAMES for name in required_checks
)

# A newer manual SUCCESS may supersede a stale automatic FAILURE only when the
# exact-head UI-truth status agrees.  The rollup itself is scoped to
# ``headRefOid``; requiring ``agent-review/verdict`` SUCCESS prevents a stale,
# spoofed, pending, or internally contradictory manual check from becoming an
# authority merely because its check-run name and conclusion look green.
#
# hstack#1392: a SUCCESS verdict mirror is not enough — it must be the mirror the
# SELECTED manual attempt published, not one an earlier attempt left behind.
# Require the mirror publication timestamp to be at or after the selected
# manual attempt start; a mirror published before the attempt started belongs
# to an earlier attempt. Without this, an old same-head SUCCESS mirror (09:00),
# an automatic FAILURE that never published its own mirror (10:00), and a manual
# SUCCESS (11:00) would let the 09:00 mirror authenticate the 11:00 attempt that
# never posted the required verdict. A missing mirror timestamp, or a missing
# selected-attempt start, cannot prove currency and fails closed.
_manual_verdict_mirror_current = bool(
    _agent_review_verdict_entry is not None
    and agent_review_rollup_entry is not None
    and agent_review_rollup_entry["started_at"]
    and _agent_review_verdict_entry["published_at"]
    and _agent_review_verdict_entry["published_at"]
        >= agent_review_rollup_entry["started_at"]
)
if _manual_review_success_selected and (
    _agent_review_verdict_entry is None
    or _agent_review_verdict_entry["status"] != "COMPLETED"
    or _agent_review_verdict_entry["conclusion"] != "SUCCESS"
    or not _manual_verdict_mirror_current
):
    _verdict_desc = (
        "missing"
        if _agent_review_verdict_entry is None
        else (
            f"status={_agent_review_verdict_entry['status']!r} "
            f"conclusion={_agent_review_verdict_entry['conclusion']!r} "
            f"published_at={_agent_review_verdict_entry['published_at']!r} "
            "vs selected-attempt-start="
            f"{agent_review_rollup_entry['started_at']!r}"
            if agent_review_rollup_entry is not None
            else f"status={_agent_review_verdict_entry['status']!r} "
            f"conclusion={_agent_review_verdict_entry['conclusion']!r}"
        )
    )
    errors.append(
        "newer manual Agent PR Review SUCCESS is not authoritative on head "
        f"{head_sha[:8]} because exact-head agent-review/verdict is "
        f"{_verdict_desc}, not a COMPLETED/SUCCESS mirror published at or after "
        "the selected attempt start (hstack#1391/#1392). Refusing to let a "
        "manual check bypass a missing, pending, failed, or stale verdict."
    )

if (
    not _agent_review_already_required
    and agent_review_rollup_entry is not None
    and not agent_review_ultramerge_deferred
    and not agent_review_hstack_sync_redirected
):
    _name = agent_review_rollup_entry["name"]
    _status = agent_review_rollup_entry["status"]
    _conclusion = agent_review_rollup_entry["conclusion"]
    if _status != "COMPLETED" and urgent_lane_accepted:
        print(f"NOTICE: urgent lane: Agent PR Review check {_name!r} is {_status!r} on head "
              f"{head_sha[:8]}; the lane merges without waiting for it (danger plan row H2).", file=sys.stderr)
    elif _status != "COMPLETED":
        errors.append(
            f"Agent PR Review check {_name!r} status is {_status!r}/"
            f"{_conclusion!r}, not COMPLETED — refusing merge until the "
            f"review posts a verdict on head {head_sha[:8]}. agent-review "
            "is functionally required by this script regardless of "
            "branch protection (hstack#593)."
        )
    elif _conclusion != "SUCCESS":
        # A validated medium-only deferral suppresses ONLY the FAILURE arm —
        # never the whole hstack#593 block. A MEDIUM-only verdict renders the
        # review conclusion FAILURE, and the deferral IS the sanctioned answer
        # to exactly that. It is NOT an answer to a review that never produced
        # a verdict: CANCELLED, TIMED_OUT, ACTION_REQUIRED, STALE, SKIPPED, and
        # every future/unknown conclusion mean the findings on this head were
        # never established, so the deferral cross-link proves nothing about
        # them and the gate must still refuse. Blanket-skipping this block on
        # the flag turned the reachable QTP weather of "reviewer posts its
        # comment, then the job is cancelled (janitor supersede-cancel,
        # load-shed, governor kill, lost runner)" into a MERGE.
        #
        # This deliberately diverges from the QTP reference implementation,
        # whose MEDIUM-defer site carries the same latent hole. The rule QTP
        # states is explicit: CANCELLED rows still fail closed, and
        # a head that is untested for any other reason (no run, infra failure,
        # cancelled) is NOT covered. So canonical follows the QTP stated rule,
        # not its code. QTP syncs this gate FROM canonical, so this fixes QTP.
        #
        # Shape mirrors the narrow required-check exemption above.
        if agent_review_medium_only_deferred and _conclusion == "FAILURE":
            pass
        else:
            # Three modes, not two: strict MEDIUM still admits the medium-only
            # deferral exemption, so the operator-facing text must not claim a
            # MEDIUM can only ever be fixed in-parent here.
            _medium_clause = (
                "MEDIUM also blocks here (review.medium_blocks_merge is enabled) "
                "unless a validated 'MEDIUMs deferred to issue #<tracking-issue>' cross-link "
                "for this head defers a MEDIUM-only verdict "
                if MEDIUM_BLOCKS_MERGE_ENABLED
                else "MEDIUM is advisory per hstack#1301 and does not block "
            )
            # Name why a deferral did NOT rescue this row when one was validated:
            # the operator otherwise reads a bare FAILURE-shaped refusal on a
            # CANCELLED row and re-posts a cross-link that can never help.
            _deferral_clause = (
                " A validated medium-only deferral is on file for this head, but "
                f"it only ever discharges a MEDIUM-only FAILURE verdict — {_conclusion!r} "
                "means the review never established findings on this head, so "
                "re-run agent-review to completion rather than re-deferring."
                if agent_review_medium_only_deferred
                else ""
            )
            _record_if_discharge_answers_check(_name, _status, _conclusion)
            errors.append(
                f"Agent PR Review check {_name!r} conclusion is {_conclusion!r}, "
                "not SUCCESS. agent-review is functionally required by this "
                "script regardless of branch protection (hstack#593) — fix any "
                "HIGH findings in-parent before merging (" + _medium_clause
                + "; DESIGN_CONFLICT needs a USER DECISION sign-off)."
                + _deferral_clause
            )

# A review ROW is not a review (hstack#4158). Until this block, a
# COMPLETED/SUCCESS agent-review row on the head was taken for the review
# itself. With no verdict comment for the head, no rule above reads any verdict
# content; and an INFRASTRUCTURE verdict is skipped by design, on the
# assumption that its job always ends FAILURE. So a green row carried a head to
# the merge although no PASS or FAIL was ever posted for it. Measured on
# QuantTradingPoule#18925 (2026-11-10): a review job ended SUCCESS in 17 s
# and posted nothing. A consumer workflow can end the job green without running
# the reviewer, and a verdict comment can be deleted; the row cannot tell
# either from a real PASS.
#
# The rule: a head whose authoritative review row is green must ALSO carry a
# PASS or FAIL verdict bound to that attempt (matching_review_body, the binding
# every finding rule above uses). Two refusals follow from it:
#
#   - the bound verdict is INFRASTRUCTURE: the review did not run. Said in its
#     own words whatever the row concluded, because the hstack#593 text above
#     ("fix any HIGH findings") names findings that do not exist;
#   - the row is green and the head has no Agent Review comment at all.
#
# A green row with comments that cannot be BOUND is already refused above
# (unbound_same_sha_review_comments), and every other status or conclusion of
# the row is refused by hstack#593. A consumer that runs no agent review has no
# such row, and is not affected.
if matching_review_body is not None and INFRASTRUCTURE_TITLE_RE.match(
    matching_review_body
):
    errors.append(
        f"the Agent Review verdict on head {head_sha[:8]} is INFRASTRUCTURE: "
        "the review did not run, so it established no finding and there is "
        "nothing to fix or defer. Re-run the exact agent-review job once the "
        "cause its comment names is repaired; this head merges only on a PASS "
        "or FAIL verdict (hstack#4158)."
    )
elif (
    matching_review_body is None
    and not unbound_same_sha_review_comments
    and agent_review_rollup_entry is not None
    and agent_review_rollup_entry["status"] == "COMPLETED"
    and agent_review_rollup_entry["conclusion"] == "SUCCESS"
):
    _green_review_row = agent_review_rollup_entry["name"]
    errors.append(
        f"Agent PR Review check {_green_review_row!r} is "
        f"COMPLETED/SUCCESS on head {head_sha[:8]}, but no Agent Review "
        "verdict comment exists for that head. A green review row with no "
        "PASS or FAIL verdict is not a review (hstack#4158): re-run "
        "agent-review to completion so that it posts its verdict."
    )

# Tests-green gate (hstack#1182): review verdicts NEVER waive the
# tests-must-pass precondition. Until now the chokepoint had no test
# gate of its own — required_checks resolves to [] on free-plan repos
# (no branch protection), mergeStateStatus UNSTABLE is allowed above,
# and pr-merge-preflight.sh is a SEPARATE script direct callers skip.
# The tests-green guarantee was inherited entirely from the consumer
# ci.yml serialization (agent-review needs: ci), which (a) dispatch
# paths already bypass today and (b) disappears once consumers run the
# review in parallel with the test lanes.
#
# Shape mirrors pr-merge-preflight.sh Step 1: every rollup row whose
# name is NOT an agent-review check must be COMPLETED with conclusion
# in {SUCCESS, SKIPPED, NEUTRAL} (allowlist, not blocklist — unknown
# future conclusions and the empty-string fallback fail closed).
# SKIPPED twins from push-event duplicate runs and skipped matrix rows
# pass; CANCELLED rows fail closed — re-run the cancelled workflow so
# the current head carries a real result. The exclusion also covers
# the manual-dispatch agent-pr-review.yml job whose check is literally
# named review, plus the UI-only ``agent-review/verdict`` commit-status
# mirror posted by agent-review.sh (hstack#1275). Both are REVIEW rows:
# a dispatched re-review or verdict mirror landing FAILURE/IN_PROGRESS
# must not hard-block a sanctioned deferral merge whose real
# agent-review check is green/deferral-aware (its verdict CONTENT is
# still consumed through the comment/deferral gates above).
#
# Non-vacuous half: at least one test-aggregate row named in
# tests_green_presence_names must be COMPLETED+SUCCESS on this head.
# Without it an EMPTY rollup (merge attempted before the run is
# created, or a branch whose workflow file is broken so no run ever
# spawns) would satisfy the all-rows allowlist vacuously.
#
# This gate applies UNCONDITIONALLY: configured required_checks,
# MEDIUM deferrals, ultramerge, and hstack-sync redirects relax only
# the review-verdict rules, never this precondition.
#
# ``agent-review/verdict`` is the UI-truth commit STATUS that MIRRORS the
# review verdict (a "kill UI false-green" layer added 2026-07-02,
# hstack#1275). It is a REVIEW row, not a test row: its FAILURE on a
# MEDIUM-only FAIL is already fully adjudicated (deferral-aware) by the
# review-verdict gate above, and the underlying agent-review CHECK is the
# real authority. Without exempting it here the tests-green gate
# re-enforced the raw verdict status and hard-blocked EVERY sanctioned
# MEDIUM-deferral merge (the verdict status stays ``failure`` until the
# deferred fix lands, yet the deferral makes the parent mergeable NOW).
# A genuinely red TEST lane still refuses — see
# test_tests_green_gate_deferral_does_not_waive_red_lane.
# The row-level predicate -- the review exemption (the manual-dispatch names
# only as a CheckRun, hstack#1392 HIGH 2), the consumer exemption and its
# never-waive-red invariant (hstack#1414), the focus waive-FAILED knob and its
# protected prefixes (hstack#1919), and same-head twin supersession
# (hstack#1879) -- lives in tests_green_predicate.py beside this script. The
# pre-push unconsummatable-deferral probe loads the SAME file, so it cannot
# drift from this gate (hstack#1651). The presence half below reads the same
# module over the UNFILTERED rollup.
_tests_green_head_desc = head_sha if head_sha else "<unknown>"
# The base-owned merge_gate row knobs (resolve_merge_gate_knobs in bash). An
# ADVISORY row leaves the judged set in any state and is only named below; a
# NEVER-WAIVED row is offered to no waiver. Both empty = the gate unchanged.
# No apostrophes or backticks in this section.
merge_gate_never_waived = _tgp.parse_lane_list(os.environ.get("MERGE_GATE_NEVER_WAIVED", ""))
merge_gate_advisory = _tgp.parse_lane_list(os.environ.get("MERGE_GATE_ADVISORY", ""))
# merge_gate.focus_shed_checks: never-waived on every route EXCEPT the focus
# route selected by the base fast_platform rule. The focus-shed-green.sh hook
# enforces the lane itself; this only stops a waiver knob reaching it.
merge_gate_focus_shed = _tgp.parse_lane_list(os.environ.get("MERGE_GATE_FOCUS_SHED", ""))
fast_platform_rule = os.environ.get("FAST_PLATFORM_RULE") == "true"
if not fast_platform_rule:
    merge_gate_never_waived = list(merge_gate_never_waived) + list(merge_gate_focus_shed)
_tests_green_gating_rows, _tests_green_advisory_rows = _tgp.split_advisory(
    all_check_row_details, merge_gate_advisory, merge_gate_never_waived
)
if not fast_platform_rule:
    print("NOTICE: base fast_platform rule OFF; timed windows ignored.", file=sys.stderr)
if fast_platform_rule:
    sys.path.insert(0, str(__import__("pathlib").Path(os.environ["TESTS_GREEN_PREDICATE_PY"]).parent))
    from fast_platform_rule import missing_successes, retained_rows

    _tests_green_gating_rows = retained_rows(_tests_green_gating_rows, merge_gate_never_waived)
    tests_green_presence_names = []  # Every mandatory lane is required below, not an OR of names.
    for lane in missing_successes(all_check_row_details, merge_gate_never_waived):
        errors.append(f"fast platform: mandatory check {lane} has no SUCCESS on this head")
    if os.environ.get("MERGE_GATE_MODE") == "review_and_no_conflict":
        print("NOTICE: base merge.gate review_and_no_conflict; no lane gates this merge.", file=sys.stderr)
    else:
        print("NOTICE: base fast_platform rule ON; PR lanes are not owed; never-waived checks still gate.",
              file=sys.stderr)
if urgent_lane_accepted:
    # Danger plan row H2: the lane never merges without these two, whatever the base rule owes.
    for _lane_check in ("quality", "managed-drift-guard"):
        if not any(_tgp.lane_matches(row["name"], _lane_check) and row["status"] == "COMPLETED"
                   and row["conclusion"] == "SUCCESS" for row in all_check_row_details):
            errors.append(f"urgent lane: mandatory check {_lane_check} has no SUCCESS on this head")
_tests_green_exempt_spec = (tests_green_exempt_exact, tests_green_exempt_prefixes)
_tests_green_waive_failed_spec = (tests_green_waive_failed_exact, tests_green_waive_failed_prefixes)
(
    _tests_green_bad_rows,
    _tests_green_consumer_waived,
    _tests_green_failed_waived,
) = _tgp.classify_rows(
    _tests_green_gating_rows,
    exempt=(tests_green_exempt_exact, tests_green_exempt_prefixes),
    waive_failed=_tests_green_waive_failed_spec,
    never_waived=merge_gate_never_waived,
)
if _tests_green_advisory_rows:
    print(
        "NOTICE: merge_gate.advisory_check_patterns on the base branch makes these "
        "rows ADVISORY per merge -- named here, never refused: "
        + "; ".join(
            f"{_n!r} status={_s!r} conclusion={_c!r}"
            for _n, _s, _c in _tests_green_advisory_rows
        )
        + ". A red advisory lane is still a real failure of this code: fix it.",
        file=sys.stderr,
    )
_tests_green_vetoed = _tgp.never_waived_vetoes(
    _tests_green_bad_rows,
    merge_gate_never_waived,
    exempt=_tests_green_exempt_spec,
    waive_failed=_tests_green_waive_failed_spec,
)
if _tests_green_vetoed:
    print(
        "NOTICE: REFUSING to waive rows a waiver knob named, because "
        "merge_gate.never_waived_checks (or, off the focus route, "
        "merge_gate.focus_shed_checks) on the base branch lists them: "
        + "; ".join(
            f"{_n!r} status={_s!r} conclusion={_c!r}"
            for _n, _s, _c in _tests_green_vetoed
        )
        + ". They keep blocking this merge until they are green.",
        file=sys.stderr,
    )


# Seconds the ONE commit-status evidence fetch below may take. Overridable ONLY
# so the timeout path is testable; a malformed value is announced and the
# default applies, because this bounds EVIDENCE and never gates the merge.
_TESTS_GREEN_STATUS_FETCH_TIMEOUT_DEFAULT = 30.0


def _tests_green_status_fetch_timeout():
    _raw = os.environ.get("TESTS_GREEN_STATUS_FETCH_TIMEOUT_SEC", "").strip()
    if not _raw:
        return _TESTS_GREEN_STATUS_FETCH_TIMEOUT_DEFAULT
    try:
        _value = float(_raw)
    except ValueError:
        _value = 0.0
    if _value <= 0:
        _value = _TESTS_GREEN_STATUS_FETCH_TIMEOUT_DEFAULT
    print(
        f"NOTICE: TESTS_GREEN_STATUS_FETCH_TIMEOUT_SEC={_raw!r} -- the commit-status "
        f"EVIDENCE fetch uses {_value!r}s. This bounds evidence only and gates nothing.",
        file=sys.stderr,
    )
    return _value


def _tests_green_status_descriptions():
    # (index, error) for the head commit statuses, fetched ONCE and only
    # when a FAILED row is actually being waived, so the ordinary merge path
    # makes no extra call. NEVER raises: a stalled or failing endpoint is named
    # loudly and renders every description as UNREADABLE (QTP #8639) -- it can
    # never refuse a merge the waiver otherwise allows.
    _argv = ["gh", "api", f"repos/{repo_full}/commits/{head_sha}/statuses?per_page=100"]
    _cmd = " ".join(_argv)
    _timeout = _tests_green_status_fetch_timeout()
    try:
        _result = subprocess.run(_argv, check=False, capture_output=True, text=True, timeout=_timeout)
    except subprocess.TimeoutExpired:
        _error = f"the commit-status evidence fetch ({_cmd}) TIMED OUT after {_timeout!r}s on head {_tests_green_head_desc}"
    except OSError as _exc:
        _error = f"the commit-status evidence fetch ({_cmd}) could not be launched: {_exc}"
    else:
        if _result.returncode == 0:
            return _tgp.index_status_descriptions(_result.stdout)
        _stderr = (_result.stderr or "").strip() or "no stderr"
        _error = f"the commit-status evidence fetch ({_cmd}) exited {_result.returncode}: {_stderr}"
    print("NOTICE: " + _error + ".", file=sys.stderr)
    return {}, _error


if _tests_green_failed_waived:
    _tests_green_desc_index, _tests_green_desc_error = _tests_green_status_descriptions()
    print(
        "NOTICE: focus-window waive-FAILED active (hstack#1919) — these rows "
        "were WAIVED although not green, on the strength of the ACTIVE focus "
        "generation this merge must still match at the boundary: "
        + "; ".join(
            f"{_n!r} status={_s!r} conclusion={_c!r} description="
            + repr(_tgp.describe_row(_n, _tests_green_desc_index, _tests_green_desc_error))
            for _n, _s, _c in _tests_green_failed_waived
        )
        + ". The owed full Main CI run is the only re-test of this code.",
        file=sys.stderr,
    )
if tests_green_exempt_exact or tests_green_exempt_prefixes:
    # Loud, never silent: an operator reading the log must see that a waiver
    # was configured and to WHICH rows it actually applied (mirrors the
    # presence opt-out NOTICE above).
    _exempt_desc = ", ".join(
        sorted(tests_green_exempt_exact) + tests_green_exempt_prefixes
    )
    if _tests_green_consumer_waived:
        _waived_desc = "; ".join(
            f"{_n!r} status={_s!r} conclusion={_c!r}"
            for _n, _s, _c in _tests_green_consumer_waived
        )
    else:
        _waived_desc = "(no non-terminal row matched on this head)"
    print(
        "NOTICE: tests-green consumer exemption active via "
        + tests_green_exempt_knob
        + " — intentionally non-terminal rows named ["
        + _exempt_desc
        + "] are exempt. Rows actually skipped: "
        + _waived_desc
        + ". A named row that is COMPLETED with a failing conclusion "
        "(FAILURE / TIMED_OUT / STARTUP_FAILURE / ACTION_REQUIRED / "
        "CANCELLED) is NEVER waived and still refuses the merge.",
        file=sys.stderr,
    )
if _tests_green_bad_rows:
    _bad_desc = "; ".join(
        f"{_n!r} status={_s!r} conclusion={_c!r}"
        for _n, _s, _c in _tests_green_bad_rows
    )
    errors.append(
        f"tests-green gate (hstack#1182): non-review checks on head "
        f"{_tests_green_head_desc} are not green: {_bad_desc}. Every "
        "non-agent-review rollup row must be COMPLETED with conclusion "
        "SUCCESS/SKIPPED/NEUTRAL before any merge proceeds — review "
        "verdicts, MEDIUM deferrals, ultramerge and hstack-sync "
        "redirects do NOT waive the tests-must-pass precondition. "
        "CANCELLED rows fail closed: re-run the cancelled workflow so "
        "the current head carries a real result."
    )
if tests_green_presence_names:
    _tests_green_presence_ok = _tgp.presence_satisfied(
        all_check_row_details, tests_green_presence_names
    )
    if not _tests_green_presence_ok:
        errors.append(
            f"tests-green gate (hstack#1182): no test-aggregate check "
            f"named one of [{tests_green_presence_raw}] is "
            f"COMPLETED+SUCCESS on head {_tests_green_head_desc} "
            f"(rollup has {len(all_check_rows)} row(s)). An absent or "
            "SKIPPED-only aggregate means the test lanes never ran for "
            "this commit — refusing the vacuous pass. Wait for the CI "
            "run on the current head, or configure "
            + tests_green_knob
            + " with the consumer aggregate check name(s); consumers "
            "that genuinely run no CI must opt out explicitly by "
            "setting it to the literal value none."
        )

# The token and the verdict identity are published on BOTH branches, because a
# pending discharge is reported as a BLOCKER here and only the caller -- holding
# the verifier exit status -- can turn it into a pass. The final boundary then
# re-establishes the same fact against freshly fetched text: publishing the
# token and the row identity (rather than a "was discharged" boolean) means the
# second check re-derives the answer from the signature instead of trusting this
# one.
# The refusal ends on this line when a read behind it failed, because the review row that follows from the unread
# deferral would otherwise be the last word. It only ever extends a list that already refuses.
if any(_gbr.READ_FAILURE in str(_error) for _error in errors):
    errors.append(
        "At least one read above FAILED (not a review finding), so nothing was judged from it and the other refusals "
        "may only follow from it: run the merge again once this machine and GitHub answer"
    )
_payload = {
    "ok": not errors,
    "design_conflict_discharge_pending": design_conflict_discharge_pending,
    "design_conflict_discharge_token": (
        design_conflict_discharge_token if design_conflict_discharge_pending else ""
    ),
    "design_conflict_verdict_ref": (
        matching_review_ref if design_conflict_discharge_pending else ""
    ),
    # EXACTLY what this gate saw present itself as a verdict, by id and by body
    # digest. The final boundary refuses unless that set is unchanged, which is
    # the only question it can answer without owning a selection rule of its own
    # (hstack#1748 rounds 5/7/8/9). Digests, not a highest-id mark: an ARRIVAL
    # and an EDIT of a row that was already there are both ways a signature can
    # be made to speak for findings it never saw.
    "design_conflict_verdict_fingerprints": {
        "issue_comment": _verdict_fingerprints(issue_comments, head_sha),
        "review": _verdict_fingerprints(pr_reviews, head_sha),
    },
    "design_conflict_error_index": design_conflict_error_index,
    "design_conflict_check_error_indices": design_conflict_check_error_indices,
}
if errors:
    _payload["errors"] = errors
print(json.dumps(_payload))
PY
)"

  # hstack#1748 round 5 -- the DESIGN_CONFLICT discharge decision.
  #
  # The gate above cannot make this call itself: the token it must see is a
  # digest of the verdict IT selects, so the token does not exist until it has
  # run. The previous shape resolved that ordering by having the verifier dump
  # the statements it had verified into a temporary file, and searching that file
  # for the token after the verifier exited. The file is same-UID writable and
  # nothing re-authenticated it, so a watcher could write the token into it and
  # clear a DESIGN_CONFLICT nobody signed for (agent-review HIGH on hstack#1748).
  #
  # So the gate publishes the token instead of consuming a claim about it, and
  # the discharge is decided HERE by re-running the SAME authenticated verify
  # with ``--require-statement-token``. Every input is the identical snapshot,
  # each still pinned by the sha256 computed before the first run, and the answer
  # is the verifier exit status over statement bytes it authenticated in that
  # process. There is no longer an intermediate artefact to forge -- the verifier
  # has no option to write one.
  #
  # Residual, stated rather than overclaimed: a same-UID attacker who can ptrace
  # this shell can still alter its memory, and at custody rung 0 the signing key
  # is unencrypted in ~/.ssh, so this remains an AUDIT control (docs/
  # operator_signoff.md). What it is no longer is a control defeated by a plain
  # file write.
  local validation_discharge_pending validation_discharge_token validation_verdict_ref validation_verdict_fingerprints
  validation_discharge_pending="$(printf '%s' "${validation}" | python3 -c 'import json, sys
print("true" if json.load(sys.stdin).get("design_conflict_discharge_pending") else "false")')"
  validation_discharge_token="$(printf '%s' "${validation}" | python3 -c 'import json, sys
value = json.load(sys.stdin).get("design_conflict_discharge_token") or ""
print(value if isinstance(value, str) else "")')"
  validation_verdict_ref="$(printf '%s' "${validation}" | python3 -c 'import json, sys
value = json.load(sys.stdin).get("design_conflict_verdict_ref") or ""
print(value if isinstance(value, str) else "")')"
  validation_verdict_fingerprints=""
  if [[ "$validation_discharge_pending" == "true" && "$OPERATOR_SIGNOFF_VERIFIED" == "1" \
    && -n "$validation_discharge_token" && -n "$validation_verdict_ref" ]]; then
    # The gate's ``{surface: {row id: body digest}}`` picture of every
    # verdict-shaped row on this head, validated by the SAME strict parser the
    # final boundary uses and re-emitted as compact JSON. Read only when a
    # discharge is pending, the one case the final boundary consumes it. A
    # malformed set is a gate defect and is refused HERE, by name, rather than
    # carried forward as empty surfaces that the boundary would later report as
    # newly arrived verdicts (agent-review MEDIUM on hstack#1748 round 31).
    if ! validation_verdict_fingerprints="$(printf '%s' "${validation}" | \
      VERDICT_HELPERS_PY="$VERDICT_HELPERS_PY" python3 -c 'import json, os, sys
exec(compile(os.environ["VERDICT_HELPERS_PY"], "<verdict-helpers>", "exec"))
payload = json.load(sys.stdin)
if "design_conflict_verdict_fingerprints" not in payload:
    raise SystemExit("the merge gate report carries no design_conflict_verdict_fingerprints")
value = json.dumps(payload["design_conflict_verdict_fingerprints"])
try:
    marks = _parse_verdict_fingerprints(value)
except ValueError as exc:
    raise SystemExit("design_conflict_verdict_fingerprints is malformed (" + str(exc) + "); value " + value[:300])
print(json.dumps(marks))')"; then
      printf 'REFUSED: PR #%s the merge gate published an unusable verdict-fingerprint set for head %s (reason above), so a DESIGN_CONFLICT discharge cannot be carried to the final merge boundary. Refusing rather than merging on a record that cannot be checked. (hstack#1748)\n' \
        "$pr_number" "${head_sha_for_signoff:0:12}" >&2
      exit 1
    fi
    local _discharged_validation=""
    if run_operator_signoff_verifier "${operator_signoff_args[@]}" \
      --require-statement-token "$validation_discharge_token" >/dev/null; then
      if _discharged_validation="$(printf '%s' "${validation}" | \
        python3 -c 'import json, sys
payload = json.load(sys.stdin)
index = payload.get("design_conflict_error_index")
check_indices = payload.get("design_conflict_check_error_indices")
errors = list(payload.get("errors") or [])


def _usable(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < len(errors)


if not _usable(index):
    raise SystemExit(
        "the merge gate published no usable DESIGN_CONFLICT blocker index, so the "
        "verified discharge cannot be applied to a known entry; refusing to guess"
    )
if not isinstance(check_indices, list) or not all(_usable(i) for i in check_indices):
    raise SystemExit(
        "the merge gate published an unusable list of agent-review check errors "
        "answered by the DESIGN_CONFLICT discharge; refusing to guess"
    )
for doomed in sorted({index, *check_indices}, reverse=True):
    del errors[doomed]
payload["errors"] = errors
payload["ok"] = not errors
payload["design_conflict_error_index"] = None
payload["design_conflict_check_error_indices"] = []
payload["design_conflict_discharge_pending"] = False
print(json.dumps(payload))')"; then
        validation="$_discharged_validation"
        printf 'NOTICE: PR #%s DESIGN_CONFLICT on head %s is discharged by a VERIFIED operator sign-off whose signed statement NAMES this exact verdict (%s); the finding-level blocker and the agent-review check FAILURE it renders are both cleared. The naming was proved by re-running the pinned verifier with --require-statement-token, not by reading any file. HIGH, MEDIUM and the tests-green gate are unaffected by that sign-off.\n' \
          "$pr_number" "${head_sha_for_signoff:0:12}" "$validation_discharge_token" >&2
      else
        printf 'REFUSED: PR #%s a verified operator sign-off names the DESIGN_CONFLICT verdict, but the blocker it discharges could not be located in the gate report; refusing rather than merging on an unapplied discharge.\n' \
          "$pr_number" >&2
        validation_discharge_token=""
        validation_verdict_ref=""
        validation_verdict_fingerprints=""
      fi
    else
      # The blocker the gate already composed stands, and it names the token the
      # operator must sign for. Clear the carry-forward so the final boundary is
      # not told the merge depended on a discharge that never happened.
      validation_discharge_token=""
      validation_verdict_ref=""
      validation_verdict_fingerprints=""
    fi
  else
    validation_discharge_token=""
    validation_verdict_ref=""
    validation_verdict_fingerprints=""
  fi

  cleanup_validation_files
  trap - RETURN EXIT

  local validation_ok
  validation_ok="$(printf '%s' "${validation}" | python3 -c 'import json,sys; print("true" if json.load(sys.stdin)["ok"] else "false")')"

  # The remaining preconditions are evaluated HERE, before the --check-only report, and they COLLECT rather than exit:
  # reported before them, ``--check-only --match-head-commit <wrong-sha>`` answered would_merge:true where the real run
  # refused (hstack#1588). All are read-only, so a --check-only run merges nothing. On the normal path each still
  # prints its own diagnostic and still short-circuits the ones after it.
  local -a late_blockers=()
  local late_blocker_rc=1
  local validated_head_sha=""
  local -a merge_args=("$@")
  if [[ "$validation_ok" == "true" ]]; then
    # TOCTOU pin (hstack#1182): every stamp above (check rollup, verdict
    # comment, deferral cross-link) was validated against the head SHA in
    # ``pr_json``. A force-push landing between validation and the merge would
    # otherwise merge an UNVALIDATED head with stamps consumed against the old
    # SHA. ``--match-head-commit`` makes GitHub itself refuse that race. A
    # caller-supplied pin is preserved when it EQUALS the validated head; a
    # differing pin refuses loudly -- letting it through would merge a head no
    # stamp was validated against, the exact hole the pin exists to close
    # (operator decision on the hstack#1184 DESIGN_CONFLICT, 2026-06-10).
    if ! validated_head_sha="$(printf '%s' "$pr_json" | python3 -c 'import json,sys
sha = json.load(sys.stdin).get("headRefOid") or ""
if not sha:
    raise SystemExit(1)
print(sha)')"; then
      validated_head_sha=""
      echo "ERROR: PR #${pr_number} JSON carries no headRefOid — cannot pin --match-head-commit to the validated head; refusing merge (hstack#1182)" >&2
      late_blockers+=("PR #${pr_number} JSON carries no headRefOid, so --match-head-commit cannot be pinned to the validated head (hstack#1182)")
    fi
  fi
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
    if merge_args_contain_match_head_commit "$@"; then
      local caller_pin
      caller_pin="$(merge_args_match_head_commit_value "$@")"
      if [[ "$caller_pin" != "$validated_head_sha" ]]; then
        echo "ERROR: caller-supplied --match-head-commit '${caller_pin:-<empty>}' != validated head SHA '${validated_head_sha}' for PR #${pr_number} — every merge stamp was validated against the latter; merging a different head would bypass the validation this script just performed. Re-run without the flag (the script pins the validated head itself) or pass the matching SHA. (hstack#1182/#1184)" >&2
        late_blockers+=("caller-supplied --match-head-commit ${caller_pin:-<empty>} is not the validated head SHA ${validated_head_sha} (hstack#1182/#1184)")
      fi
    else
      merge_args+=(--match-head-commit "$validated_head_sha")
    fi
  fi
  # A focus waiver is generation-bound. Re-read the repository variable here,
  # inside the guarded transaction and immediately before gh, so a window that
  # expired, was deleted, or was replaced after the wrapper marker lookup
  # cannot authorize this merge. The remaining race is the unavoidable single
  # GitHub request boundary, while --match-head-commit separately pins the head.
  # The generation verifier also re-reads the focus waiver main base here;
  # this is the narrowest available boundary because gh has no atomic
  # --match-base-ref equivalent.
  #
  # Each of the boundary verifiers below runs through
  # ``run_merge_boundary_verifier`` so its own diagnostic -- which already names
  # the expected and the observed value -- reaches BOTH surfaces: stderr
  # verbatim, as before, and the structured blocker a --check-only consumer
  # reads. The placeholder "(diagnostic on stderr)" told a dashboard nothing
  # (hstack#1594 MEDIUM).
  local boundary_diag_file=""
  if [[ "$validation_ok" == "true" ]]; then
    boundary_diag_file="$(mktemp)"
  fi
  # PR prose/comments/reviews are mutable without changing headRefOid. Re-fetch
  # every claim surface at the narrowest boundary so a late forged or broadened
  # authorization claim cannot reuse the earlier scan and slip past the SHA pin.
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
    local _signoff_diag=""
    if ! run_merge_boundary_verifier "$boundary_diag_file" \
      verify_operator_signoff_at_merge_boundary \
      "$repo_full_name" "$pr_number" "$validated_head_sha" "$base_ref_name" \
      "$base_ref_oid" "$validation_discharge_token" "$validation_verdict_ref" \
      "$validation_verdict_fingerprints"; then
      _signoff_diag="$(merge_boundary_diag_summary "$boundary_diag_file")"
      late_blockers+=("operator sign-off re-check failed at the merge boundary: ${_signoff_diag:-the verifier emitted no diagnostic}")
    fi
  fi
  # LAST gate before gh runs: an issue body can be edited while the checks above
  # execute, so the disposition clearance is revalidated here against freshly
  # fetched issue text (hstack#1533). It collects like the gates above so a
  # --check-only run cannot answer would_merge:true where a real merge exits 11.
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
    local _disposition_diag=""
    if ! run_merge_boundary_verifier "$boundary_diag_file" \
      verify_disposition_digests_at_merge_boundary \
      "$repo_full_name" "$pr_number" "$validated_head_sha"; then
      _disposition_diag="$(merge_boundary_diag_summary "$boundary_diag_file")"
      late_blockers+=("disposition digest re-check failed at the merge boundary: ${_disposition_diag:-the verifier emitted no diagnostic}")
      late_blocker_rc=11
    fi
  fi
  # The consumer pre-merge hooks run LAST, against the exact pinned head, on
  # every route: no waiver knob reaches them (see run_consumer_pre_merge_checks).
  # Exit 13 names this refusal distinctly.
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
    local _hooks_diag=""
    if ! run_merge_boundary_verifier "$boundary_diag_file" \
      run_consumer_pre_merge_checks \
      "$repo_full_name" "$pr_number" "$validated_head_sha" "$base_ref_name" \
      "$merge_gate_checks_dir" "$merge_gate_never_waived" "$merge_gate_focus_shed"; then
      _hooks_diag="$(merge_boundary_diag_summary "$boundary_diag_file")"
      # hstack#6181: leave the refusal where the pre-push hook can read it. A
      # record failure is reported, never swallowed, and never changes the refusal.
      python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/pre_merge_refusal.py" record \
        --repo-root "$(git rev-parse --show-toplevel)" --pr "$pr_number" --head "$validated_head_sha" \
        --diag-file "$boundary_diag_file" >&2 \
        || printf 'WARNING: the pre-merge refusal of PR #%s could not be recorded (hstack#6181)\n' "$pr_number" >&2
      late_blockers+=("consumer pre-merge check refused at the merge boundary: ${_hooks_diag:-the hook runner emitted no diagnostic}")
      late_blocker_rc=13
    else
      python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/pre_merge_refusal.py" clear \
        --repo-root "$(git rev-parse --show-toplevel)" --pr "$pr_number" --head "$validated_head_sha" >&2 \
        || printf 'WARNING: the recorded pre-merge refusal of PR #%s could not be cleared (hstack#6181)\n' "$pr_number" >&2
    fi
  fi
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]] && ! run_merge_boundary_verifier \
    "$boundary_diag_file" size_limits_let_through "$pr_number" "$validated_head_sha" "$base_ref_name" "$pr_json"; then
    late_blockers+=("$(merge_boundary_diag_summary "$boundary_diag_file")")
    late_blocker_rc=17
  fi
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]] && ! run_merge_boundary_verifier \
    "$boundary_diag_file" merge_hold_lets_through "$repo_full_name" "$pr_number" "$validated_head_sha"; then
    late_blockers+=("$(merge_boundary_diag_summary "$boundary_diag_file")")
    late_blocker_rc=16
  fi
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]] \
    && ! run_merge_boundary_verifier "$boundary_diag_file" writer_lease_lets_through "$pr_number"; then
    late_blockers+=("$(merge_boundary_diag_summary "$boundary_diag_file")")
    late_blocker_rc=6
  fi
  if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
    local _final_rc=0
    run_merge_boundary_verifier "$boundary_diag_file" \
      final_read_lets_through "$repo_full_name" "$pr_number" "$validated_head_sha" "$base_ref_name" || _final_rc=$?
    if [[ "$_final_rc" -ne 0 ]]; then
      late_blockers+=("$(merge_boundary_diag_summary "$boundary_diag_file")")
      late_blocker_rc="$_final_rc"
    fi
  fi
  if [[ -n "$boundary_diag_file" ]]; then
    rm -f "$boundary_diag_file"
  fi

  # ``--check-only`` stops here, after EVERY gate: exit 0 means a real run would have merged now. The flag only makes
  # this script exit EARLIER, so it relaxes no gate, under ultramerge too (hstack#1588).
  if [[ "$check_only_mode" == "1" ]]; then
    local _validation_held _check_rc=1
    _validation_held="$(printf '%s' "${validation}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("held") or "")')"
    [[ "$late_blocker_rc" != 9 ]] || _validation_held="do-not-merge"
    if [[ "$validation_ok" == "true" && ${#late_blockers[@]} -eq 0 ]]; then
      _check_rc=0
    elif [[ "$_validation_held" == "do-not-merge" ]]; then
      _check_rc=9
    elif [[ ${#late_blockers[@]} -gt 0 ]]; then
      _check_rc="$late_blocker_rc"
    fi
    # Captured to a VARIABLE: a process substitution hides the extractor exit status, and a failed extraction would
    # report "blocked, blockers: []", a refusal without its reasons (hstack#1594).
    local -a _all_blockers=()
    local _blocker_text _blocker_rc=0
    _blocker_text="$(printf '%s' "${validation}" | python3 -c 'import json,sys
for item in json.load(sys.stdin).get("errors") or []:
    print(str(item).replace(chr(10), " "))')" || _blocker_rc=$?
    if [[ "$_blocker_rc" -ne 0 ]]; then
      printf 'ERROR: could not extract the merge blockers for PR #%s (python3 rc=%s). Refusing to report a blocked verdict with an empty blocker list.\n' \
        "$pr_number" "$_blocker_rc" >&2
      exit 1
    fi
    while IFS= read -r _blocker_line; do
      [[ -n "$_blocker_line" ]] && _all_blockers+=("$_blocker_line")
    done <<< "$_blocker_text"
    _all_blockers+=(${late_blockers+"${late_blockers[@]}"})
    # stderr BEFORE the report, because ``emit_check_only_report`` EXITS: the printer further down is unreachable here,
    # and the log would name no cause.
    if [[ "$_check_rc" -ne 0 ]]; then
      printf 'Blocked merge for PR #%s (check-only):\n' "$pr_number" >&2
      local _blocker
      for _blocker in ${_all_blockers+"${_all_blockers[@]}"}; do
        printf -- '- %s\n' "$_blocker" >&2
      done
    fi
    emit_check_only_report "$_check_rc" "$_validation_held" \
      ${_all_blockers+"${_all_blockers[@]}"}
  fi

  if [[ "$validation_ok" != "true" ]]; then
    if [[ "$(printf '%s' "${validation}" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("held", ""))')" == "do-not-merge" ]]; then
      printf '%s\n' "held=do-not-merge"
      printf '%s' "${validation}" | python3 -c 'import json,sys
payload = json.load(sys.stdin)
for item in payload["errors"]:
    print(item, file=sys.stderr)'
      exit 9
    fi
    echo "Blocked merge for PR #${pr_number}." >&2
    printf '%s' "${validation}" | python3 -c 'import json,sys
payload = json.load(sys.stdin)
for item in payload["errors"]:
    print(f"- {item}", file=sys.stderr)'
    exit 1
  fi

  # Set the consumer's ``<PREFIX>_GUARDED_PR_MERGE=1`` (resolved from ``.hstack.yaml``, hstack#333) so its pre-merge
  # guard hook can tell the merge came through this script, and ALWAYS the generic ``GUARDED_PR_MERGE=1`` beside it.
  # The ``gh`` shim that judges a merge is whichever ``.safety-hooks/bin`` sorts FIRST on PATH, often another repo's,
  # which reads its own prefix and the generic name: both mean exactly "this merge came through THIS script".
  local merge_guard_var="${env_var_prefix:+${env_var_prefix}_}GUARDED_PR_MERGE"
  if [[ ${#late_blockers[@]} -gt 0 ]]; then
    echo "Blocked merge for PR #${pr_number} at the final merge boundary." >&2
    [[ "$late_blocker_rc" != 9 ]] || printf '%s\n' "held=do-not-merge"
    exit "$late_blocker_rc"
  fi
  # Route through ``agent-action-audit.sh`` so the originating agent (slug, engine, pid, parent, argv) is logged before
  # gh runs: every agent merges with one account, so the merge commit names none. Direct call where it is missing.
  local audit_script
  audit_script="$(dirname "${BASH_SOURCE[0]}")/agent-action-audit.sh"
  local -a audited=()
  [[ ! -x "$audit_script" ]] || audited=(bash "$audit_script" merge "$pr_number" --)
  # --squash when the caller chose no method: gh refuses to merge without one (hstack#1766). An un-arm is not a merge
  # and gets none. ``${merge_args+...}``: an empty array under ``set -u`` is an error on the bash 3.2 of macOS.
  local merge_is_unarm=0
  if merge_args_disable_auto_unarm ${merge_args+"${merge_args[@]}"}; then
    merge_is_unarm=1
  elif ! merge_args_contain_merge_method ${merge_args+"${merge_args[@]}"}; then
    merge_args+=(--squash)
    printf 'guarded-gh-pr-merge: no merge method among the passthrough args for PR #%s; defaulting to --squash (hstack#1766).\n' \
      "$pr_number" >&2
  fi
  local urgent_lane_reservation=""
  if [[ "$urgent_lane_accepted" == "1" && "$merge_is_unarm" != 1 ]]; then
    # The function exits 1 inside the command substitution; the refusal it printed stands, nothing merges.
    urgent_lane_reservation="$(urgent_lane_reserve "$pr_number" "$repo_full_name" "$base_ref_name" \
      "$base_ref_oid" "$pr_json")" || exit 1
  fi
  local merge_rc=0 merge_said never_again="${HSTACK_GUARDED_MERGE_AGAIN:+this was the second try}"
  [[ -z "$urgent_lane_reservation" ]] || never_again="the urgent lane reserved this merge for the base it read"
  merge_said="$(mktemp)"
  # gh keeps its stdout; its stderr goes to the terminal and to the file.
  { env "${merge_guard_var}=1" GUARDED_PR_MERGE=1 ${audited+"${audited[@]}"} \
    gh pr merge "${pr_number}" "${merge_args[@]}" 2>&1 >&3 3>&- | tee "$merge_said" >&2; } 3>&1 || merge_rc=$?
  if [[ "$merge_is_unarm" == 1 ]]; then
    rm -f "$merge_said"
    exit "$merge_rc"
  fi
  verify_merge_consummated "$repo_full_name" "$pr_number" "$merge_rc" "$validated_head_sha" "$base_ref_name" \
    "$merge_said" "$never_again" "${merge_args[@]}"
  local urgent_lane_audit_rc=0 urgent_lane_scratch=""
  if [[ -n "$urgent_lane_reservation" ]]; then
    urgent_lane_scratch="$(mktemp)"
    urgent_lane_run settle "$pr_number" "$repo_full_name" "$base_ref_name" "$base_ref_oid" "$pr_json" \
      --reservation "$urgent_lane_reservation" --scratch "$urgent_lane_scratch" >&2 || urgent_lane_audit_rc=$?
    rm -f "$urgent_lane_scratch"
  fi
  verify_no_commit_lost_after_merge "$pr_number" "$pr_json" "$validated_head_sha"
  if (( urgent_lane_audit_rc != 0 )); then
    printf 'ERROR: PR #%s MERGED through the urgent lane, but its audit is incomplete (rc=%s, each failed write named above). Write the missing DANGER-LANE MERGE: record by hand. (danger plan row H2)\n' \
      "$pr_number" "$urgent_lane_audit_rc" >&2
    exit 15
  fi
}

# main runs in a subshell so the EXIT trap below survives the function-scoped
# ``trap ... RETURN EXIT`` / ``trap - RETURN EXIT`` pairs inside it (subshells
# do not inherit or clear the parent's EXIT trap), and so an ``exit`` anywhere in
# main still reaches it: this run's private base ref is always deleted.
# Danger plan row H2: the urgent lane's trusted base tree lives in a private
# 0700 directory made HERE, outside main's subshell, so this EXIT trap removes it
# whatever main exits with. Made only when --urgent-lane is among the arguments
# (main still decides whether it is the flag); empty otherwise.
URGENT_LANE_TREE_HOME=""
for _guarded_top_arg in "$@"; do
  if [[ "$_guarded_top_arg" == "--urgent-lane" ]]; then
    URGENT_LANE_TREE_HOME="$(mktemp -d)" || URGENT_LANE_TREE_HOME=""
    [[ -z "$URGENT_LANE_TREE_HOME" ]] || chmod 700 "$URGENT_LANE_TREE_HOME"
    break
  fi
done
cleanup_urgent_lane_tree() {
  [[ -n "$URGENT_LANE_TREE_HOME" && -d "$URGENT_LANE_TREE_HOME" ]] || return 0
  chmod -R u+rwx "$URGENT_LANE_TREE_HOME" \
    || printf 'guarded-gh-pr-merge: WARNING: could not make the urgent lane trusted tree %s writable to remove it\n' "$URGENT_LANE_TREE_HOME" >&2
  rm -rf "$URGENT_LANE_TREE_HOME" \
    || printf 'guarded-gh-pr-merge: WARNING: could not remove the urgent lane trusted tree %s\n' "$URGENT_LANE_TREE_HOME" >&2
}
cleanup_guarded_merge_exit() {
  cleanup_guarded_merge_private_refs
  cleanup_urgent_lane_tree
}
trap cleanup_guarded_merge_exit EXIT
( main "$@" )
