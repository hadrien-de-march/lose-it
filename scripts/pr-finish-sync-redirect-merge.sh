#!/usr/bin/env bash
# pr-finish-sync-redirect-merge.sh — finish-merge an HStack sync
# propagation PR whose Agent Review surfaced only canonical-byte
# (REDIRECT_TO_HSTACK) candidates.
#
# Context. A consumer "hstack sync" PR changes only managed/canonical
# bytes that were already PR-reviewed upstream in hstack. The
# consumer-side Agent PR Review scopes findings on those bytes into a
# non-blocking ``### REDIRECT_TO_HSTACK`` section instead of the
# verdict (so the canonical defects do NOT block the consumer). But
# ``guarded-gh-pr-merge.sh`` deliberately REFUSES to merge such a
# propagation PR until those candidates have been filed upstream and a
# top-level ``HStack sync Agent Review redirected to hstack#<N>`` audit
# comment cites the verified hstack issues (branch (c) of the
# guarded-merge sync exemption). Filing the issues + posting that audit
# comment is exactly what ``hstack-sync-review-feedback.py`` already
# does — but nothing automated ran it, so propagation PRs stalled
# waiting for a manual operator step (the operator had to run the
# feedback helper by hand, then merge).
#
# This script closes that gap. Given a sync-propagation PR it:
#   1. Runs ``hstack-sync-review-feedback.py`` to append the
#      REDIRECT_TO_HSTACK candidates to the ONE open canonical-findings
#      tracker (sync_redirect_tracker.py; idempotent — a rerun
#      for the same PR head appends nothing) and post the
#      ``HStack sync Agent Review redirected to hstack#<N>`` audit
#      comment. No-op when the current-SHA review has no redirect
#      findings (the helper exits 0 without posting anything).
#   2. Merges via ``guarded-gh-pr-merge.sh``, whose sync exemption now
#      sees the audit comment + verified issues and allows the merge.
#      For a cross-org consumer it first exports
#      ``HSTACK_REVIEW_VERIFY_TOKEN`` (the account step 1 filed with), so
#      the gate can read the issues it verifies (hstack#4175).
#
# Eligibility — a sync title OR the ``hstack-sync`` label, with only
# canonical (redirect) findings — is enforced by
# ``guarded-gh-pr-merge.sh`` itself. This wrapper is fail-OPEN on
# detection (it always runs the idempotent, self-skipping feedback
# step) but fail-CLOSED on the merge: the actual go/no-go is delegated
# to the guarded-merge gate. A PR with real HIGH/MEDIUM/DESIGN_CONFLICT
# findings is refused by guarded-merge regardless of this wrapper.
#
# Set ``HSTACK_SYNC_AUTO_REDIRECT_DISABLED=1`` to SKIP the upstream
# filing step (the operator files the issues + posts the audit comment
# manually); the guarded-merge step still runs and enforces the gate.
#
# Exit codes:
#   0 — merged, or ``--dry-run`` preview printed.
#   1 — usage / invocation error.
#   2 — the redirect-feedback step failed (could not file the hstack
#       issues or post the audit comment), or the account that reads
#       hstack issues could not be resolved; the merge is NOT attempted.
#   * — any OTHER non-zero code is propagated verbatim from
#       ``guarded-gh-pr-merge.sh`` (e.g. the gate refused the merge
#       because the PR has real findings or the audit comment is still
#       missing). Surface to the operator — do not bypass.

set -euo pipefail

