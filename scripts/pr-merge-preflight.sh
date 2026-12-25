#!/usr/bin/env bash
# pr-merge-preflight.sh — validate pre-merge preconditions for a PR.
#
# Canonical implementation of CLAUDE.md's "Pre-merge preconditions"
# rule. Any agent or operator about to invoke ``gh pr merge`` must
# run this script first. The script returns rc=0 ONLY when:
#
#   1. Every required status check on the current head SHA is
#      COMPLETED with conclusion SUCCESS or SKIPPED. NO IN_PROGRESS,
#      QUEUED, PENDING, FAILURE, CANCELLED, TIMED_OUT, or
#      ACTION_REQUIRED. (SKIPPED is allowed because lane-selectors
#      legitimately skip irrelevant jobs.)
#
#   2. The Agent PR Review workflow has produced a verdict comment
#      whose ``**SHA:** `<sha>``` line names the CURRENT head SHA.
#      Verdict conclusion can be PASS or FAIL — both are acceptable
#      because the downstream rules (CLAUDE.md Rules 1-3, ultramerge)
#      decide whether the verdict ALLOWS merge. The precondition is
#      only that the review actually RAN on the commit being merged.
#
#   3. The Agent PR Review check itself is COMPLETED (not
#      IN_PROGRESS, QUEUED, or absent). A conclusion of SKIPPED is
#      a precondition FAILURE because it means the review did not
#      run on this commit (typically because the ``ci`` aggregate
#      was still pending when GitHub computed the agent-review job's
#      ``if`` gate).
#
# Applies to PASS, FAIL, AND ultramerge merges alike. Ultramerge
# relaxes ONLY CLAUDE.md Rule 1 (the HIGH-finding merge block); it
# does NOT waive these preconditions. Merging without a current-SHA
# verdict — whether via UI before the workflow fires, after a
# SKIPPED review job, or by racing CI — is a precondition violation
# regardless of the eventual verdict.
#
# Origin:
#   * QTP #2283 — user merged 90 seconds after the last push,
#     before agent-review could start; verdict landed post-merge
#     as MEDIUM-only-FAIL. Required tests and the agent-review
#     check were still IN_PROGRESS at merge time.
#   * Today's agent-side incident: agent merged a PR with CI green
#     but the Agent PR Review check still IN_PROGRESS, justified
#     as "merge-after-CI flow". Same shape.
#
# Exit codes:
#   0 — all preconditions met; safe to invoke ``gh pr merge``.
#   1 — usage / invocation error.
#   2 — at least one required status check is NOT terminal-and-OK
#       (any of: IN_PROGRESS, QUEUED, PENDING, FAILURE, CANCELLED,
#       TIMED_OUT, ACTION_REQUIRED).
#   3 — no Agent PR Review verdict comment found for the CURRENT
#       head SHA.
#   4 — Agent PR Review check is not COMPLETED (still queued /
#       in-progress) OR concluded SKIPPED.
#   5 — PR is not in OPEN state (DRAFT, MERGED, CLOSED).
#   6 — concurrent writer lease held by another handler. Another
#       agent (codex daemon, Claude daemon, parallel session) owns
#       an active PR writer lease for this PR; merging from this
#       process would race their fix and silently stomp it.
#   7 — push-vs-pull_request CI runs disagree on the PR's head SHA.
#       GitHub fires CI on BOTH the ``push`` and the
#       ``pull_request.synchronize`` events; with lane-selector
#       filters in the workflow, the two events can take different
#       paths and reach DIFFERENT conclusions. The aggregated
#       ``statusCheckRollup`` can show "success" when only one event
#       passed cleanly. The fleet ``check-ci-agreement`` op inspects
#       per-event run conclusions; this exit fires when they disagree
#       and both are terminal. Set
#       ``HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED=1`` to opt out.
#       (Motivating incident: QTP #2364 — push CI passed with
#       select-lanes skips while pr CI exercised full suite and
#       failed; today's rollup-only check would have auto-merged.)
#   8 — PR is daemon-authored (head ref starts with
#       ``daemon-self-fix/``) but the ``daemon_self_fix`` label is
#       absent. Phase 6 requires an operator to review the diff and
#       add the label before merge. ``ultramerge`` does NOT bypass
#       this gate — they are orthogonal: ``ultramerge`` governs HIGH
#       deferral, ``daemon_self_fix`` governs daemon-authored
#       review confirmation.
#   9 — PR carries ``do-not-merge``. This is an operator hold: keep
#       driving the PR to merge-ready, but do NOT execute the merge
#       until the label is removed.
#  10 — PR is a deferral follow-up (title ``Follow-up <severity> from
#       #<parent>``) whose diff contains NO real fix: every changed
#       path is bookkeeping-only (``.followups.d/``, ``coordination/``,
#       ``changelog.d/``, ``docs/dispositions/``) or the diff is empty.
#       A follow-up exists to LAND the deferred fix, not to restate it;
#       merging a stub silently drops the deferred finding. (hstack#1073
#       merged as an empty stub and #1074 had to redo the #1072 MEDIUMs;
#       lose-it#2742 opened a follow-up carrying only a
#       coordination spec.) A ``docs/dispositions/`` record is a doc-only
#       ARGUMENT that an issue is closable, never a fix, so it counts as
#       bookkeeping here; outside this title-gated branch it is ordinary
#       content and a standalone issue-disposition PR is unaffected.
#       Commit the deferred fix on the branch, or CLOSE the PR if the
#       finding was a false positive — never merge it empty. Mirrored in
#       guarded-gh-pr-merge.sh.
#  11 — an Agent Review verdict on the current head records an
#       issue-disposition clearance (``**Disposition issue digests:**``)
#       whose recorded sha256 no longer matches the LIVE issue text, or
#       that could not be re-verified at all. The verdict graded a
#       ``docs/dispositions/`` record against issue text its author can
#       edit afterwards while the clearance stays attached to an
#       unchanged PR head, so the recorded digest is recomputed HERE
#       rather than merely published. Fails closed on an issue that
#       cannot be re-fetched. Mirrored in guarded-gh-pr-merge.sh.
#  12 — the base ``merge.gate`` is ``review_and_no_conflict`` (hstack#6696)
#       and GitHub reads the PR as ``mergeable=CONFLICTING`` or
#       ``mergeStateStatus=DIRTY``: the gate's other half. Resolve the
#       conflict (merge origin/<base> in the PR worktree) and re-run.
#       Mirrored in guarded-gh-pr-merge.sh, which refuses it on every gate.

set -euo pipefail
# The merge gate always reads at the gh quota floor's critical class: the REST reserve the floor holds
# back from bulk readers and pollers exists for this call (hstack#3982).
export HSTACK_GH_CLASS=critical

usage() {
  cat >&2 <<'USAGE'
Usage: pr-merge-preflight.sh <PR_NUMBER> [--repo <owner/repo>] [--verbose]

Validates that <PR> meets the merge preconditions:
  - all required status checks are terminal SUCCESS or SKIPPED
  - the Agent PR Review workflow check is COMPLETED (PASS or FAIL)
  - a verdict comment exists referencing the current head SHA

Use BEFORE every ``gh pr merge`` call. Applies to PASS, FAIL, and
ultramerge merges alike; ultramerge does NOT waive these checks.

Exit codes: 0=ok 1=usage 2=ci-not-green 3=verdict-stale
            4=agent-review-not-completed 5=pr-not-open
            6=concurrent-writer-lease 7=ci-runs-disagree
            8=daemon-authored-needs-label 9=held-do-not-merge
            10=stub-deferral-followup 11=stale-disposition-clearance
            12=conflict-under-review-gate

Options:
  --repo <owner/repo>   Override autodetected repo (gh repo view).
  --lease-repo-root <p> Override the repo root used for writer-lease
                        lookup. Defaults to gh-clone repo root or pwd.
                        Use when running preflight against a PR whose
                        worktree lives outside the current cwd.
  --skip-lease-check    Skip the concurrent-writer-lease check (Step 0).
                        Only use when running preflight from a context
                        that legitimately owns or coordinates writes
                        (e.g. the owning daemon's own merge path). Not
                        a general-purpose escape hatch.
  --verbose, -v         Diagnostic output to stderr.
USAGE
  exit 1
}

PR=""
REPO=""
LEASE_REPO_ROOT=""
SKIP_LEASE_CHECK=0
VERBOSE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      REPO="$2"
      shift 2
      ;;
    --lease-repo-root)
      LEASE_REPO_ROOT="$2"
      shift 2
      ;;
    --skip-lease-check)
      SKIP_LEASE_CHECK=1
      shift
      ;;
    --verbose|-v)
      VERBOSE=1
      shift
      ;;
    --help|-h)
      usage
      ;;
    -*)
      echo "pr-merge-preflight: unknown flag $1" >&2
      usage
      ;;
    *)
      if [[ -n "$PR" ]]; then
        echo "pr-merge-preflight: multiple PR numbers given ($PR, $1)" >&2
        usage
      fi
      PR="$1"
      shift
      ;;
  esac
done

[[ -n "$PR" ]] || usage
if ! [[ "$PR" =~ ^[0-9]+$ ]]; then
  echo "pr-merge-preflight: PR must be a positive integer (got: $PR)" >&2
  exit 1
fi

if [[ -z "$REPO" ]]; then
  REPO="$(gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || true)"
  if [[ -z "$REPO" ]]; then
    echo "pr-merge-preflight: --repo not given and cannot detect current repo via gh." >&2
    exit 1
  fi
fi

