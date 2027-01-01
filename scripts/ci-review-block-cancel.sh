#!/usr/bin/env bash
# ci-review-block-cancel.sh — free runners when agent-review found a
# NON-DEFERRABLE block on the CURRENT head, so a PR that cannot land on this
# commit does not keep burning its remaining heavy test lanes on the shared
# self-hosted Mac.
#
# Made to run as the LAST step of an agent-review job (``if: always()``, AFTER the
# verdict comment is posted). No workflow that hstack renders has that step: a
# repository that wants the cancel adds it to its own workflow. The CI janitor only
# asks for the decision (CI_REVIEW_BLOCK_DECIDE_ONLY=1), to leave such a head
# alone. It reads the latest agent-review verdict comment
# for the current head SHA + the ``ultramerge`` label and cancels the run IFF
# the commit is genuinely non-landable:
#
#     cancel  <=>  DESIGN_CONFLICT > 0
#                  OR (HIGH > 0 AND the `ultramerge` label is ABSENT)
#
# It deliberately does NOT cancel for:
#   * MEDIUM/LOW-only verdicts (HIGH=0) — those DEFER and the parent lands, so
#     the heavy lanes are a landing precondition and MUST complete.
#   * ultramerge + HIGH — HIGHs defer under ultramerge, so the commit is
#     landable and the lanes must complete. (DESIGN_CONFLICT still cancels —
#     ultramerge does not relax it.)
#   * no current-SHA verdict comment yet — never cancel without a verdict.
#
# CONTRACT: fail-OPEN. Any error / missing tool / missing verdict exits 0 and
# cancels nothing, so it can never wrongly kill a CI run. It is purely a
# runner-reclamation optimization; correctness of the block is owned by the
# merge gate, which this never relaxes.
#
# USAGE:  bash ci-review-block-cancel.sh <pr> [--repo <owner/name>]
# ENV:
#   CI_REVIEW_BLOCK_CANCEL_DISABLED=1  skip entirely (exit 0).
#   GH_RUN_ID                          run id to cancel (workflow passes ${{ github.run_id }}).
#   CI_REVIEW_BLOCK_DECIDE_ONLY=1      print "cancel"|"keep" and exit WITHOUT cancelling (tests).
set -uo pipefail

[ "${CI_REVIEW_BLOCK_CANCEL_DISABLED:-0}" = "1" ] && exit 0

PR=""
REPO=""

# Fail-OPEN, but LOUD. A fail-open ``exit 0`` on an ERROR condition (missing
# tool, bad invocation, failed fetch/parse) would silently keep the heavy lanes
# running on a possibly-non-landable HIGH/DESIGN_CONFLICT commit with no trace.
# So EVERY error path emits a ``::warning`` naming the PR/repo + cause first.
# Only DELIBERATE opt-outs (``--help``, the disable flag) and genuine "no data
# yet" exits (no head SHA / no current-SHA verdict) stay quiet — those are normal.
# Defined up-front so arg/tool validation below can warn too: ``_repo_label``
# tolerates an unset REPO and ``_failopen_warn`` an unset PR.
_repo_label() { [ -n "$REPO" ] && printf '%s' "$REPO" || printf '(current repo)'; }
_failopen_warn() {
  echo "::warning::ci-review-block-cancel: $* (PR #${PR:-?}, repo $(_repo_label)). Fail-open: not cancelling; heavy lanes keep running even if this commit is non-landable." >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) REPO="${2:-}"; shift 2 || { _failopen_warn "--repo given without a value"; exit 0; } ;;
    --repo=*) REPO="${1#--repo=}"; shift ;;
    -h|--help) grep -E '^# ' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) [ -z "$PR" ] && PR="$1"; shift ;;
  esac
done

# A numeric PR is required; anything else is a wiring bug (fail-open, but loud).
case "$PR" in
  ''|*[!0-9]*) _failopen_warn "no numeric PR-number argument (got '${PR}')"; exit 0 ;;
esac
command -v gh >/dev/null 2>&1 || { _failopen_warn "required tool 'gh' not on PATH"; exit 0; }
command -v jq >/dev/null 2>&1 || { _failopen_warn "required tool 'jq' not on PATH"; exit 0; }

repo_args=()
[ -n "$REPO" ] && repo_args=(--repo "$REPO")
# NOTE the ``${arr[@]+"${arr[@]}"}`` expansion at every call site: a bare
# "${repo_args[@]}" on an EMPTY array raises "unbound variable" under macOS
# /bin/bash 3.2 with ``set -u``, which would break the fail-open contract when
# the helper is invoked without --repo. The ``+`` form expands to nothing when
# unset/empty and to the quoted elements otherwise.

