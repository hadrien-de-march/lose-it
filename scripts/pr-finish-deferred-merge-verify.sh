# shellcheck shell=bash
# pr-finish-deferred-merge.sh, part 1 of 2 (verify). Sourced by pr-finish-deferred-merge.sh in file order (split for
# the size cap, #1489): it runs in that script's shell, after the parts before it. Not executable on its own.

DRY_RUN=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --lease-repo-root) LEASE_REPO_ROOT="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help|-h) usage ;;
    -*) echo "pr-finish-deferred-merge: unknown flag $1" >&2; usage ;;
    *)
      if [[ -n "$PR" ]]; then
        echo "pr-finish-deferred-merge: multiple PR numbers given ($PR, $1)" >&2
        usage
      fi
      PR="$1"
      shift
      ;;
  esac
done

[[ -n "$PR" ]] || usage
if ! [[ "$PR" =~ ^[0-9]+$ ]]; then
  echo "pr-finish-deferred-merge: PR must be a positive integer (got: $PR)" >&2
  exit 1
fi

if [[ -z "$REPO" ]]; then
  REPO="$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || true)"
  if [[ -z "$REPO" ]]; then
    echo "pr-finish-deferred-merge: --repo not given and cannot detect current repo via gh." >&2
    exit 1
  fi
fi

# Step 0: PR must be OPEN. Anything else is "nothing to do".
# Distinguish "PR not OPEN" (idempotent no-action) from "gh pr view
# failed" (rate limit / auth / network) — the latter MUST surface
# loudly so the daemon/recovery log shows the actual blocking cause
# instead of silently logging "no action". (hstack#760 follow-up
# MEDIUM.)
state_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/state_stderr.$$")"
set +e
state="$(gh pr view "$PR" --repo "$REPO" --json state --jq '.state' 2>"$state_stderr_file")"
state_rc=$?
set -e
state_stderr="$(cat "$state_stderr_file" 2>/dev/null || true)"
rm -f "$state_stderr_file"
if [[ "$state_rc" -ne 0 ]]; then
  echo "pr-finish-deferred-merge: failed to fetch PR #$PR state (gh exit $state_rc): ${state_stderr}" >&2
  exit 1
fi
if [[ -z "$state" ]]; then
  echo "pr-finish-deferred-merge: gh pr view returned empty state for PR #$PR — refusing to no-op." >&2
  exit 1
fi
if [[ "$state" != "OPEN" ]]; then
  echo "pr-finish-deferred-merge: PR #$PR is $state — no action (idempotent)."
  exit 0
fi

head_sha_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/head_sha_stderr.$$")"
set +e
head_sha="$(gh pr view "$PR" --repo "$REPO" --json headRefOid --jq '.headRefOid' 2>"$head_sha_stderr_file")"
head_sha_rc=$?
set -e
head_sha_stderr="$(cat "$head_sha_stderr_file" 2>/dev/null || true)"
rm -f "$head_sha_stderr_file"
if [[ "$head_sha_rc" -ne 0 ]]; then
  echo "pr-finish-deferred-merge: failed to fetch head SHA for PR #$PR (gh exit $head_sha_rc): ${head_sha_stderr}" >&2
  exit 1
fi
if [[ -z "$head_sha" ]]; then
  echo "pr-finish-deferred-merge: gh pr view returned empty headRefOid for PR #$PR — refusing to no-op." >&2
  exit 1
fi