log() {
  if [[ "$VERBOSE" == "1" ]]; then
    echo "$@" >&2
  fi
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

# The ``merge_gate`` knobs from the BASE branch (hstack#2126), printed by the gate's own reader so the two agree: line 3
# ``advisory_check_patterns`` (rows neither may refuse), line 4 ``focus_shed_checks`` (required unless the base
# fast_platform rule, line 5, shed them), line 7 whether the base names review.test_only_high. One API read of the base,
# never the PR's own tree; no .hstack.yaml there (HTTP 404) means no knobs, any other failure refuses.
preflight_merge_gate_knob_lines() {
  local base_ref="$1" helper config api_err
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/fast_platform_rule.py"
  if [[ ! -f "$helper" ]]; then
    echo "pr-merge-preflight: the base rule reader $helper is missing; re-run hstack sync" >&2
    return 1
  fi
  if ! config="$(gh api -H "Accept: application/vnd.github.raw" \
      "repos/${REPO}/contents/.hstack.yaml?ref=${base_ref}" 2>&1)"; then
    api_err="$config"
    if [[ "$api_err" != *"HTTP 404"* ]]; then
      echo "pr-merge-preflight: could not read merge_gate from ${REPO}@${base_ref}:.hstack.yaml: ${api_err}" >&2
      return 1
    fi
    config=""
  fi
  printf '%s' "$config" | python3 "$helper" --merge-knobs --source "${REPO}@${base_ref}:.hstack.yaml" || return 1
  [[ "$config" != *test_only_high* ]] || echo "test_only_high" # line 7
}

# Every non-review rollup row that is not COMPLETED with SUCCESS, SKIPPED or
# NEUTRAL, as ``<name>: status=<s> conclusion=<c>``. Under the base merge.gate
# review gate (hstack#6696) these gate nothing; the caller only names them.
preflight_lanes_not_green() {
  # A manual review name is a review only as a CheckRun, as in the gating selector above (hstack#1392 HIGH 2).
  printf '%s' "$1" | jq -r '
    def review($n): ($n | ascii_downcase | gsub("^\\s+|\\s+$"; "")) as $x
      | if ($x | IN("agent pr review / review", "agent pr review (manual)")) then (.__typename // "") == "CheckRun"
        else ($x | IN("agent pr review", "agent-review", "agent review", "agent-review/verdict")) end;
    .statusCheckRollup[]?
    | (.name // .context // "") as $name
    | (.state // "") as $state
    | (.status // (if $state | IN("SUCCESS", "FAILURE", "ERROR") then "COMPLETED" else $state end)) as $status
    | (.conclusion // $state) as $conclusion
    | select(review($name) | not)
    | select($status != "COMPLETED" or ($conclusion | IN("SUCCESS", "SKIPPED", "NEUTRAL") | not))
    | "\($name): status=\($status) conclusion=\(if $conclusion == "" then "-" else $conclusion end)"'
}

# ``merge_gate.focus_shed_checks`` (hstack pytest-targeted, operator ruling
# 2026-09-26): each is REQUIRED on this head unless the base fast_platform rule
# shed it. Decided by focus_shed_green_check.py -- the SAME checker the gate's
# focus-shed-green.sh pre-merge hook runs -- so preflight rc=0 never promises a
# merge the gate then refuses on this lane.
preflight_focus_shed_green() {
  local base_ref="$1" shed_csv="$2" checker name
  local -a shed_names=() check_args=()
  [[ -z "$shed_csv" ]] && return 0
  IFS=',' read -r -a shed_names <<<"$shed_csv"
  for name in ${shed_names[@]+"${shed_names[@]}"}; do
    [[ -n "$name" ]] && check_args+=(--check "$name")
  done
  if [[ ${#check_args[@]} -eq 0 ]]; then
    echo "pr-merge-preflight: merge_gate.focus_shed_checks=${shed_csv} names no check; refusing rather than proving nothing" >&2
    return 1
  fi
  checker="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/focus_shed_green_check.py"
  if [[ ! -f "$checker" ]]; then
    echo "pr-merge-preflight: ${checker} is missing, so merge_gate.focus_shed_checks (${shed_csv}) cannot be proven for PR #${PR} head ${head_sha}; re-run hstack sync" >&2
    return 1
  fi
  python3 "$checker" --repo "$REPO" --pr "$PR" --head "$head_sha" --base "$base_ref" "${check_args[@]}"
}

log "Checking PR #$PR in repo $REPO..."

# hstack#6502 (PR C slice 2): the PR is read over REST by gh_pr_view_rest.py, in
# the exact gh pr view shape, because GitHub's GraphQL burst limit refused every
# gh pr view while REST kept answering. A failed REST read falls back, named on
# stderr, to the same gh pr view; a read that fails both ways exits 1 here. A
# copy of this script without the helper beside it (a partial sync) says so and
# reads with gh pr view, as before; HSTACK_PR_VIEW_TRANSPORT=graphql (the kill
# switch) makes the gh pr view call itself.
pr_view_json_read() {
  local helper
  helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/gh_pr_view_rest.py"
  if [[ "${HSTACK_PR_VIEW_TRANSPORT:-}" == graphql ]]; then
    gh pr view "$PR" --repo "$REPO" --json "$1"
    return
  fi
  if [[ ! -f "$helper" ]]; then
    echo "pr-merge-preflight: NOTE ${helper} is missing (re-run hstack sync); reading PR #$PR with gh pr view (GraphQL), as before hstack#6502" >&2
    gh pr view "$PR" --repo "$REPO" --json "$1"
    return
  fi
  python3 "$helper" "$PR" --repo "$REPO" --json "$1"
}
pr_view_err="$(mktemp)"
if ! pr_json="$(pr_view_json_read headRefName,headRefOid,statusCheckRollup,state,labels,title,body,files,baseRefName,closingIssuesReferences,mergeable,mergeStateStatus 2>"$pr_view_err")"; then
  echo "pr-merge-preflight: failed to fetch PR #$PR — $(cat "$pr_view_err")" >&2
  rm -f "$pr_view_err"
  exit 1
fi
cat "$pr_view_err" >&2
rm -f "$pr_view_err"
# Label gates ride this existing fail-closed PR JSON fetch: if gh/network
# lookup fails, the merge refuses rather than guessing labels fail-open.

state="$(printf '%s' "$pr_json" | jq -r '.state')"
head_sha="$(printf '%s' "$pr_json" | jq -r '.headRefOid')"
head_ref_name="$(printf '%s' "$pr_json" | jq -r '.headRefName // ""')"
ultramerge_label="$(printf '%s' "$pr_json" | jq -r 'any(.labels[]?; .name == "ultramerge")')"
daemon_self_fix_label="$(printf '%s' "$pr_json" | jq -r 'any(.labels[]?; .name == "daemon_self_fix")')"
do_not_merge_label="$(printf '%s' "$pr_json" | jq -r 'any(.labels[]?; .name == "do-not-merge")')"

if [[ "$do_not_merge_label" == "true" ]]; then
  echo "held=do-not-merge"
  echo "PRE-MERGE HELD: PR #$PR carries do-not-merge (operator hold). Remove the label to release." >&2
  exit 9
fi

if [[ "$state" != "OPEN" ]]; then
  echo "PRE-MERGE FAIL: PR #$PR state=$state — only OPEN PRs are mergeable." >&2
  exit 5
fi

# Stub-follow-up guard. A deferral follow-up PR (Rule 3 / ultramerge)
# exists to LAND the real fix for the findings deferred from its parent.
# A follow-up whose entire diff is bookkeeping — only ``.followups.d/``
# markers, ``coordination/`` notes, a ``changelog.d/`` fragment, and/or a
# ``docs/dispositions/`` record, or an empty diff — has NOT addressed the
# finding; merging it silently drops the deferred work (hstack#1073
# merged as an empty stub and #1074 had to redo the #1072 MEDIUMs;
# lose-it#2742 opened a follow-up carrying only a coordination
# spec). Refuse so the fix actually lands.
#
# ``docs/dispositions/`` holds issue-disposition records: a doc-only
# ARGUMENT that a named issue is closable, reviewed adversarially by
# Agent PR Review and acted on by an operator. An argument is never the
# deferred fix, so inside THIS title-gated branch it counts as
# bookkeeping and cannot discharge a follow-up. Outside the branch the
# path is ordinary substantive content, so a standalone
# issue-disposition PR is untouched by this guard and needs no
# exemption. Mirrored in guarded-gh-pr-merge.sh — keep both in sync.
pr_title="$(printf '%s' "$pr_json" | jq -r '.title // ""')"
# Herestrings, not ``printf | grep -q``: ``grep -q`` exits on the first match,
# so the producer can die of SIGPIPE and pipefail promotes 141 over grep's 0 —
# inside an ``if`` condition ``set -e`` is suspended, so a real match silently
# reads as no-match (hstack CI 96957373263).
# hstack#4702: an UNRESOLVED tracker original on a deferral follow-up blocks as a
# HIGH does (the MEDIUM-deferral half is the guarded merge's, which owns the
# base MEDIUM policy; 0 here asks for the policy-independent half only).
followup_pr_json_file="$(mktemp)"
printf '%s' "$pr_json" > "$followup_pr_json_file"
followup_gate_rc=0
followup_gate_out="$(python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/followup_deferral_gate.py" \
  --repo "$REPO" --pr "$PR" --pr-json "$followup_pr_json_file" --medium-blocks-merge 0 2>&1)" || followup_gate_rc=$?
rm -f "$followup_pr_json_file"
if [[ "$followup_gate_rc" -ne 0 ]]; then
  echo "PRE-MERGE FAIL: PR #$PR: hstack#4702 follow-up check (rc=$followup_gate_rc): $followup_gate_out" >&2
  exit 1
fi

if grep -qE '^Follow-up .+ from #[0-9]+' <<<"$pr_title"; then
  # ``gh pr view --json files`` truncates the changed-file list at the
  # first 100 entries, so a follow-up that touches 100+ bookkeeping
  # paths whose real fix sorts past that page would be misread as a stub
  # and refused. Page the COMPLETE changed-file list via the REST API
  # before deciding every path is bookkeeping (hstack#1101).
  if ! followup_changed_files="$(gh api --paginate "repos/$REPO/pulls/$PR/files" --jq '.[].filename' 2>&1)"; then
    echo "pr-merge-preflight: failed to page changed files for PR #$PR — $followup_changed_files" >&2
    exit 1
  fi
  # Under docs/dispositions/ only the numeric issue-disposition RECORD counts as
  # bookkeeping; the shape is the same one agent-review.sh publishes a digest for
  # (RECORD_RE) and guarded-gh-pr-merge.sh reuses. A directory PREFIX test also
  # swallowed docs/dispositions/README.md, a NON-record, so a follow-up whose real
  # fix updated that README was refused as a stub with no way to satisfy the guard.
  followup_real_fix_files="$(printf '%s' "$followup_changed_files" | jq -Rrs '
    [ split("\n")[]
      | select(length > 0)
      | select(test("^(\\.followups\\.d/|coordination/|changelog\\.d/)") | not)
      | select(test("^docs/dispositions/(\\d+)(?:-[^/]*)?\\.md$") | not)
    ] | length')"
  if [[ "$followup_real_fix_files" == "0" ]]; then
    changed_paths="$(printf '%s' "$followup_changed_files" | jq -Rrs '[split("\n")[] | select(length > 0)] | join(", ")')"
    # Name the disposition case explicitly when it is what is standing in
    # for the fix; a generic "bookkeeping-only" line would send the owner
    # looking for a marker file that is not there.
    disposition_note=""
    if grep -q '^docs/dispositions/' <<<"$followup_changed_files"; then
      disposition_note="
This diff carries a docs/dispositions/ record. A disposition record ARGUES that
an issue is closable; it is never the deferred fix and cannot discharge this
follow-up. Land the real fix here and open the disposition as its own doc-only
issue-disposition PR.
"
    fi
    cat >&2 <<EOF
PRE-MERGE FAIL: PR #$PR is a deferral follow-up ("$pr_title") whose diff
contains NO real fix — every changed path is bookkeeping-only
(.followups.d/, coordination/, changelog.d/, docs/dispositions/) or the diff
is empty:
  ${changed_paths:-<no files>}
${disposition_note}
A follow-up PR exists to LAND the fix for the findings deferred from its
parent, NOT to restate them. Merging a stub silently drops the deferred
work — hstack#1073 merged as an empty stub and #1074 had to redo the
#1072 MEDIUMs; lose-it#2742 opened a follow-up carrying only a
coordination spec.

Resolve before merging:
  - Commit the deferred fix on this branch (code/tests/docs), then
    re-run preflight; or
  - If the deferred finding was a false positive, CLOSE this PR with an
    explanation — do NOT merge it empty.
EOF
    exit 10
  fi
fi

log "head SHA: $head_sha"

# Step 0: concurrent writer-lease check. A daemon or peer session may
# already hold the PR writer lease (~/.hstack/pr-writer-leases/). If
# so, this process must NOT merge from underneath that owner — their
# in-flight fix would be racing whatever we just observed via gh, and
# a merge here would silently stomp their work or merge half-fixed
# state.
#
# The lease subsystem is shared across codex and Claude executors and
# lives outside ~/.codex and ~/.claude, so any handler can see the
# same state. The owning process refreshes ``heartbeat_at`` every
# few seconds; a dead lease ages out after ``ttl_seconds`` (default
# 6 h) and the status command treats it as absent.
#
# Bypass with --skip-lease-check ONLY when the calling process is
# the lease owner itself (e.g. the codex daemon's own merge path
# already validated the token internally). Never use the flag as a
# general escape hatch — that defeats the cross-handler safety.

if [[ "$SKIP_LEASE_CHECK" == "0" ]]; then
  lease_repo_root="$LEASE_REPO_ROOT"
  if [[ -z "$lease_repo_root" ]]; then
    # Default: assume the caller is running inside the worktree of
    # the repo whose PR they're checking. ``git rev-parse`` resolves
    # the repo root.
    lease_repo_root="$(git rev-parse --show-toplevel 2>/dev/null || true)"
  fi

  # Explicit override via env var takes precedence — used by the
  # test suite to point at a stub. Otherwise walk the canonical
  # candidate paths.
  lease_script="${HSTACK_PR_WRITER_LEASE_SCRIPT_PATH:-}"
  if [[ -n "$lease_script" && ! -f "$lease_script" ]]; then
    log "WARNING: HSTACK_PR_WRITER_LEASE_SCRIPT_PATH=$lease_script does not exist; ignoring."
    lease_script=""
  fi
  if [[ -z "$lease_script" ]]; then
    for candidate in \
      "$(dirname "${BASH_SOURCE[0]}")/pr-writer-lease.py" \
      "$(dirname "${BASH_SOURCE[0]}")/../scripts/pr-writer-lease.py" \
      "${HSTACK_REPO:-/dev/null}/scripts/pr-writer-lease.py" \
      "${HSTACK_REPO:-/dev/null}/templates/scripts/pr-writer-lease.py"; do
      if [[ -f "$candidate" ]]; then
        lease_script="$candidate"
        break
      fi
    done
  fi

  if [[ -z "$lease_script" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: could not locate pr-writer-lease.py for PR #$PR.
Searched paths derived from \$HSTACK_REPO and CWD. The concurrent-
writer-lease check is one of the few safeguards against two handlers
racing the same merge — silently skipping it on a config gap would
let pr-finish-deferred-merge.sh merge while another handler still
holds the lease. Set HSTACK_REPO, run from a worktree that contains
scripts/pr-writer-lease.py, or pass --skip-lease-check to bypass
deliberately. (KLLM PR #383 round-1 HIGH.)
EOF
    exit 6
  elif [[ -z "$lease_repo_root" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: not inside a git worktree and --lease-repo-root not given.
The lease helper requires a repo root to read state. Run from inside
a worktree, pass --lease-repo-root <path>, or pass --skip-lease-check
to bypass deliberately. (KLLM PR #383 round-1 HIGH.)
EOF
    exit 6
  else
    # Distinguish "no lease for this PR" (exit 1 with "no active PR
    # writer lease for PR #N" on stderr, no JSON on stdout) from
    # "lease-status helper failed" (resolver / permission / corrupt
    # state file). The former is the precondition-OK case; the
    # latter MUST refuse to merge because we cannot prove that no
    # concurrent writer exists. Capture both rc and output so we
    # can branch on them. (hstack#760 follow-up MEDIUM.)
    lease_status_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/lease_status_stderr.$$")"
    set +e
    lease_json="$(python3 "$lease_script" status "$PR" --repo-root "$lease_repo_root" 2>"$lease_status_stderr_file")"
    lease_status_rc=$?
    set -e
    lease_status_stderr="$(cat "$lease_status_stderr_file" 2>/dev/null || true)"
    rm -f "$lease_status_stderr_file"
    if [[ "$lease_status_rc" -ne 0 ]]; then
      # rc=1 with the "no active PR writer lease for PR #N" message
      # on STDOUT (lease_json) is the canonical "no lease" return.
      # Treat as precondition OK.
      if grep -q "no active PR writer lease for PR #" <<<"$lease_json"; then
        log "no active writer lease for PR #$PR — continuing"
        lease_json=""
      else
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status exited rc=$lease_status_rc
on PR #$PR (lease store: $lease_script, repo-root: $lease_repo_root).
Stdout: ${lease_json}
Stderr: ${lease_status_stderr}

Cannot prove no concurrent writer exists; refusing to merge. Fix the
lease-status helper (resolver / permission / corrupt state) and
re-run preflight.
EOF
        exit 6
      fi
    fi
    # Fail closed on malformed lease payload. A non-empty, non-{} JSON
    # that jq cannot parse must NOT silently fall through as "no lease"
    # — the lease gate is one of the few safeguards against two
    # handlers racing the same merge. (KLLM PR #380 round-1 HIGH.)
    if [[ -n "$lease_json" && "$lease_json" != "{}" ]]; then
      if ! printf '%s' "$lease_json" | jq -e . >/dev/null 2>&1; then
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status returned a non-parseable payload for PR #$PR.
Stdout (first 200 chars): ${lease_json:0:200}
Cannot safely validate the concurrent-writer-lease gate; refusing to merge.
Fix the lease helper output or pass --skip-lease-check to bypass.
EOF
        exit 6
      fi
    fi
    # Strict lease-status payload validation. Without these, four
    # malformed-but-parseable shapes silently bypass the lease gate
    # (hstack#835). Each rejection returns malformed JSON + cannot
    # determine whether a live concurrent writer lease exists and exits
    # 6 — same pattern as the un-parseable case above. Ported from QTP's
    # PR #2337 / commit e554670f6 after canonical drift wiped QTP's
    # strict validations during hstack sync 0.10.93 → 0.10.94.
    if [[ "$lease_status_rc" -eq 0 ]]; then
      # 1. Empty success stdout is malformed helper output. The canonical
      #    no-lease return is rc=1 with a specific stdout message; an rc=0
      #    response with empty/whitespace-only stdout cannot be classified.
      lease_json_trimmed="$(printf '%s' "$lease_json" | tr -d '[:space:]')"
      if [[ -z "$lease_json_trimmed" ]]; then
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status returned malformed JSON (empty success stdout) for PR #$PR.
Cannot determine whether a live concurrent writer lease exists; refusing to merge.
The canonical no-lease return is rc=1 with a "no active PR writer lease" message; an
rc=0 response with empty stdout is a helper bug, permission failure, or stripped output.
EOF
        exit 6
      fi
    fi
    if [[ -n "$lease_json" ]]; then
      # 2. Reject the empty object {} and anything that isn't a populated
      #    object. The previous version fell through to TTL/heartbeat
      #    defaults on {}, masking missing-lease-store and stripped-
      #    metadata cases as "no lease".
      if ! printf '%s' "$lease_json" | jq -e 'type == "object" and length > 0' >/dev/null 2>&1; then
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status returned malformed JSON (not a non-empty object) for PR #$PR.
Stdout (first 200 chars): ${lease_json:0:200}
Cannot determine whether a live concurrent writer lease exists; refusing to merge.
EOF
        exit 6
      fi
      # 3. Require a positive ``ttl_seconds``. The previous default
      #    ``// 21600`` hid a live lease behind a 6 h TTL window when
      #    the metadata had been stripped of ttl_seconds.
      if ! printf '%s' "$lease_json" | jq -e '.ttl_seconds | (type == "number" and . > 0)' >/dev/null 2>&1; then
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status returned malformed JSON (missing or non-positive ttl_seconds) for PR #$PR.
Stdout (first 200 chars): ${lease_json:0:200}
Cannot determine whether a live concurrent writer lease exists; refusing to merge.
EOF
        exit 6
      fi
      # 4. Require a positive ``heartbeat_at`` or ``acquired_at``. The
      #    previous default ``// 0`` made age computation against epoch
      #    0 always look stale, silently treating a live lease as
      #    absent.
      if ! printf '%s' "$lease_json" | jq -e '(.heartbeat_at // .acquired_at) | (type == "number" and . > 0)' >/dev/null 2>&1; then
        cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py status returned malformed JSON (missing or non-positive heartbeat_at/acquired_at) for PR #$PR.
Stdout (first 200 chars): ${lease_json:0:200}
Cannot determine whether a live concurrent writer lease exists; refusing to merge.
EOF
        exit 6
      fi
    fi
    if [[ -n "$lease_json" && "$lease_json" != "{}" ]]; then
      ttl="$(printf '%s' "$lease_json" | jq -r '.ttl_seconds // 21600')"
      heartbeat="$(printf '%s' "$lease_json" | jq -r '.heartbeat_at // .acquired_at // 0')"
      now="$(date +%s)"
      # Compute lease liveness in pure shell so we don't depend on
      # extra Python.
      age_seconds=$(python3 -c "print(int($now - $heartbeat))" 2>/dev/null || echo 0)
      if (( age_seconds < ttl )); then
        # Live lease — figure out if WE are the owner. We CANNOT compare
        # ``$HSTACK_PR_WRITER_LEASE_TOKEN`` against the token in
        # ``$lease_json`` here, because ``pr-writer-lease.py status``
        # routes through ``public_metadata()`` which redacts ``.token``
        # to the literal string ``"<redacted>"``. The compare would
        # mis-classify the real lease holder as another handler and
        # block the daemon/finish path from merging its own PR.
        # (hstack#765 follow-up HIGH — round 4.)
        #
        # Use the ``check`` subcommand instead: it validates the
        # env-token against the lease server-side (without ever
        # printing either token) and exits rc=0 when we own it,
        # non-zero otherwise. We retain ``status`` purely for the
        # diagnostic block below — owner/kind/pid/host/engine come
        # from the redacted JSON, which is fine for display.
        env_token="${HSTACK_PR_WRITER_LEASE_TOKEN:-}"
        owner="$(printf '%s' "$lease_json" | jq -r '.owner // "?"')"
        holder_kind="$(printf '%s' "$lease_json" | jq -r '.holder_kind // "?"')"
        pid="$(printf '%s' "$lease_json" | jq -r '.pid // 0')"
        host="$(printf '%s' "$lease_json" | jq -r '.host // "?"')"
        engine="$(printf '%s' "$lease_json" | jq -r '.engine // "?"')"
        we_own=0
        if [[ -n "$env_token" ]]; then
          lease_check_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/lease_check_stderr.$$")"
          set +e
          python3 "$lease_script" check "$PR" --repo-root "$lease_repo_root" >/dev/null 2>"$lease_check_stderr_file"
          lease_check_rc=$?
          set -e
          lease_check_stderr="$(cat "$lease_check_stderr_file" 2>/dev/null || true)"
          rm -f "$lease_check_stderr_file"
          if [[ "$lease_check_rc" -eq 0 ]]; then
            we_own=1
          elif [[ "$lease_check_rc" -ne 1 ]]; then
            # rc=1 covers all LeaseNotOwned shapes (token mismatch,
            # stale, removed-between-status-and-check) — treat as
            # "not owner" and fall through to the diagnostic block.
            # Any other rc (resolver crash, permission, OSError) is
            # an unexpected failure: surface loudly instead of
            # silently classifying as "not owner". (hstack#765
            # follow-up HIGH — round 4.)
            cat >&2 <<EOF
PRE-MERGE FAIL: pr-writer-lease.py check exited rc=$lease_check_rc
on PR #$PR (lease store: $lease_script, repo-root: $lease_repo_root).
Stderr: ${lease_check_stderr}

Cannot determine whether this process owns the writer lease; refusing
to merge. Fix the lease-check helper (resolver / permission / corrupt
state) and re-run preflight.
EOF
            exit 6
          fi
        fi
        if [[ "$we_own" -eq 1 ]]; then
          log "Concurrent-writer-lease check: WE own the lease (env-token validated by pr-writer-lease.py check)."
        else
          cat >&2 <<EOF
PRE-MERGE FAIL: concurrent writer lease held by another handler.
PR #$PR is currently locked by:
  owner=$owner kind=$holder_kind engine=$engine pid=$pid host=$host
  heartbeat=${age_seconds}s ago (TTL=${ttl}s)

That handler is actively working this PR. Merging from this process
would race its fix and silently stomp the in-flight work. Wait for
the owner to finish (it will either land its fix and re-trigger
agent-review, or release the lease on stall / completion). If the
owner is genuinely dead, the lease will auto-expire after TTL — do
NOT manually delete the lease file from this process.

Recover paths:
  - Tail the owner's daemon log to watch progress.
  - If the owner has stalled, kill its pid and wait for the lease
    to expire (or expire it explicitly via the owner's release
    command).
  - NEVER use --skip-lease-check to merge past this — that defeats
    the cross-handler safeguard and races the active writer.
EOF
          exit 6
        fi
      else
        log "Stale lease ignored (age=${age_seconds}s >= TTL=${ttl}s)."
      fi
    fi
  fi
fi

# Step 1: required status checks — every non-agent-review check must
# be COMPLETED with conclusion in {SUCCESS, SKIPPED}.
# Use an ALLOWLIST predicate (must be COMPLETED with conclusion in
# {SUCCESS, SKIPPED, NEUTRAL}) rather than a blocklist
# (must NOT be in {FAILURE, CANCELLED, ...}). The blocklist form
# left any other terminal conclusion — including future ones GitHub
# may add and the "" empty-string fallback when conclusion is
# missing — silently pass. (hstack#760 follow-up MEDIUM.)
base_ref_name="$(printf '%s' "$pr_json" | jq -r '.baseRefName // ""')"
if [[ -z "$base_ref_name" ]]; then
  echo "pr-merge-preflight: PR #$PR reported no baseRefName; cannot read the base-owned merge_gate knobs" >&2
  exit 1
fi
if ! merge_gate_knob_lines="$(preflight_merge_gate_knob_lines "$base_ref_name")"; then
  exit 1
fi
# Line 3 is the advisory list, line 4 the focus-shed list (comma-separated).
advisory_patterns_json="$(printf '%s\n' "$merge_gate_knob_lines" | sed -n '3p' \
  | jq -R -s -c 'split(",") | map(ascii_downcase | gsub("^\\s+|\\s+$"; "")) | map(select(length > 0))')"
focus_shed_csv="$(printf '%s\n' "$merge_gate_knob_lines" | sed -n '4p')"
# Each output line is tagged: ``GATING|...`` refuses the merge;
# ``ADVISORY|...`` is a non-green advisory row, reported loudly below but
# never refusing.
fast_platform_rule="$(printf '%s\n' "$merge_gate_knob_lines" | sed -n '5p')"
# Line 6: the base merge.gate (hstack#6696). Under review_and_no_conflict the reader emptied the never-waived
# and focus-shed lines and shed every lane (line 5 true), so no CI row below gates: only the verdict, the
# conflict state and the holds do.
merge_gate_mode="$(printf '%s\n' "$merge_gate_knob_lines" | sed -n '6p')"
if [[ "$merge_gate_mode" == "review_and_no_conflict" ]]; then
  echo "pr-merge-preflight: base merge.gate is review_and_no_conflict (${REPO}@${base_ref_name}:.hstack.yaml, hstack#6696): a green Agent Review on the exact head plus no conflict merges; quality, managed-drift-guard and the test lanes are not merge gates." >&2
  pr_mergeable="$(printf '%s' "$pr_json" | jq -r '.mergeable // ""')"
  pr_merge_state="$(printf '%s' "$pr_json" | jq -r '.mergeStateStatus // ""')"
  if [[ "$pr_mergeable" == "CONFLICTING" || "$pr_merge_state" == "DIRTY" ]]; then
    echo "PRE-MERGE FAIL: PR #$PR head $head_sha conflicts with ${base_ref_name} (mergeable=${pr_mergeable}, mergeStateStatus=${pr_merge_state}); the base merge.gate review_and_no_conflict merges only a head with no conflict. Merge origin/${base_ref_name} in the PR worktree, resolve, push, and re-run." >&2
    exit 12
  fi
fi
never_patterns_json="$(printf '%s\n' "$merge_gate_knob_lines" | sed -n '2p' | jq -R -s -c 'split(",") | map(gsub("^\\s+|\\s+$"; "")) | map(select(length > 0))')"
check_lines="$(printf '%s' "$pr_json" | jq -r --argjson advisory "$advisory_patterns_json" --arg fast "$fast_platform_rule" --argjson never "$never_patterns_json" '
  def normalized_name($name):
    $name | ascii_downcase | gsub("^\\s+|\\s+$"; "");
  def is_agent_review_name($name):
    (normalized_name($name)) as $normalized
    | ($normalized == "agent pr review"
       or $normalized == "agent-review"
       or $normalized == "agent review"
       or $normalized == "agent pr review / review"
       or $normalized == "agent pr review (manual)"
       or $normalized == "agent-review/verdict");
  def status_context_status($state):
    if $state == "SUCCESS" or $state == "FAILURE" or $state == "ERROR" then "COMPLETED"
    elif $state == "PENDING" or $state == "EXPECTED" then $state
    else ""
    end;
  def is_manual_name($name):
    (normalized_name($name)) as $n
    | ($n == "agent pr review / review" or $n == "agent pr review (manual)");
  def status_rows:
    .statusCheckRollup[]?
    | (.state // "") as $state
    | {
        name: (.name // .context // ""),
        status: (.status // status_context_status($state)),
        conclusion: (.conclusion // $state),
        typename: (.__typename // ""),
        # Only a CheckRun ``startedAt`` is an ATTEMPT START. gh exports
        # StatusContext.createdAt under the same key, which is a publication
        # time and not comparable with an attempt start, so leave it unknown
        # here and let any group containing one fail closed (the same reading
        # the agent-review selector below takes, hstack#1395).
        started_at: (
          if (.__typename // "") == "CheckRun" then (.startedAt // "") else "" end
        )
      };
  def is_not_green:
    .status != "COMPLETED"
    or ((.conclusion // "") | IN("SUCCESS","SKIPPED","NEUTRAL") | not);
  # Same-head supersession (measured on hstack#1879). On a shared self-hosted pool a lane
  # CANCELLED by saturation is normal disposal (CLAUDE.md "PR Merge Discipline"
  # Rule 5), and the rerun lands a SUCCESS row for the SAME check name on the
  # SAME head SHA. With no per-name resolution the stale CANCELLED twin blocked
  # the merge forever: nothing the PR could do cleared it except a new commit,
  # which voids the agent-review verdict and restarts a review round for every
  # open PR on the pool.
  #
  # hstack#1182 property preserved EXACTLY: a row that is not COMPLETED is never
  # grouped and is always evaluated on its own, so a still-running or queued
  # lane can NEVER be masked by a green twin. Supersession applies ONLY among
  # COMPLETED rows sharing a normalized name, and only when EVERY row in the
  # group carries a real ``started_at`` AND the maximum is UNIQUE. Any missing
  # timestamp, or a tie at the maximum, evaluates the WHOLE group, i.e. fails
  # closed exactly as before. Shape mirrors ``select_authority`` ("Attempt
  # recency is authoritative before state") in the agent-review selector below,
  # so the two gates visibly agree.
  # A row that did not execute the lane is not a result (as in
  # tests_green_predicate.never_executed): SKIPPED (hstack#2377), or a CheckRun
  # CANCELLED before it started, which a run cancelled while still QUEUED leaves
  # with no ``started_at`` (measured on QTP #18844, 2026-11-10). When the name
  # has an executed row, the newest EXECUTED row decides; a name with no
  # executed row is judged whole, as before. A CANCELLED row, started or not,
  # never overrides a non-cancelled executed row of the same name: the newest
  # NON-cancelled executed row decides (hstack#4609), and a name whose executed
  # rows are all CANCELLED is read from them, as before.
  # OPERATOR RULING 2026-11-10: "Change the rule": a CANCELLED check that never
  # started is did-not-run, like SKIPPED (hstack#4129).
  # OPERATOR RULING 2026-11-21: "Cancelled never beats SUCCESS" (hstack#4609).
  def never_executed:
    .conclusion == "SKIPPED"
    or (.conclusion == "CANCELLED" and .typename == "CheckRun" and .started_at == "");
  def supersede_completed_twins($group):
    if ($group | length) > 1 then
      ([$group[] | select(never_executed | not)]) as $executed
      | ([$executed[] | select(.conclusion != "CANCELLED")]) as $decisive
      | (if ($decisive | length) > 0 then $decisive
         elif ($executed | length) > 0 then $executed else $group end) as $candidates
      | if ($candidates | all(.started_at != "")) then
          ($candidates | map(.started_at) | max) as $latest
          | ([$candidates[] | select(.started_at == $latest)]) as $newest
          | (if ($newest | length) == 1 then $newest else $group end)
        else
          $group
        end
    else
      $group
    end;
  [ status_rows
    # Exclude review-gate-adjudicated rows from the greenness check. A MANUAL
    # name is adjudicated only as a CheckRun (the manual selector is
    # CheckRun-only); a StatusContext carrying a manual name is NOT selected, so
    # keep it in the greenness check and fail closed on a red one (hstack#1392
    # review HIGH 2). Applied BEFORE grouping so supersession never reaches the
    # agent-review selection path.
    | select(
        (if is_manual_name(.name) then .typename == "CheckRun"
         else is_agent_review_name(.name) end) | not
      )
  ] | map(select($fast != "true" or ((normalized_name(.name)) as $name
      | ([$name, ($name | ltrimstr("declared pr lane execution / "))]) as $candidates
      | any($never[]; ascii_downcase as $n |
          any($candidates[]; . == $n or startswith($n + " (")))))) as $all
  # ADVISORY rows (base merge_gate.advisory_check_patterns) never refuse a
  # merge in any state: exact name, or the name plus a matrix suffix, as in
  # tests_green_predicate.lane_matches. They are SPLIT OUT, not dropped, so a
  # non-green one is still reported.
  # hstack#2748: a declared execution-graph job reports as
  # "Declared PR lane execution / <check_name>"; it is also read without that
  # caller prefix, as in tests_green_predicate.EXECUTION_CALLER_PREFIX.
  | def is_advisory:
      (normalized_name(.name)) as $n
      | ([$n] + (if ($n | startswith("declared pr lane execution / "))
                 then [$n | ltrimstr("declared pr lane execution / ")] else [] end)) as $cands
      | any($advisory[]; . as $a | any($cands[]; . == $a or startswith($a + " (")));
    def not_green_rows:
      ([.[] | select(.status != "COMPLETED")]
       + ([.[] | select(.status == "COMPLETED")]
          | group_by(normalized_name(.name))
          | map(supersede_completed_twins(.))
          | add // []))
      | .[]
      | select(is_not_green);
    ([$all[] | select(is_advisory | not)] | not_green_rows | "GATING|\(.name): status=\(.status) conclusion=\(.conclusion // "—")"),
    ([$all[] | select(is_advisory)] | not_green_rows | "ADVISORY|\(.name): status=\(.status) conclusion=\(.conclusion // "—")")
')"
bad_checks="$(printf '%s\n' "$check_lines" | sed -n 's/^GATING|//p')"
advisory_not_green="$(printf '%s\n' "$check_lines" | sed -n 's/^ADVISORY|//p')"

if [[ -n "$bad_checks" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: required CI checks are not green on head SHA $head_sha:
$bad_checks

Wait for these to complete with SUCCESS (or SKIPPED for legitimately-
irrelevant lanes), then re-run pr-merge-preflight.sh. Do NOT merge
until rc=0. This applies even under ultramerge — ultramerge relaxes
the HIGH-finding block, NOT the tests-must-pass precondition.
EOF
  exit 2
fi

if [[ "$merge_gate_mode" == "review_and_no_conflict" ]]; then
  # Always printed: no lane gates this merge, but a red or pending lane is a real
  # outcome to fix after the merge, so it is named, never called green.
  while IFS= read -r lane_line; do
    if [[ -n "$lane_line" ]]; then
      echo "pr-merge-preflight: CI lane not green, NOT a merge gate (base merge.gate review_and_no_conflict, hstack#6696); fix it after the merge: repo=${REPO} pr=#${PR} head=${head_sha} ${lane_line}" >&2
    fi
  done <<<"$(preflight_lanes_not_green "$pr_json")"
  log "Non-review CI lanes do not gate this merge (base merge.gate review_and_no_conflict); any named above is fixed after the merge."
elif [[ -n "$advisory_not_green" ]]; then
  # Always printed (not ``log``): advisory never refuses, but a red or pending
  # advisory row is a real outcome and must not vanish from the preflight.
  while IFS= read -r advisory_line; do
    echo "pr-merge-preflight: ADVISORY check not green (not gating): repo=${REPO} pr=#${PR} head=${head_sha} ${advisory_line} policy=${REPO}@${base_ref_name}:.hstack.yaml merge_gate.advisory_check_patterns" >&2
  done <<<"$advisory_not_green"
  log "All GATING non-agent-review status checks are SUCCESS or SKIPPED; advisory row(s) above are not green and do not gate."
else
  log "All non-agent-review status checks are SUCCESS or SKIPPED."
fi

if [[ "$fast_platform_rule" == "true" ]]; then
  never_args=()
  while IFS= read -r name; do
    [[ -z "$name" ]] || never_args+=(--check "$name")
  done < <(printf '%s' "$never_patterns_json" | jq -r '.[]')
  if [[ ${#never_args[@]} -gt 0 ]]; then
    checker="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/never_waived_green_check.py"
    python3 "$checker" --repo "$REPO" --pr "$PR" --head "$head_sha" "${never_args[@]}" || exit 2
  fi
fi

if ! preflight_focus_shed_green "$base_ref_name" "$focus_shed_csv"; then
  cat >&2 <<EOF
PRE-MERGE FAIL: merge_gate.focus_shed_checks (${focus_shed_csv}) is not proven on
PR #$PR head SHA $head_sha (the checker's verdict is printed above). Such a check
is REQUIRED on every route; only the base fast_platform rule, which sheds the
lane, lets a head merge without it. Do NOT merge until rc=0.
EOF
  exit 2
fi

# Step 2: Agent PR Review check must be COMPLETED (status), and
# NOT SKIPPED (conclusion). A SKIPPED conclusion means the workflow
# legitimately decided not to run — which on a normal PR is a
# violation of the gate.
#
# Duplicate-row dedup (QTP #2336 / hstack#803): GitHub can surface
# multiple rollup rows for the SAME check name on a single head SHA —
# the canonical case is a ``push`` workflow row that ran SKIPPED
# alongside the real ``pull_request`` execution row that finished
# SUCCESS. A naive ``head -1`` would pick whichever GitHub returned
# first and gate on a stale SKIPPED twin even when the actual review
# verdict landed. Resolve the canonical row by preferring (in order):
#   1. IN_PROGRESS / QUEUED / PENDING / EXPECTED — a running or expected check
#      trumps any completed twin, so we wait rather than gate on a stale result.
#   2. Completed non-SKIPPED — the real verdict, whether PASS or FAIL.
#   3. First row — only when every twin is SKIPPED (genuinely no
#      review ran on this head).
#
# hstack#1391 adds the manual-dispatch composite check
# ``Agent PR Review / review``.  Select the newest provably-started attempt
# across canonical automatic and legacy manual rows BEFORE evaluating its
# state: a newer active/failure blocks, while a newer completed rerun can
# supersede an older stuck row.  Equal or missing contradictory timestamps
# fail closed.  A selected manual SUCCESS is accepted only when the exact-head
# ``agent-review/verdict`` StatusContext also says SUCCESS below.
# Delimit the ar_check fields with the ASCII Unit Separator (U+001F), passed to
# jq as $sep, NOT a tab: ``read`` with a whitespace IFS collapses the two
# adjacent delimiters emitted for an EMPTY job_id (a run-only CheckRun authority)
# and shifts run_id into ar_job_id, killing the run-id binding tier (hstack#1392
# HIGH 1). A non-whitespace separator preserves empty fields positionally.
_us=$(printf '\037')
ar_check="$(printf '%s' "$pr_json" | jq -r --arg sep "$_us" '
  def normalized_name($name):
    $name | ascii_downcase | gsub("^\\s+|\\s+$"; "");
  def is_running:
    .status == "IN_PROGRESS"
    or .status == "QUEUED"
    or .status == "PENDING"
    or .status == "EXPECTED"
    or .status == "WAITING"
    or .status == "REQUESTED";
  def is_success:
    .status == "COMPLETED" and .conclusion == "SUCCESS";
  def is_skipped:
    .status == "COMPLETED" and .conclusion == "SKIPPED";
  def block_rank:
    if is_running then 3
    elif ((is_success | not) and (is_skipped | not)) then 2
    elif is_skipped then 1
    else 0
    end;
  def is_manual_name:
    (normalized_name(.name)) as $n
    | ($n == "agent pr review / review" or $n == "agent pr review (manual)");
  def canonical_rank:
    if is_manual_name then 0 else 1 end;
  def manual_pref_rank:
    if is_manual_name then 1 else 0 end;
  def type_rank:
    if .typename == "CheckRun" then 1 else 0 end;
  def select_fail_closed($rows):
    ([$rows[] | select(is_skipped | not)]) as $real
    | (if ($real | length) > 0 then $real else $rows end) as $candidates
    | ([$candidates[] | select(is_success | not)]) as $blockers
    | (($blockers | length) > 0) as $has_blocker
    | (if $has_blocker then $blockers else $candidates end)
    | sort_by(
        block_rank,
        # Among successes, prefer the canonical automatic row; among BLOCKERS,
        # prefer the manual row so a deferrable automatic FAILURE cannot mask a
        # same-timestamp manual blocker that must fail closed (hstack#1392 HIGH 2;
        # parity with guarded-gh-pr-merge.sh _select_fail_closed_review_row).
        (if $has_blocker then manual_pref_rank else canonical_rank end),
        type_rank,
        normalized_name(.name),
        .status,
        (.conclusion // "")
      )
    | last;
  def select_authority($rows):
    ([$rows[] | select(is_skipped | not)]) as $real
    | (if ($real | length) > 0 then $real else $rows end) as $candidates
    | if ($candidates | length) == 0 then
      null
    elif ($candidates | all(.started_at != "")) then
      ($candidates | map(.started_at) | max) as $latest_started_at
      | select_fail_closed(
          [$candidates[] | select(.started_at == $latest_started_at)]
        )
    else
      select_fail_closed($candidates)
    end;
  def status_context_status($state):
    if $state == "SUCCESS" or $state == "FAILURE" or $state == "ERROR" then "COMPLETED"
    elif $state == "PENDING" or $state == "EXPECTED" then $state
    else ""
    end;
  def status_rows:
    (.statusCheckRollup // [] | to_entries[]) as $entry
    | $entry.value
    | (.state // "") as $state
    | {
        index: $entry.key,
        typename: (.__typename // ""),
        name: (.name // .context // ""),
        status: (.status // status_context_status($state)),
        conclusion: (.conclusion // $state),
        # gh exports StatusContext.createdAt as ``startedAt``.  That is a
        # verdict-publication time, not an attempt start, so it cannot be
        # compared with a CheckRun startedAt.  Mark it unknown and let
        # cross-kind contradictions fail closed (hstack#1395).
        started_at: (
          if .__typename == "CheckRun" then (.startedAt // "") else "" end
        ),
        published_at: (
          if .__typename == "StatusContext" then (.startedAt // "") else "" end
        ),
        completed_at: (
          if .__typename == "CheckRun" and .status == "COMPLETED"
          then (.completedAt // "")
          else ""
          end
        ),
        job_id: (
          if .__typename == "CheckRun" then
            ((.detailsUrl // "")
             | if test("/actions/runs/[0-9]+/job/[0-9]+")
               then (match("/actions/runs/[0-9]+/job/([0-9]+)") | .captures[0].string)
               else "" end)
          else "" end
        ),
        run_id: (
          if .__typename == "CheckRun" then
            ((.detailsUrl // "")
             | if test("/actions/runs/[0-9]+")
               then (match("/actions/runs/([0-9]+)") | .captures[0].string)
               else "" end)
          else "" end
        )
      };
  [status_rows] as $all_rows
  | [$all_rows[]
      | select((normalized_name(.name)) == "agent pr review"
               or (normalized_name(.name)) == "agent-review"
               or (normalized_name(.name)) == "agent review")
    ] as $direct_rows
  | [$all_rows[]
      | select(.typename == "CheckRun" and is_manual_name)
    ] as $manual_rows
  | ($direct_rows + $manual_rows) as $review_rows
  | ([$review_rows[] | select(is_skipped | not)]) as $real_review_rows
  | (if ($real_review_rows | length) > 0
     then $real_review_rows
     else $review_rows
     end) as $comment_binding_rows
  | (select_authority($review_rows)) as $authority
  | ([$manual_rows[]
      | select(.status == "COMPLETED" and .conclusion == "SUCCESS")]
      | select_authority(.)
    ) as $manual_success
  | ($manual_success != null
     and $authority != null
     and (($authority | is_success) | not)
     and (
       $manual_success.started_at == ""
       or $authority.started_at == ""
       or $manual_success.started_at == $authority.started_at
     )) as $manual_unproven
  | ($authority != null
     and $authority.typename == "CheckRun"
     and $authority.started_at != ""
     and ([$comment_binding_rows[]
            | select(.index != $authority.index)
            | select(
                if .typename == "CheckRun" then
                  .completed_at == "" or .completed_at >= $authority.started_at
                elif .typename == "StatusContext" then
                  .published_at == "" or .published_at >= $authority.started_at
                else
                  true
                end
              )]
          | length) == 0
    ) as $comment_window_proven
  | if $authority == null then
      ""
    else
      $authority
      | [.name, .status, (if (.conclusion // "") == "" then "—" else .conclusion end), ($manual_unproven | tostring), (if .started_at == "" then "—" else .started_at end), ($comment_window_proven | tostring), (.job_id // ""), (.run_id // "")]
      | join($sep)
    end
')"

if [[ -z "$ar_check" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: no Agent PR Review check found on PR #$PR (head $head_sha).
The agent-review workflow may be misconfigured for this repo. Investigate
before merging — never bypass the review gate silently.
EOF
  exit 4
fi

IFS="$_us" read -r ar_name ar_status ar_conclusion ar_manual_unproven ar_started_at ar_comment_window_proven ar_job_id ar_run_id <<<"$ar_check"
log "Agent PR Review check: name=$ar_name status=$ar_status conclusion=$ar_conclusion started_at=$ar_started_at comment_window_proven=$ar_comment_window_proven job_id=${ar_job_id:-—} run_id=${ar_run_id:-—}"

if [[ "$ar_manual_unproven" == "true" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: manual Agent PR Review SUCCESS cannot supersede the
automatic review on exact head $head_sha because attempt recency is not
provable from startedAt timestamps (hstack#1391).

Completion time and status-rollup array order are not evidence that the
manual attempt started later. Re-run the review through a path that publishes
real startedAt timestamps, or investigate the contradictory review results.
EOF
  exit 4
fi

ar_name_normalized="$(printf '%s' "$ar_name" | tr '[:upper:]' '[:lower:]' | xargs)"
if [[ ( "$ar_name_normalized" == "agent pr review / review" \
        || "$ar_name_normalized" == "agent pr review (manual)" ) \
      && "$ar_status" == "COMPLETED" \
      && "$ar_conclusion" == "SUCCESS" ]]; then
  # hstack#1392 (HIGH 3): carry the selected mirror's publication timestamp
  # (``started_at``) alongside its state, so the ordering proof below can reject
  # a SUCCESS mirror published BEFORE the selected manual attempt started.
  ar_verdict="$(printf '%s' "$pr_json" | jq -r '
    [(.statusCheckRollup // [])[]
      | select((.context // "" | ascii_downcase) == "agent-review/verdict")
      | {
          state: (.state // ""),
          started_at: (.startedAt // "")
        }
    ] as $rows
    | if ($rows | length) == 0 then
        "\t"
      elif ($rows | all(.started_at != "")) then
        ($rows | map(.started_at) | max) as $latest_started_at
        | ([$rows[] | select(.started_at == $latest_started_at)]) as $latest
        | ([$latest[] | select(.state != "SUCCESS")]) as $blockers
        | (if ($blockers | length) > 0 then $blockers else $latest end)
        | sort_by(.state)
        | last
        | "\(.state)\t\(.started_at)"
      else
        ([$rows[] | select(.state != "SUCCESS")]) as $blockers
        | (if ($blockers | length) > 0 then $blockers else $rows end)
        | sort_by(.state)
        | last
        | "\(.state)\t\(.started_at)"
      end
  ')"
  IFS=$'\t' read -r ar_verdict_state ar_verdict_published <<<"$ar_verdict"
  if [[ "$ar_verdict_state" != "SUCCESS" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: newer manual Agent PR Review SUCCESS is not authoritative
on exact head $head_sha because agent-review/verdict state is
${ar_verdict_state:-missing}, not SUCCESS (hstack#1391).

The manual composite check cannot bypass a missing, pending, or failed
exact-head verdict status. Wait for the verdict mirror to reach SUCCESS,
or investigate the contradictory review result before merging.
EOF
    exit 4
  fi
  # hstack#1392 (HIGH 3, same class as the guarded-merge :2923 fix): the SUCCESS
  # mirror must be published AT OR AFTER the selected manual attempt's start, so
  # a stale mirror left behind by an earlier attempt cannot authenticate this
  # one. A missing mirror publication time, or a missing selected-attempt start,
  # cannot prove currency and fails closed.
  if [[ -z "$ar_verdict_published" \
        || "$ar_started_at" == "—" || -z "$ar_started_at" \
        || "$ar_verdict_published" < "$ar_started_at" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: manual Agent PR Review SUCCESS on exact head $head_sha is not
authoritative because its agent-review/verdict mirror (published
${ar_verdict_published:-missing}) is not proven at or after the selected attempt
start (${ar_started_at:-missing}) — a stale mirror from an earlier attempt
cannot authenticate this one (hstack#1392).
EOF
    exit 4
  fi
fi

if [[ "$ar_status" != "COMPLETED" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: Agent PR Review check has not completed yet on $head_sha
  status=$ar_status conclusion=$ar_conclusion

Wait for the selected newest attempt to reach COMPLETED + SUCCESS. Do
NOT merge while it is still QUEUED or IN_PROGRESS — that is the exact
pattern QTP #2283 violated.
EOF
  exit 4
fi

if [[ "$ar_conclusion" == "SKIPPED" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: Agent PR Review SKIPPED on head SHA $head_sha. The
review did not actually run on this commit — typically because the
``ci`` aggregate check was still pending when GitHub computed the
agent-review job's ``if`` gate, or because the workflow's
should_run guard skipped it (draft, cross-repo, non-main base).

Re-trigger the workflow manually so a fresh verdict is posted on
the current head (``--ref`` MUST be the PR head branch — without it
GitHub dispatches on the default branch and the manual run's check
never attaches to this PR head SHA, so it never enters the rollup):

  gh workflow run agent-pr-review.yml --repo $REPO --ref $head_ref_name -f pr_number=$PR

Then wait for COMPLETED + verdict comment before merging. NEVER
merge with the review SKIPPED — there is no review record for this
commit, and the eventual review may surface HIGHs / DESIGN_CONFLICTs.
EOF
  exit 4
fi

if [[ "$ar_conclusion" != "SUCCESS" && "$ar_conclusion" != "FAILURE" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: authoritative Agent PR Review attempt is not successful
on head SHA $head_sha.
  name=$ar_name status=$ar_status conclusion=$ar_conclusion

The newest provably-started review attempt supersedes older results. A
cancelled/timed-out/infrastructure attempt must be repaired and rerun;
an older PASS comment cannot make this head mergeable (hstack#1395).
EOF
  exit 4
fi

# Step 3: verdict comment must exist for the CURRENT head SHA.
# The check status being COMPLETED is necessary but not sufficient:
# GitHub reports COMPLETED for SKIPPED jobs too, and a stale verdict
# from a previous push can leave the check looking green while the
# CURRENT commit has had no review.
# Match the canonical verdict-comment shape: the body must START
# with ``## Agent Review`` AND contain a ``**SHA:** `<head_sha>```
# fenced reference (the canonical verdict template uses backticks
# around the SHA). A bare ``contains("Agent Review") +
# contains(head_sha)`` would accept any unrelated comment that
# happens to mention both — e.g. a deferral comment that quotes
# the SHA, or a USER DECISION REQUIRED escalation citing both.
# Build the verdict-SHA signature OUTSIDE the jq string to avoid
# escaping backticks through bash+jq simultaneously.
# (hstack#760 follow-up MEDIUM.)
verdict_sha_marker="**SHA:** \`$head_sha\`"
# Pipe gh's raw JSON through jq with ``--arg`` so the marker
# string isn't trapped inside the gh ``--jq`` single-expression
# flag (which can't carry ``--arg``). The marker matches the
# canonical verdict-comment template's ``**SHA:** `<sha>``` line
# verbatim, so it can't be satisfied by an unrelated comment that
# merely mentions both "Agent Review" and the SHA.
#
# Split into TWO capture-and-check steps so auth, rate-limit, API,
# or jq failures surface their real cause instead of being coerced
# into ``verdict_count=0`` (which would mis-report a stale/missing
# verdict and advise the operator to re-trigger the workflow, when
# the actual problem was a gh/jq invocation failure). See #765
# follow-up MEDIUM.
pr_view_err="$(mktemp)"
if ! comments_json="$(pr_view_json_read comments 2>"$pr_view_err")"; then
  echo "pr-merge-preflight: failed to fetch comments for PR #$PR — $(cat "$pr_view_err")" >&2
  rm -f "$pr_view_err"
  exit 1
fi
cat "$pr_view_err" >&2
rm -f "$pr_view_err"
# shellcheck disable=SC2016
# Single-quoted jq expression refs ``$marker`` (a jq variable),
# not a bash variable. Bash must NOT expand it.
# The author filter mirrors the AUTHORITATIVE merge gate
# (guarded-gh-pr-merge.sh ``_is_agent_review_comment`` /
# ``AGENT_REVIEW_BOT_LOGINS``): only a verdict comment posted BY the
# agent-review bot counts, so a write-access user cannot spoof a
# ``## Agent Review`` body and pass this advisory precondition while
# the authoritative gate (which already filters author) would block
# the merge (hstack#1241 — closes the helper/preflight-vs-gate
# author-trust asymmetry).
if ! verdict_count="$(printf '%s' "$comments_json" \
    | jq -r --arg marker "$verdict_sha_marker" '
        [.comments[]
          | select(.author.login == "github-actions[bot]" or .author.login == "github-actions")
          | select(.body | startswith("## Agent Review"))
          | select(.body | contains($marker))
          | select(.body | test("(?m)^\\*\\*Verdict:\\*\\* (PASS|FAIL)"))
        ] | length
      ' 2>&1)"; then
  echo "pr-merge-preflight: jq failed to count verdict comments for PR #$PR — $verdict_count" >&2
  exit 1
fi
if ! [[ "$verdict_count" =~ ^[0-9]+$ ]]; then
  echo "pr-merge-preflight: jq returned non-numeric verdict_count='$verdict_count' for PR #$PR" >&2
  exit 1
fi

if [[ "$verdict_count" == "0" ]]; then
  cat >&2 <<EOF
PRE-MERGE FAIL: no Agent Review verdict comment found referencing the
CURRENT head SHA $head_sha on PR #$PR. The check status may be
COMPLETED, but no verdict body cites this commit — meaning the review
either fired on a prior commit OR the workflow exited early without
posting.

Re-trigger so a fresh verdict is posted on the current head (``--ref``
MUST be the PR head branch, else GitHub dispatches on the default
branch and the run's check never attaches to this PR head SHA):

  gh workflow run agent-pr-review.yml --repo $REPO --ref $head_ref_name -f pr_number=$PR

Then wait for the verdict comment to appear before merging.
EOF
  exit 3
fi

# hstack#2025: an exact-job rerun of a SIBLING job starts a new run attempt, and
# GitHub carries every job that already finished into it under a NEW job id
# WITHOUT executing it again. The carried row keeps the same name, started_at,
# completed_at and runner_name (measured on run 35992660962: attempt-1 job
# 107611868563 and attempt-2 job 107621676119 are one execution). The verdict
# comment names the job that actually RAN, so binding it to the carried id alone
# refuses a genuine verdict forever. This walks the earlier attempts of the run
# back to the attempt that executed the selected job and sets
# review_origin_job_id to that job id (or to the selected id itself when it was
# not carried over). A job that genuinely re-ran has new timestamps, matches
# nothing earlier, and still binds to its own id only. An EMPTY
# review_origin_diag means the answer was proven; every UNDECIDED case (a read
# failure, a job payload that cannot be fingerprinted, several matching jobs in
# one attempt) keeps the strict binding and records why in review_origin_diag,
# so the refusal never reports it as proven. Mirrors
# resolve_carried_over_origin_job_id in guarded-gh-pr-merge.sh; the parity is
# pinned by tests/test_carried_over_review_resolver_parity.py.
REVIEW_JOB_FINGERPRINT_JQ='if (.status == "completed") and ([.name, .started_at, .completed_at, .runner_name] | all(type == "string" and . != "")) then [.name, .started_at, .completed_at, .runner_name] else null end'
review_origin_job_id=""
review_origin_diag=""
review_origin_resolved="false"
resolve_carried_over_origin_job_id() {
  local repo="$1" job_id="$2" job_json meta run_id attempt fingerprint
  review_origin_resolved="true"
  review_origin_job_id="$job_id"
  review_origin_diag=""
  if ! job_json="$(gh api "repos/${repo}/actions/jobs/${job_id}" 2>&1)"; then
    review_origin_diag="gh api repos/${repo}/actions/jobs/${job_id} failed: ${job_json:0:200}"
    return 0
  fi
  if ! meta="$(printf '%s' "$job_json" \
      | jq -r "[(.run_id | tostring), (.run_attempt | tostring), ((${REVIEW_JOB_FINGERPRINT_JQ}) | tojson)] | join(\" \")" 2>&1)"; then
    review_origin_diag="gh api repos/${repo}/actions/jobs/${job_id} did not return a job object: ${meta:0:200}"
    return 0
  fi
  # The fingerprint is compact JSON and may hold spaces, so it is read last.
  read -r run_id attempt fingerprint <<<"$meta"
  if ! [[ "$run_id" =~ ^[0-9]+$ && "$attempt" =~ ^[0-9]+$ ]] || [[ "$fingerprint" == "null" ]]; then
    review_origin_diag="job ${job_id} is not a completed job with a run_attempt and a non-empty name, started_at, completed_at, runner_name"
    return 0
  fi
  walk_earlier_review_attempts "$repo" "$job_id" "$run_id" "$attempt" "$fingerprint"
}
# The attempt walk of resolve_carried_over_origin_job_id: from attempt $4-1 down
# to 1, follow the single job of run $3 whose fingerprint equals $5. An UNDECIDED
# step (a read failure, several matches) resets review_origin_job_id to $2 and
# sets review_origin_diag; an attempt with no match ends the walk as proven.
walk_earlier_review_attempts() {
  local repo="$1" job_id="$2" run_id="$3" attempt="$4" fingerprint="$5" earlier pages match=""
  for ((earlier = attempt - 1; earlier >= 1; earlier--)); do
    if ! pages="$(gh api --paginate --slurp "repos/${repo}/actions/runs/${run_id}/attempts/${earlier}/jobs?per_page=100" 2>&1)" \
      || ! match="$(printf '%s' "$pages" | jq -r --argjson fp "$fingerprint" \
        "[.[].jobs[]? | select((${REVIEW_JOB_FINGERPRINT_JQ}) == \$fp) | .id | tostring] | join(\",\")" 2>&1)"; then
      review_origin_job_id="$job_id"
      review_origin_diag="reading attempt ${earlier} of run ${run_id} failed: ${pages:0:200} ${match:0:200}"
      return 0
    fi
    [[ -n "$match" ]] || break
    if [[ "$match" == *,* ]]; then
      review_origin_job_id="$job_id"
      review_origin_diag="several jobs of attempt ${earlier} match job ${job_id} (${match})"
      return 0
    fi
    review_origin_job_id="$match"
  done
}

# A same-SHA verdict comment must belong to the SELECTED attempt, not merely
# cite the head SHA. The existence check above (verdict_count) proves a same-SHA
# bot verdict exists; this binding proves it is the SELECTED attempt's verdict.
#
# hstack#1392 (HIGH 2): this binding applies to BOTH SUCCESS and FAILURE
# authorities. A completed FAILURE must not be authenticated by an older
# attempt's PASS comment (infra-failure masking), and a selected manual SUCCESS
# must not be authenticated by an OLDER-RUN bot PASS comment that only happens to
# cite the same head SHA.
#
# hstack#1392 (HIGH 1): bind by CI JOB id — a comment carries the job link
# (``/actions/runs/<run_id>/job/<job_id>``) that produced it and the selected
# attempt exposes the same job id via its detailsUrl. The job id is regenerated
# per re-run attempt, so binding by job id authenticates the EXACT attempt (a
# bare run id, preserved across re-runs, cannot). When both are known the comment
# binds iff the job ids match, deterministically and independent of comment
# timing. A legacy comment (no job id) or an authority without a job id falls back
# to the conservative publication-window proof: a canonical bot verdict created
# strictly after the selected attempt startedAt, with every older attempt provably
# completed before that start (one-second precision, equality ambiguous → fails
# closed; missing timestamps cannot prove freshness).
# Enforce binding when it is EVALUABLE, degrading safely otherwise:
#   * the selected attempt exposes a job id (a real GitHub payload) — always
#     enforce, for SUCCESS and FAILURE alike (closes hstack#1392 HIGH 2), OR
#   * a completed FAILURE — fail closed even without a job id: an infrastructure
#     failure must never be authenticated by an older attempt's stale comment
#     (the pre-hstack#1392 FAILURE freshness contract; the window fallback in the
#     jq below still applies).
# When NEITHER holds (a SUCCESS authority GitHub did not stamp with a detailsUrl
# job id), the binding is not evaluable and the existence check above
# (verdict_count) stands — no weaker than the pre-hstack#1392 behavior for that
# shape. Real GitHub SUCCESS payloads always carry detailsUrl, so this degrade
# only affects incomplete rows, never a live merge decision.
bound_verdict_count="0"
binding_evaluable="false"
# Counts the bot-authored current-SHA verdict comments bound to the selected
# attempt; $1 is the originating job id of a carried-over selected job
# (hstack#2025), or empty to bind on the selected job id alone.
count_bound_verdict_comments() {
  printf '%s' "$comments_json" \
      | jq -r --arg marker "$verdict_sha_marker" --arg started "$ar_started_at" \
             --arg job_id "$ar_job_id" --arg run_id "$ar_run_id" \
             --arg origin_job_id "$1" \
             --arg window_proven "$ar_comment_window_proven" '
          # hstack#1392 (HIGH): the job/run id must come ONLY from the dedicated
          # ``**Run:**`` metadata line agent-review.sh emits — never the whole
          # body, whose LLM-authored findings may QUOTE an unrelated
          # ``/actions/runs/<r>/job/<j>`` URL that would otherwise shadow the
          # genuine link and reject the selected attempt (mirrors the anchored
          # extraction in guarded-gh-pr-merge.sh).
          def run_meta_line($body):
            ($body | split("\n") | map(select(test("^\\*\\*Run:\\*\\*"))) | (.[0] // ""));
          def comment_job_id($body):
            (run_meta_line($body)) as $line
            | if ($line | test("/actions/runs/[0-9]+/job/[0-9]+"))
              then ($line | match("/actions/runs/[0-9]+/job/([0-9]+)") | .captures[0].string)
              else "" end;
          def comment_run_id($body):
            (run_meta_line($body)) as $line
            | if ($line | test("/actions/runs/[0-9]+"))
              then ($line | match("/actions/runs/([0-9]+)") | .captures[0].string)
              else "" end;
          [.comments[]
            | select(.author.login == "github-actions[bot]" or .author.login == "github-actions")
            | select(.body | startswith("## Agent Review"))
            | select(.body | contains($marker))
            | select(.body | test("(?m)^\\*\\*Verdict:\\*\\* (PASS|FAIL)"))
            | (comment_job_id(.body)) as $cj
            | (comment_run_id(.body)) as $cr
            | select(
                # Tiered binding (hstack#1392): JOB id (per-attempt) when both
                # carry one; else RUN id (per-run fallback, e.g. the reviewer
                # token lacked actions:read so the comment is run-only); else the
                # publication window.
                if ($job_id != "" and $cj != "")
                then ($cj == $job_id or ($origin_job_id != "" and $cj == $origin_job_id))
                elif ($run_id != "" and $cr != "" and $cr != $run_id)
                # A comment citing a DIFFERENT run than the selected attempt is
                # rejected regardless of job-id precision (wrong-run comment); it
                # must not reach the timing-only window proof below.
                then false
                elif ($job_id == "" and $run_id != "" and $cr != "")
                # Run ids match and the selected attempt exposes no job id: run-id
                # binding is the finest proof. A job-precise attempt with a
                # run-only same-run comment instead degrades to the window proof —
                # GITHUB_RUN_ID is reused across reruns, so a shared run id cannot
                # authenticate one attempt over another (hstack#1392 HIGH 1).
                then $cr == $run_id
                else
                  ($window_proven == "true")
                  and ($started != "" and $started != "—")
                  and ((.createdAt // "") != "")
                  and ((.createdAt) > $started)
                end
              )
          ] | length
        ' 2>&1
}
# Sets bound_verdict_count, failing loudly on a jq error or a non-numeric count.
set_bound_verdict_count() {
  if ! bound_verdict_count="$(count_bound_verdict_comments "$1")"; then
    echo "pr-merge-preflight: jq failed to verify bound verdict comments for PR #$PR — $bound_verdict_count" >&2
    exit 1
  fi
  if ! [[ "$bound_verdict_count" =~ ^[0-9]+$ ]]; then
    echo "pr-merge-preflight: jq returned non-numeric bound_verdict_count='$bound_verdict_count' for PR #$PR" >&2
    exit 1
  fi
}
if [[ "$ar_job_id" != "" || "$ar_conclusion" == "FAILURE" ]]; then
  binding_evaluable="true"
  set_bound_verdict_count ""
  # hstack#2025: only when nothing binds, check whether the selected job is a
  # carried-over copy whose verdict names the originating attempt job.
  if [[ "$bound_verdict_count" == "0" && "$ar_job_id" != "" ]]; then
    resolve_carried_over_origin_job_id "$REPO" "$ar_job_id"
    if [[ "$review_origin_job_id" != "$ar_job_id" ]]; then
      set_bound_verdict_count "$review_origin_job_id"
    fi
  fi
fi
if [[ "$binding_evaluable" == "true" && "$bound_verdict_count" == "0" ]]; then
  # hstack#1392 (MEDIUM): name BOTH the selected attempt's job id and the job
  # id(s) observed on the same-SHA verdict comment(s), so a wrong-id / wrong-
  # attempt rejection is diagnosable from the log alone (``none`` = a legacy
  # comment carrying no job link; the window proof then governs).
  # hstack#1392 (HIGH): read the observed job id from the dedicated ``**Run:**``
  # metadata line, not the whole body — otherwise a finding QUOTING an unrelated
  # ``/actions/runs/<r>/job/<j>`` URL would be misreported as the comment's job id.
  if ! observed_job_ids="$(printf '%s' "$comments_json" \
    | jq -r --arg marker "$verdict_sha_marker" '
        def run_meta_line($body):
          ($body | split("\n") | map(select(test("^\\*\\*Run:\\*\\*"))) | (.[0] // ""));
        [.comments[]
          | select(.author.login == "github-actions[bot]" or .author.login == "github-actions")
          | select(.body | startswith("## Agent Review"))
          | select(.body | contains($marker))
          | select(.body | test("(?m)^\\*\\*Verdict:\\*\\* (PASS|FAIL)"))
          | (run_meta_line(.body)) as $line
          | (if ($line | test("/actions/runs/[0-9]+/job/[0-9]+"))
             then ($line | match("/actions/runs/[0-9]+/job/([0-9]+)") | .captures[0].string)
             # A run-only comment (reviewer token lacked actions:read) carries a
             # run id but no job id; report it as ``run:<id>`` — matching the
             # guarded-gh-pr-merge.sh observed-id convention — so a wrong-RUN
             # rejection names the observed run instead of a misleading ``none``.
             elif ($line | test("/actions/runs/[0-9]+"))
             then ("run:" + ($line | match("/actions/runs/([0-9]+)") | .captures[0].string))
             else "none" end)
        ] | (if length == 0 then "none" else (unique | join(",")) end)
      ' 2>&1)"; then
    # hstack#1392 (MEDIUM): jq captured its own stderr into observed_job_ids via
    # 2>&1; preserve that diagnostic in the log BEFORE overwriting it with the
    # ``unavailable`` fallback, so a failed diagnostic extraction is itself
    # diagnosable rather than silently reported as "unavailable".
    echo "pr-merge-preflight: jq failed extracting observed verdict-comment job id(s) for PR #$PR: ${observed_job_ids}" >&2
    observed_job_ids="unavailable"
  fi
  if [[ "$review_origin_resolved" != "true" ]]; then
    carried_over_note="not attempted (no selected job id)"
  elif [[ -n "$review_origin_diag" ]]; then
    carried_over_note="UNDECIDED, so only the selected job id binds: ${review_origin_diag}"
  elif [[ "$review_origin_job_id" != "$ar_job_id" ]]; then
    carried_over_note="job ${ar_job_id} was carried over unchanged from job ${review_origin_job_id} of an earlier attempt, which also binds"
  else
    carried_over_note="job ${ar_job_id} executed in its own attempt; it was not carried over"
  fi
  cat >&2 <<EOF
PRE-MERGE FAIL: no current-SHA Agent PR Review verdict comment binds to the selected attempt on head SHA $head_sha.
  name=$ar_name startedAt=$ar_started_at conclusion=$ar_conclusion job_id=${ar_job_id:-—}
  observed same-SHA verdict comment job id(s): ${observed_job_ids}
  carried-over resolution (hstack#2025): ${carried_over_note}

A verdict reaches guarded merge only when a bot-authored current-SHA PASS/FAIL
verdict carries the SELECTED attempt's CI job id (job_id above) — or, for a legacy
comment carrying no job link, was created strictly after the selected attempt
start with every older attempt provably completed first. An older-run/attempt or
overlapping comment cannot authenticate this selected verdict; re-run the reviewer
on the current head so it posts a verdict carrying the selected job id
(hstack#1392/#1395).
EOF
  exit 4
fi

# Step 3c: a recorded issue-disposition clearance must still match the
# LIVE issue text. Publishing the digest in the verdict accomplishes
# nothing on its own — this is where it is recomputed and enforced, so an
# issue narrowed for the review and restored afterwards cannot keep a
# green clearance on an untouched PR head (hstack#1533).
disposition_pr_json_file="$(mktemp)"
disposition_comments_file="$(mktemp)"
disposition_report_file="$(mktemp)"
printf '%s' "$pr_json" >"$disposition_pr_json_file"
printf '%s' "$comments_json" >"$disposition_comments_file"
disposition_rc=0
verify_disposition_issue_digests "$REPO" "$PR" "$disposition_pr_json_file" \
  "$disposition_report_file" "$disposition_comments_file" || disposition_rc=$?
if [[ "$disposition_rc" -ne 0 ]]; then
  echo "PRE-MERGE FAIL: an Agent Review verdict on PR #$PR records an issue-disposition clearance that no longer matches the live issue text, or that could not be re-verified:" >&2
  cat "$disposition_report_file" >&2
  cat >&2 <<'DISPOSITION_EOF'
A docs/dispositions/ record argues that a named issue is closable, and the
verdict records the sha256 of the exact issue text it judged. Push to the branch
so a fresh Agent Review grades the disposition against the CURRENT issue text,
or restore the text the recorded clearance was granted against. Refusing rather
than merging a clearance for text that no longer exists (hstack#1533).
DISPOSITION_EOF
  rm -f "$disposition_pr_json_file" "$disposition_comments_file" "$disposition_report_file"
  exit 11
fi
# Announce the POSITIVE result too, and only when a clearance was actually
# re-verified: a security check that leaves no trace cannot be shown to have run
# at all. Silent on the overwhelmingly common PR that records no digest, whose
# outcome is reported through ``log`` instead.
if grep -q '^verified ' "$disposition_report_file"; then
  cat "$disposition_report_file" >&2
else
  log "disposition clearance: $(tr '\n' ' ' <"$disposition_report_file")"
fi
rm -f "$disposition_pr_json_file" "$disposition_comments_file" "$disposition_report_file"

# Step 4: push-vs-pull_request CI runs agreement. GitHub fires CI on
# BOTH event types for the same SHA; ``statusCheckRollup`` aggregates
# their conclusions and can show "success" when only one event passed.
# (QTP #2364: push CI=success with select-lanes skips; pr CI=failure
# with full suite.) The fleet substrate's ``check-ci-agreement`` op
# inspects per-event runs and refuses merge on terminal disagreement.
ci_agreement_disabled="${HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED:-}"
if [[ "$ci_agreement_disabled" == "1" || "$ci_agreement_disabled" == "true" || "$ci_agreement_disabled" == "yes" ]]; then
  log "CI-agreement gate disabled via HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED."
elif [[ "$merge_gate_mode" == "review_and_no_conflict" ]]; then
  # CI results are not merge gates under the base merge.gate review gate (hstack#6696): a red run, on either
  # event, is fixed after the merge.
  echo "pr-merge-preflight: CI-agreement gate not applied: base merge.gate is review_and_no_conflict (hstack#6696)." >&2
else
  # Locate hstack.fleet importably: prefer the installed package, fall
  # back to ``$HSTACK_REPO/src`` (matching the pattern the bash
  # daemons use to import hstack.registry). A missing module is a
  # hard fail — silently passing the gate would defeat its purpose.
  fleet_pythonpath=""
  if ! python3 -c "import hstack.fleet" >/dev/null 2>&1; then
    if [[ -n "${HSTACK_REPO:-}" && -d "${HSTACK_REPO}/src/hstack/fleet" ]]; then
      fleet_pythonpath="${HSTACK_REPO}/src"
    else
      # Walk up from this script's location — works in worktrees that
      # set HSTACK_REPO indirectly or run from a checkout layout
      # without the env var.
      candidate="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/src"
      if [[ -d "$candidate/hstack/fleet" ]]; then
        fleet_pythonpath="$candidate"
      fi
    fi
    if [[ -z "$fleet_pythonpath" ]]; then
      cat >&2 <<EOF
PRE-MERGE FAIL: cannot import hstack.fleet to run the CI-agreement check.
Searched: pip-installed package; \$HSTACK_REPO/src; <repo>/src.
Set HSTACK_REPO, install hstack (pip install -e .[dev]), or set
HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED=1 to opt out of this gate.
EOF
      exit 7
    fi
  fi
  fleet_stderr_file="$(mktemp 2>/dev/null || echo "/tmp/fleet_ci_agreement_stderr.$$")"
  set +e
  if [[ -n "$fleet_pythonpath" ]]; then
    fleet_json="$(PYTHONPATH="$fleet_pythonpath${PYTHONPATH:+:$PYTHONPATH}" python3 -m hstack.fleet check-ci-agreement --pr "$PR" --repo "$REPO" --head-sha "$head_sha" 2>"$fleet_stderr_file")"
  else
    fleet_json="$(python3 -m hstack.fleet check-ci-agreement --pr "$PR" --repo "$REPO" --head-sha "$head_sha" 2>"$fleet_stderr_file")"
  fi
  fleet_rc=$?
  set -e
  fleet_stderr="$(cat "$fleet_stderr_file" 2>/dev/null || true)"
  rm -f "$fleet_stderr_file"
  if [[ "$fleet_rc" -ne 0 ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: hstack.fleet check-ci-agreement exited rc=$fleet_rc for PR #$PR.
Stderr: ${fleet_stderr}
Cannot verify push-vs-pull_request CI runs agree; refusing to merge.
Set HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED=1 only after diagnosing why.
EOF
    exit 7
  fi
  fleet_agreement="$(printf '%s' "$fleet_json" | jq -r '.agreement // false' 2>/dev/null || true)"
  fleet_inconclusive="$(printf '%s' "$fleet_json" | jq -r '.inconclusive // false' 2>/dev/null || true)"
  fleet_diagnostic="$(printf '%s' "$fleet_json" | jq -r '.diagnostic // ""' 2>/dev/null || true)"
  if [[ "$fleet_agreement" == "false" && "$fleet_inconclusive" == "false" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: push-vs-pull_request CI runs disagree on $head_sha.
$fleet_diagnostic

This is the QTP #2364 shape — one event-fork of CI passed (often with
select-lanes skipping most workloads) while the other reached a
failure conclusion. The aggregated PR statusCheckRollup can hide this
behind a single "success" marker. Auto-merging here would ship code
that actually failed CI on one event.

Resolve before merging:
  - Push a fix that addresses the failing run, then re-run preflight.
  - Or, if the disagreement is from intentional workflow design (one
    event-fork legitimately handles a different scope), pin the
    required-workflow list via HSTACK_REQUIRED_CI_WORKFLOWS so the
    disagreement check ignores the diverging workflow.

Opt out with HSTACK_DAEMON_FLEET_CI_AGREEMENT_DISABLED=1 only after
documenting WHY the disagreement is acceptable for this PR.
EOF
    exit 7
  fi
  if [[ "$fleet_inconclusive" == "true" ]]; then
    log "CI-agreement check inconclusive: $fleet_diagnostic — passing through."
  else
    log "CI-agreement check OK: $fleet_diagnostic"
  fi
fi

# Step 5: daemon-authored merge gate (Phase 6). A PR whose head ref
# starts with ``daemon-self-fix/`` was authored by the meta-fix loop
# (``hstack.daemon_self_fix``). It cannot merge without an
# operator-set ``daemon_self_fix`` label confirming the diff was
# reviewed. The branch prefix is the canonical signal because the
# daemon does NOT add its own GitHub label — keeps the operator-
# facing surface a single, intentional label rather than two coupled
# ones.
#
# Orthogonality with ultramerge: ``ultramerge`` governs the HIGH-
# finding deferral policy (Rule 1 → Rule 3); ``daemon_self_fix``
# governs operator review of daemon-authored diffs. Both can be set
# at once; neither implies the other. ``ultramerge`` does NOT
# bypass the daemon-authored gate, and the daemon-authored gate
# does NOT relax HIGH findings.
if [[ "$head_ref_name" == daemon-self-fix/* ]]; then
  if [[ "$daemon_self_fix_label" != "true" ]]; then
    cat >&2 <<EOF
PRE-MERGE FAIL: PR #$PR is daemon-authored (head ref \`$head_ref_name\`)
but the \`daemon_self_fix\` label is absent. Phase 6 requires an
operator to review the diff and add the label before merge:

  gh pr edit $PR --repo $REPO --add-label daemon_self_fix

The branch prefix \`daemon-self-fix/\` identifies PRs authored by
\`hstack.daemon_self_fix.meta_fix_step\`. \`ultramerge\` does NOT
bypass this gate — the two labels are orthogonal.
EOF
    exit 8
  fi
  log "Daemon-authored gate: head_ref=$head_ref_name carries daemon_self_fix label."
fi

# All preconditions met.
if [[ "$ultramerge_label" == "true" ]]; then
  ultramerge_summary="present — HIGH findings auto-defer via Rule 3 (label is the handler-agnostic signal; honor regardless of executor)"
else
  ultramerge_summary="absent — standard HIGH-block applies (Rule 1)"
fi

if [[ "$head_ref_name" == daemon-self-fix/* ]]; then
  daemon_authored_summary="daemon-authored (head $head_ref_name); daemon_self_fix label present — operator review confirmed"
else
  daemon_authored_summary="not daemon-authored"
fi

test_only_high_summary="not set on the base (every HIGH blocks)"
if [[ "$(sed -n 7p <<<"$merge_gate_knob_lines")" == "test_only_high" ]] && ! test_only_high_summary="$(bash "$(dirname "${BASH_SOURCE[0]}")/review_test_high_gate.sh" summary "$PR" "$REPO")"; then
  echo "PRE-MERGE FAIL: PR #$PR: the base names review.test_only_high but the head could not be classified by it (cause above)." >&2
  exit 1
fi
cat <<EOF
PRE-MERGE OK: PR #$PR is safe to merge against head SHA $head_sha
  - all required CI checks: SUCCESS or SKIPPED (legitimate)
  - Agent PR Review check: COMPLETED ($ar_conclusion)
  - verdict comment(s) for current SHA: $verdict_count
  - ultramerge label: $ultramerge_summary
  - review.test_only_high: $test_only_high_summary
  - daemon-authored gate: $daemon_authored_summary

This script does NOT decide whether the VERDICT allows merge — that
is governed by CLAUDE.md Rules 1, 2, 3, and the ultramerge rule:
  - PASS / PASS-with-MEDIUMs: defer MEDIUMs via Rule 3, merge parent.
  - FAIL with HIGH ≥ 1: blocked by Rule 1 UNLESS the PR carries the
    ``ultramerge`` label or review.test_only_high above says DEFERRABLE.
  - DESIGN_CONFLICT ≥ 1: always escalate via USER DECISION REQUIRED.

Ultramerge is HANDLER-AGNOSTIC: any caller (daemon, interactive
Claude Code, codex CLI, human operator) checks the label and applies
the same workflow. Toggle via:
  gh pr edit $PR --repo $REPO --add-label ultramerge      # apply
  gh pr edit $PR --repo $REPO --remove-label ultramerge   # revoke
EOF
exit 0