_gh_view() {  # $1 = --json field list; echoes JSON on success, else warns + returns 1.
  local fields="$1" out err rc
  err="$(mktemp 2>/dev/null || echo "/tmp/ci-review-block-cancel.gh.$$")"
  out="$(gh pr view "$PR" ${repo_args[@]+"${repo_args[@]}"} --json "$fields" 2>"$err")"; rc=$?
  if [ "$rc" -ne 0 ]; then
    _failopen_warn "'gh pr view --json ${fields}' failed — $(cat "$err" 2>/dev/null)"
    rm -f "$err" 2>/dev/null || true
    return 1
  fi
  rm -f "$err" 2>/dev/null || true
  printf '%s' "$out"
}

# Scratch file for capturing jq's stderr on a parse failure, so the fail-open
# warnings below name the ACTUAL jq error (a malformed array, an unexpected
# type) instead of a generic "malformed gh output". A shell variable assigned
# inside ``x="$(… | jq …)"`` cannot escape the command-substitution subshell,
# but a parent-created file written via ``2>"$_jqerr"`` IS readable here once the
# substitution returns. Reused across the three sequential parses below; each
# reads it immediately on its own failure branch, so it only ever holds the
# most-recent jq's stderr.
_jqerr="$(mktemp 2>/dev/null || echo "/tmp/ci-review-block-cancel.jqerr.$$")"
trap 'rm -f "$_jqerr" 2>/dev/null || true' EXIT

# Current head SHA + ultramerge label.
pr_json="$(_gh_view headRefOid,labels)" || exit 0
head_sha="$(printf '%s' "$pr_json" | jq -r '.headRefOid // empty' 2>"$_jqerr")" \
  || { _failopen_warn "could not parse headRefOid from PR JSON — $(cat "$_jqerr" 2>/dev/null)"; exit 0; }
[ -n "$head_sha" ] || exit 0   # PR has no head SHA (no data, not an error) → quiet
# A parse FAILURE here (jq rc≠0) is the LAST error path, and it must default
# fail-open-CORRECT: an undeterminable label state must never ESCALATE a HIGH
# into a cancel, so warn and assume ultramerge PRESENT (HIGHs then defer → no
# cancel). The normal "no ultramerge label" case still resolves to a clean jq
# ``false`` below — only a genuine error (a malformed labels array) takes the
# default. (gh never emits one, so this is belt-and-suspenders, but it keeps the
# whole helper's error handling loud + fail-open-correct.)
ultramerge="$(printf '%s' "$pr_json" | jq -r 'any(.labels[]?; .name == "ultramerge")' 2>"$_jqerr")" \
  || { _failopen_warn "could not parse labels for the ultramerge gate ($(cat "$_jqerr" 2>/dev/null)); assuming ultramerge PRESENT to avoid a wrong-cancel"; ultramerge="true"; }
[ "$ultramerge" = "true" ] || ultramerge="false"

# Latest agent-review verdict comment whose ``**SHA:**`` matches the current
# head (re-reviews append; ``last`` takes the newest). A verdict for an OLDER
# SHA must never trigger a cancel of the current run.
comments="$(_gh_view comments)" || exit 0
# Match the AUTHORITATIVE merge gate's rigor (guarded-gh-pr-merge.sh): only a
# canonical agent-review summary comment — posted BY the agent-review bot
# (author ∈ AGENT_REVIEW_BOT_LOGINS) AND starting with ``## Agent Review`` — for
# the CURRENT head SHA counts. The author filter mirrors the gate's
# ``_is_agent_review_comment``: without it a write-access user could post a
# spoofed ``## Agent Review`` body with ``### HIGH (1)`` and force a wrong-cancel
# of a clean run (hstack#1241). Pick the NEWEST by ``createdAt`` (a re-review
# appends, and array position is not a guaranteed ordering) so a superseded
# earlier verdict for the same SHA never drives the decision.
verdict_body="$(printf '%s' "$comments" | jq -r --arg sha "$head_sha" '
    [ .comments[]
      # author ∈ {github-actions[bot], github-actions} — mirrors
      # AGENT_REVIEW_BOT_LOGINS in guarded-gh-pr-merge.sh; keep in sync.
      | select(.author.login == "github-actions[bot]" or .author.login == "github-actions")
      | select(.body | startswith("## Agent Review"))
      | select(.body | test("\\*\\*SHA:\\*\\*\\s+`" + $sha + "`"))
      | select(.body | test("### HIGH \\(")) ]
    | sort_by(.createdAt) | last | .body // empty' 2>"$_jqerr")" \
  || { _failopen_warn "could not parse verdict comments — $(cat "$_jqerr" 2>/dev/null)"; exit 0; }