usage() {
  cat >&2 <<'USAGE'
Usage: pr-finish-sync-redirect-merge.sh <PR_NUMBER> [--repo <owner/repo>]
                                                    [--hstack-repo <owner/repo>]
                                                    [--dry-run]
                                                    [-- <gh pr merge args...>]

File an HStack sync propagation PR's REDIRECT_TO_HSTACK canonical-bug
candidates upstream (via hstack-sync-review-feedback.py), then merge it
via guarded-gh-pr-merge.sh.

--repo is optional: when omitted it is derived from the consumer
checkout this script lives in (gh repo view from the script's repo
root); when given it must match that checkout.

Set HSTACK_SYNC_AUTO_REDIRECT_DISABLED=1 to skip the upstream-filing
step (operator files manually); the guarded-merge gate still runs.

Exit codes: 0=merged-or-dry-run 1=usage 2=redirect-feedback-failed
            or hstack issue reader unresolved
            *=propagated from guarded-gh-pr-merge.sh
            (14 = merged, but commits pushed during the merge were lost)
USAGE
  exit 1
}

PR=""
REPO=""
HSTACK_REPO=""
DRY_RUN=0
MERGE_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --hstack-repo) HSTACK_REPO="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --) shift; MERGE_ARGS+=("$@"); break ;;
    --help|-h) usage ;;
    -*) echo "pr-finish-sync-redirect-merge: unknown flag $1" >&2; usage ;;
    *)
      if [[ -z "$PR" ]]; then
        PR="$1"; shift
      else
        echo "pr-finish-sync-redirect-merge: unexpected positional argument '$1'" >&2
        usage
      fi
      ;;
  esac
done

[[ -n "$PR" ]] || usage
[[ "$PR" =~ ^[0-9]+$ ]] || {
  echo "pr-finish-sync-redirect-merge: PR must be a number, got '$PR'" >&2
  usage
}

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$here/.." && pwd)"

# Print the consumer checkout's owner/repo slug (gh repo view from
# $repo_root) on stdout. $1 is the human context interpolated into the
# fail-loud error messages (e.g. "validating --repo 'X'" or "deriving
# --repo"). Exits 1 — loudly, naming $repo_root, the observed rc and
# gh's stderr — when gh fails or returns an empty nameWithOwner.
resolve_checkout_repo() {
  local context="$1"
  local current_repo repo_view_stderr_file repo_view_stderr repo_view_rc
  repo_view_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/pr_finish_sync_repo_view_stderr.$$")"
  set +e
  current_repo="$(cd "$repo_root" && gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>"$repo_view_stderr_file")"
  repo_view_rc=$?
  set -e
  repo_view_stderr="$(cat "$repo_view_stderr_file" 2>/dev/null || true)"
  rm -f "$repo_view_stderr_file"
  if [[ "$repo_view_rc" -ne 0 ]]; then
    echo "pr-finish-sync-redirect-merge: gh repo view failed while $context from $repo_root (rc=$repo_view_rc)." >&2
    if [[ -n "$repo_view_stderr" ]]; then
      printf '%s\n' "$repo_view_stderr" | sed 's/^/  gh stderr: /' >&2
    fi
    exit 1
  fi
  if [[ -z "$current_repo" ]]; then
    echo "pr-finish-sync-redirect-merge: gh repo view returned an empty nameWithOwner while $context from $repo_root." >&2
    exit 1
  fi
  printf '%s\n' "$current_repo"
}

validate_repo_arg() {
  local expected="$1"
  local current_repo
  current_repo="$(resolve_checkout_repo "validating --repo '$expected'")"
  if [[ "$current_repo" != "$expected" ]]; then
    echo "pr-finish-sync-redirect-merge: --repo '$expected' does not match current checkout '$current_repo' at $repo_root." >&2
    exit 1
  fi
}

if [[ -n "$REPO" ]]; then
  validate_repo_arg "$REPO"
else
  # hstack-sync-review-feedback.py hard-requires --repo for a bare PR
  # number, so the documented no-flag invocation must derive it here
  # (mirrors how guarded-gh-pr-merge.sh resolves its repo). set -e
  # propagates the resolver's loud exit 1 out of the substitution.
  REPO="$(resolve_checkout_repo "deriving --repo")"
fi