# Step 1: find the most recent canonical deferral comment for the
# current head SHA. We match three severity shapes in BOTH the issue
# form (canonical, A1b) and the legacy PR form. The ``(issue )?`` group
# keeps the match additive/backward-compatible:
#   * ``MEDIUMs deferred to [issue ]#N``               (Rule 3 deferral)
#   * ``HIGHs deferred (ultramerge) to [issue ]#N``    (ultramerge HIGH defer)
#   * ``findings deferred (ultramerge) to [issue ]#N`` (ultramerge mixed)
#
# The defer comment is posted by a same-host actor right after the
# verdict for the current commit — we additionally require the
# comment to MENTION the current head SHA so a stale defer (from a
# prior force-push) is not honored.
defer_summary="$(gh pr view "$PR" --repo "$REPO" --json comments --jq "
  .comments
  | map(select(.body | test(\"^(MEDIUMs deferred to (issue )?#|HIGHs deferred \\\\(ultramerge\\\\) to (issue )?#|findings deferred \\\\(ultramerge\\\\) to (issue )?#)\")))
  | map(select(.body | contains(\"$head_sha\")))
  | sort_by(.createdAt)
  | last
  | if . == null then empty else .body[0:160] end
")"

if [[ -z "$defer_summary" ]]; then
  echo "pr-finish-deferred-merge: PR #$PR has no canonical deferral comment referencing current head $head_sha — no action."
  exit 0
fi

# Extract the deferral target number from the first line.
# Pipe-free by construction: a ``producer | early-exiting consumer``
# pipeline (``| head -1``, ``| grep -q``) lets the consumer exit before the
# producer's write completes, so the producer dies of SIGPIPE and
# ``set -o pipefail`` promotes 141 over the consumer's own 0. Under
# ``set -e`` that kills this script with rc=141 and NO diagnostic; inside an
# ``if`` condition it silently INVERTS the test (a real match reads as
# no-match). Measured on the CI Mac under 8-way load: 17/48000 runs of
# ``printf '%s' "$s" | head -1`` on a 160-BYTE payload returned
# ``PIPESTATUS=141 0`` — the size of the payload is irrelevant, only the
# consumer's early exit is. hstack CI job 96957373263 hit exactly this here.
defer_first_line="${defer_summary%%$'\n'*}"
# FIRST ``#N`` on the line, and only the first. ``grep -m 1 -oE`` is NOT that:
# ``-m 1`` stops after the first matching LINE while ``-o`` still prints every
# match ON it, so ``... to #123 (tracking #456)`` yielded ``123\n456`` and the
# malformed value reached ``gh``, blocking a deferral the old
# ``| head -1`` pipeline parsed correctly as 123. The bash regex takes the
# leftmost match by definition, forks nothing, and -- being pipe-free -- keeps
# the SIGPIPE property this file is being fixed for.
followup_pr=""
if [[ "$defer_first_line" =~ \#([0-9]+) ]]; then
  followup_pr="${BASH_REMATCH[1]}"
fi
if [[ -z "$followup_pr" ]]; then
  echo "pr-finish-deferred-merge: PR #$PR has a deferral comment but the target number could not be parsed:" >&2
  echo "  defer first line: $defer_first_line" >&2
  exit 3
fi

# Determine whether the deferral target is a tracking ISSUE (canonical
# A1b form, first line contains ``to issue #``) or a legacy follow-up PR
# (``to #``). They are verified through different gh endpoints with
# different acceptable terminal states.
if grep -qE '^[A-Za-z]+ deferred (\(ultramerge\) )?to issue #[0-9]+' <<<"$defer_first_line"; then
  defer_target_kind="issue"
else
  defer_target_kind="pr"
fi

# Step 2: verify the cross-linked target exists and is in an acceptable
# state. Surface gh failures loudly: an auth/rate-limit/network error
# MUST NOT be conflated with "target is missing" — that would print a
# misleading "inconsistent deferral" diagnostic and hide the real
# blocking cause from the recovery log. (hstack#760 follow-up MEDIUM
# round 3.)
followup_state_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/followup_state_stderr.$$")"
set +e
if [[ "$defer_target_kind" == "issue" ]]; then
  # Issue form: accept OPEN or CLOSED (CLOSED = the real-fix PR
  # auto-produced by a follow-up PR already landed and closed the issue).
  followup_state="$(gh issue view "$followup_pr" --repo "$REPO" --json state --jq '.state' 2>"$followup_state_stderr_file")"
else
  # Legacy PR form: accept OPEN or MERGED.
  followup_state="$(gh pr view "$followup_pr" --repo "$REPO" --json state --jq '.state' 2>"$followup_state_stderr_file")"
fi
followup_state_rc=$?
set -e
followup_state_stderr="$(cat "$followup_state_stderr_file" 2>/dev/null || true)"
rm -f "$followup_state_stderr_file"
if [[ "$followup_state_rc" -ne 0 ]]; then
  # gh exited non-zero. Two cases:
  #   (a) the target doesn't exist (HTTP 404) — surface as MISSING to
  #       feed the inconsistent-state branch below.
  #   (b) any other failure (auth, rate-limit, network) — refuse to
  #       no-op and surface the gh stderr.
  if grep -qiE 'Could not resolve to (a PullRequest|an Issue|a Discussion)|HTTP 404|not found' <<<"$followup_state_stderr"; then
    followup_state="MISSING"
  else
    echo "pr-finish-deferred-merge: failed to fetch deferral target ${defer_target_kind} #$followup_pr state (gh exit $followup_state_rc): ${followup_state_stderr}" >&2
    exit 1
  fi
fi
if [[ -z "$followup_state" ]]; then
  echo "pr-finish-deferred-merge: gh returned empty state for deferral target ${defer_target_kind} #$followup_pr — refusing to merge parent." >&2
  exit 1
fi
if [[ "$defer_target_kind" == "issue" ]]; then
  case "$followup_state" in
    OPEN|CLOSED)
      # CLOSED is terminal-success: the real-fix PR closed the issue.
      ;;
    MISSING)
      echo "pr-finish-deferred-merge: PR #$PR defers to tracking issue #$followup_pr which is MISSING (404) — inconsistent state, refusing to merge parent without operator review." >&2
      echo "  defer first line: $defer_first_line" >&2
      exit 3
      ;;
    *)
      echo "pr-finish-deferred-merge: PR #$PR defers to tracking issue #$followup_pr in unrecognised state $followup_state — refusing to merge." >&2
      exit 3
      ;;
  esac
  # The tracking issue MUST carry the ``deferred-medium`` label (or the legacy
  # ``codex:fix`` label during the rename migration window, hstack#1480): the
  # label is the merge-gate tracking marker. A cross-link to an unlabelled
  # (malformed/hand-written) issue would otherwise let the parent merge while the
  # deferral stays untracked — refuse it, mirroring
  # guarded-gh-pr-merge.sh::_verify_deferral_target (hstack#1104 agent-review
  # MEDIUM). Medium-defer is codex-free (2026-07-21): the OPEN tracker is the
  # whole artifact; the finding is resolved by a normal follow-up PR.
  followup_labels_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/followup_labels_stderr.$$")"
  set +e
  followup_has_codex_fix="$(gh issue view "$followup_pr" --repo "$REPO" --json labels \
    --jq '[.labels[].name] | (index("deferred-medium") // index("codex:fix")) | if . == null then "no" else "yes" end' \
    2>"$followup_labels_stderr_file")"
  followup_labels_rc=$?
  set -e
  followup_labels_stderr="$(cat "$followup_labels_stderr_file" 2>/dev/null || true)"
  rm -f "$followup_labels_stderr_file"
  if [[ "$followup_labels_rc" -ne 0 ]]; then
    echo "pr-finish-deferred-merge: failed to fetch deferral tracking issue #$followup_pr labels (gh exit $followup_labels_rc): ${followup_labels_stderr}" >&2
    exit 1
  fi
  if [[ "$followup_has_codex_fix" != "yes" ]]; then
    echo "pr-finish-deferred-merge: PR #$PR defers to tracking issue #$followup_pr which does NOT carry the 'deferred-medium' label — the label is the merge-gate tracking marker (medium-defer is codex-free; the finding is resolved by a manual follow-up PR, not an auto-fixer), so an unlabelled cross-link leaves the deferral untracked; refusing to merge parent without operator review." >&2
    echo "  defer first line: $defer_first_line" >&2
    exit 3
  fi
else
  case "$followup_state" in
    OPEN|MERGED)
      ;;
    CLOSED|MISSING)
      echo "pr-finish-deferred-merge: PR #$PR defers to #$followup_pr which is $followup_state — inconsistent state, refusing to merge parent without operator review." >&2
      echo "  defer first line: $defer_first_line" >&2
      exit 3
      ;;
    *)
      echo "pr-finish-deferred-merge: PR #$PR defers to #$followup_pr in unrecognised state $followup_state — refusing to merge." >&2
      exit 3
      ;;
  esac
fi

# Step 3: preflight gate. Tests + verdict + no concurrent lease.
preflight_script="$(dirname "${BASH_SOURCE[0]}")/pr-merge-preflight.sh"
if [[ ! -x "$preflight_script" ]]; then
  echo "pr-finish-deferred-merge: cannot locate preflight script at $preflight_script" >&2
  exit 1
fi

preflight_args=("$PR" "--repo" "$REPO")