[ -n "$verdict_body" ] || exit 0   # no current-SHA verdict → never cancel

# Extract the N from a real ``### <SECTION> (N)`` section HEADER; default 0 when
# absent. The ``^`` anchor is load-bearing: a section header starts at column 0,
# whereas a summary / infra-diagnostic / finding-bullet that merely MENTIONS e.g.
# ``### HIGH (3)`` carries it INLINE (after ``**…:**`` or ``- `` or mid-prose), so
# an unanchored scan + ``head -1`` could read that inline number and wrongly
# cancel a clean PASS run. This matches the merge gate's own ``^### HIGH \(N\)``
# rigor (guarded-gh-pr-merge.sh HIGH_HEADER_RE), the authority on block detection.
_count() {
  local n
  local header
  # Herestrings + ``grep -m 1``, never ``| head -1``: ``head -1`` exits after the
  # first line, so the producer dies of SIGPIPE and pipefail promotes 141 over
  # head's own 0. Here that would leave ``n`` EMPTY, the ``case`` below would
  # normalise it to 0, and a blocking HIGH/DESIGN_CONFLICT verdict would silently
  # read as "no block" — the run would keep burning lanes it can never land with
  # (hstack CI 96957373263).
  # ``|| true`` would be wrong here: grep answers 1 for "no match" but >1 for a
  # real execution/I-O failure, and collapsing the two would turn a grep that
  # could not READ the body into a confident "section absent" — i.e. a blocking
  # verdict counted as zero, silently keeping a run that can never land. Only
  # rc=1 is an absence; anything else is reported and still fails open, which is
  # this script's standing direction (it never cancels on doubt).
  local rc
  header="$(grep -m 1 -oE "^### $1 \\([0-9]+\\)" <<<"$verdict_body")" || rc=$?
  if [ "${rc:-0}" -gt 1 ]; then
    _failopen_warn "grep failed (exit ${rc}) while reading the '$1' section header"
    echo 0
    return 0
  fi
  rc=0
  n="$(grep -m 1 -oE '[0-9]+' <<<"$header")" || rc=$?
  if [ "${rc:-0}" -gt 1 ]; then
    _failopen_warn "grep failed (exit ${rc}) while reading the '$1' count"
    echo 0
    return 0
  fi
  case "$n" in ''|*[!0-9]*) echo 0 ;; *) echo "$n" ;; esac
}
high="$(_count HIGH)"
dc="$(_count DESIGN_CONFLICT)"

decision="keep"
reason=""
if [ "$dc" -gt 0 ]; then
  decision="cancel"
  reason="DESIGN_CONFLICT=${dc} (user-decision block; not relaxed by ultramerge)"
elif [ "$high" -gt 0 ] && [ "$ultramerge" != "true" ]; then
  decision="cancel"
  reason="HIGH=${high} with no ultramerge label (non-deferrable merge block)"
fi

if [ "${CI_REVIEW_BLOCK_DECIDE_ONLY:-0}" = "1" ]; then
  echo "$decision"
  exit 0
fi

if [ "$decision" = "cancel" ]; then
  echo "::error title=CI cancelled — agent-review found a blocking finding::PR #${PR} cannot land on this commit (${reason}). Cancelling the run to free sibling self-hosted runners; the heavy lanes will show 'cancelled' as a SIDE EFFECT — fix the blocking finding and push again to re-run CI."
  {
    printf '## CI cancelled — agent-review block\n\n'
    printf 'PR #%s cannot land on this commit: **%s**. The run was cancelled to free sibling self-hosted runners. Other lanes show **cancelled** as a side effect; fix the blocking finding and re-push.\n' "$PR" "$reason"
  } >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
  # Surface a cancel failure LOUDLY (empty GH_RUN_ID, missing actions:write,
  # API/network error): the ::error above already told the operator the run
  # WOULD be cancelled, so a silent failure here leaves the heavy lanes running
  # with no diagnostic. Still fail-open (no exit) — a failed cancel must not
  # fail the agent-review step.
  cerr="$(mktemp 2>/dev/null || echo /tmp/ci-review-block-cancel.$$)"
  if ! gh run cancel "${GH_RUN_ID:-}" ${repo_args[@]+"${repo_args[@]}"} 2>"$cerr"; then
    echo "::warning::ci-review-block-cancel: 'gh run cancel' FAILED for run '${GH_RUN_ID:-}' — $(cat "$cerr" 2>/dev/null). The heavy lanes may keep running on a non-landable commit; check the agent-review job's actions:write permission and GH_RUN_ID." >&2
  fi
  rm -f "$cerr" 2>/dev/null || true
fi
exit 0