# 1. File the REDIRECT_TO_HSTACK candidates upstream + post the audit
#    comment. Idempotent and self-skipping (the helper exits 0 without
#    posting when the current-SHA review has no redirect findings).
#    Skipped when the operator opts out via the env knob, or when the
#    feedback helper is absent (e.g. running inside hstack itself, which
#    is the canonical source and has no parent to redirect to).
if [[ "${HSTACK_SYNC_AUTO_REDIRECT_DISABLED:-}" == "1" ]]; then
  echo "pr-finish-sync-redirect-merge: HSTACK_SYNC_AUTO_REDIRECT_DISABLED=1 — skipping the upstream-filing step (operator files manually); still running the guarded-merge gate." >&2
else
  feedback_script="$here/hstack-sync-review-feedback.py"
  if [[ ! -f "$feedback_script" ]]; then
    echo "pr-finish-sync-redirect-merge: no hstack-sync-review-feedback.py beside this script ($feedback_script); skipping the upstream-filing step (expected when running inside hstack itself)." >&2
  else
    # $REPO is always non-empty here (validated or derived above); the
    # helper hard-requires --repo for a bare PR number, so pass it
    # unconditionally.
    feedback_args=("$PR" --repo "$REPO")
    [[ -n "$HSTACK_REPO" ]] && feedback_args+=(--hstack-repo "$HSTACK_REPO")
    [[ "$DRY_RUN" == "1" ]] && feedback_args+=(--dry-run)
    if ! (cd "$repo_root" && python3 "$feedback_script" "${feedback_args[@]}"); then
      echo "pr-finish-sync-redirect-merge: hstack-sync-review-feedback.py failed for PR #$PR — refusing to merge until the canonical findings are filed upstream." >&2
      exit 2
    fi
  fi
fi

# 2. Merge via the guarded gate. Its sync exemption (branch (c))
#    recognizes the sync title OR the ``hstack-sync`` label and, with
#    the audit comment now posted, allows the merge. A PR with real
#    HIGH/MEDIUM/DESIGN_CONFLICT findings is still refused here.
guarded_script="$here/guarded-gh-pr-merge.sh"
if [[ ! -f "$guarded_script" ]]; then
  echo "pr-finish-sync-redirect-merge: cannot locate guarded-gh-pr-merge.sh at $guarded_script" >&2
  exit 1
fi

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[--dry-run] would run from $repo_root: bash $guarded_script $PR ${MERGE_ARGS[*]+${MERGE_ARGS[*]}}"
  exit 0
fi

# 3. The gate reads the cited hstack issues with HSTACK_REVIEW_VERIFY_TOKEN
#    when set, else with the ambient token, which a cross-org consumer's
#    account cannot use on the private hstack repo: the issue step 1 just
#    filed then reads as missing and the gate refuses (hstack#4175). Resolve
#    it from the same fleet map step 1 used, unless the caller set it. The
#    helper prints nothing when the consumer's own account can read hstack.
gh_helper="$here/sync_review_feedback_gh.py"
if [[ -z "${HSTACK_REVIEW_VERIFY_TOKEN:-}" && -f "$gh_helper" ]]; then
  verify_args=(verify-token "$REPO")
  [[ -n "$HSTACK_REPO" ]] && verify_args+=("$HSTACK_REPO")
  if ! verify_token="$(cd "$repo_root" && python3 "$gh_helper" "${verify_args[@]}")"; then
    echo "pr-finish-sync-redirect-merge: cannot resolve the gh account that reads hstack issues for $REPO (reason above); log that account in, or set HSTACK_REVIEW_VERIFY_TOKEN to a token that can read them. Refusing before the guarded merge runs." >&2
    exit 2
  fi
  if [[ -n "$verify_token" ]]; then
    export HSTACK_REVIEW_VERIFY_TOKEN="$verify_token"
  fi
fi

cd "$repo_root"
exec bash "$guarded_script" "$PR" "${MERGE_ARGS[@]}"
