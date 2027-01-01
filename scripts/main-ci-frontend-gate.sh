#!/usr/bin/env bash
# Main CI lane-delta gate (the donor's "frontend" leg, generalised to any lane).
#
# Usage: main-ci-frontend-gate.sh <stamp-file> <head-sha> <event-name> <lane-name>
#
# Decides whether one declared lane's leg of Main CI must run for a push to
# main. The donor consumer used it to skip its ~4-minute frontend leg
# (typecheck + build + tests) on a backend- or docs-only merge. The stamp file
# holds the SHA of the last main commit on which that leg RAN and PASSED; the
# gate diffs the CUMULATIVE <stamp>..<head> range — not the push's
# before..after — so a superseded run's files are still seen.
#
# WHICH paths affect the leg is the consumer's policy: the `paths` of the lane
# named <lane-name> under `.hstack.yaml` `ci_lanes`, or the leg of that name in
# `main_ci.gated_legs` (for a leg that is no lane), read by main_ci_policy.py in
# the ci_lanes dialect (last match wins). Nothing about a `frontend/` tree is
# written here. The skip is sound only when the lane's patterns cover every
# input of the leg; that is the consumer's declaration to keep true.
#
# Always leg-affecting, whatever the lane declares: the workflow that runs the
# leg, this gate, the policy reader, its rendered copy of the settings, and the policy file the gate read —
# `.hstack.yaml`, or wherever MAIN_CI_HSTACK_CONFIG points inside the checkout
# (it IS the declaration — editing the patterns must re-run the leg once).
#
# Prints exactly two lines: `run_frontend=true|false` and `reason=<token>`.
# Exit 0 on every classification outcome; every degraded state fails OPEN to
# run_frontend=true with a NAMED reason. Non-push events (the nightly schedule,
# workflow_dispatch) always run the leg: that is the <=24h full backstop. An
# unreadable policy or an undeclared lane is a real defect: exit 2, named.
#
#   MAIN_CI_HSTACK_CONFIG  the .hstack.yaml to read (default: the checkout's)
#   MAIN_CI_PYTHON         the interpreter (default: python3); without PyYAML it
#                          reads scripts/main_ci_gate_policy.json, rendered by hstack sync
#
# --no-renames for the same reason as the docs-only gate: a rename across the
# lane boundary would otherwise collapse to the side the patterns ignore.
#
# Guard test: tests/test_main_ci/test_main_ci_frontend_gate.py
set -euo pipefail

if [ "$#" -ne 4 ]; then
  echo "usage: main-ci-frontend-gate.sh <stamp-file> <head-sha> <event-name> <lane-name>" >&2
  exit 64
fi
STAMP_FILE="$1"
HEAD_SHA="$2"
EVENT_NAME="$3"
LANE="$4"
POLICY="$(dirname -- "${BASH_SOURCE[0]}")/main_ci_policy.py"
PYTHON="${MAIN_CI_PYTHON:-python3}"
TOPLEVEL="$(git rev-parse --show-toplevel)"
CONFIG="${MAIN_CI_HSTACK_CONFIG:-$TOPLEVEL/.hstack.yaml}"

emit() {
  printf 'run_frontend=%s\nreason=%s\n' "$1" "$2"
  exit 0
}

# A fail-open is a DETECTED problem: say which one on stderr, so a caller that
# captures only the two machine-readable lines still leaves it in the log.
fail_open() {
  printf 'main-ci-frontend-gate: %s — running the leg\n' "$2" >&2
  emit true "$1"
}

is_gate_infra() {
  case "$1" in
    .github/workflows/main-ci.yml) return 0 ;;
    scripts/main-ci-frontend-gate.sh) return 0 ;;
    scripts/main_ci_policy.py | scripts/main_ci_policy_files.py) return 0 ;;
    scripts/main_ci_gate_policy.json) return 0 ;;
    .hstack.yaml) return 0 ;;
    *) return 1 ;;
  esac
}

# Nightly schedule / manual dispatch: always run the leg (daily backstop; also
# re-advances the stamp so the diff base stays inside the fetch depth).
[ "$EVENT_NAME" = "push" ] || emit true "non-push-event:${EVENT_NAME}"

[ -f "$STAMP_FILE" ] || fail_open no-stamp "stamp file $STAMP_FILE does not exist"
STAMP="$(head -n1 "$STAMP_FILE")"
if ! [[ "$STAMP" =~ ^[0-9a-f]{40}$ ]]; then
  fail_open malformed-stamp "$(printf 'stamp file %s: first line %q is not a 40-character lowercase hex SHA' "$STAMP_FILE" "$STAMP")"
fi
# Loud probe: cat-file's stderr stays visible; the failure is HANDLED (fail
# open), not swallowed.
git cat-file -e "${STAMP}^{commit}" \
  || fail_open stamp-commit-unknown "stamp $STAMP from $STAMP_FILE is not a commit in this checkout"
# Force-push / orphaned-stamp guard; also fires when the stamp lies beyond the
# checkout's shallow fetch boundary.
git merge-base --is-ancestor "$STAMP" "$HEAD_SHA" \
  || fail_open stamp-not-ancestor "stamp $STAMP from $STAMP_FILE is not an ancestor of $HEAD_SHA"

DIFF_FILE="$(mktemp)"
trap 'rm -f "$DIFF_FILE"' EXIT
# -z: without it git QUOTES a path holding a tab, newline or non-ASCII byte, and
# the quoted spelling would match no pattern. NUL records are the only
# newline-safe form, so every reader below consumes them as such.
# PLUMBING, not `git diff`: `diff-tree` does not read the porcelain's diff.* UI
# config — `diff.relative` (drops every change outside the caller's
# subdirectory), `diff.ignoreSubmodules` (drops a changed submodule commit),
# colour, external drivers — each of which silently changes WHICH paths
# `git diff` lists. The flags then pin the rest explicitly;
# `--ignore-submodules=none` also overrides a `.gitmodules`
# `submodule.<name>.ignore`. The range is the whole tree, repository-relative,
# whatever the caller's directory or git config.
if ! git -C "$TOPLEVEL" diff-tree -r -z --name-only --no-renames --no-relative \
    --ignore-submodules=none --no-color --no-ext-diff "$STAMP" "$HEAD_SHA" > "$DIFF_FILE"; then
  fail_open diff-failed "git diff ${STAMP}..${HEAD_SHA} failed"
fi

while IFS= read -r -d '' p; do
  if [ -n "$p" ] && is_gate_infra "$p"; then
    echo "gate infrastructure change forces the ${LANE} leg: $p" >&2
    emit true "lane-change:$p"
  fi
done < "$DIFF_FILE"

# Assignment form: a policy-read failure or an undeclared lane (exit 2) aborts
# the gate here, loudly, instead of reading as "no path selected the lane".
FIRST_MATCH="$("$PYTHON" "$POLICY" --config "$CONFIG" --repo-root "$TOPLEVEL" --nul first-lane-match --lane "$LANE" < "$DIFF_FILE")"
if [ -n "$FIRST_MATCH" ]; then
  echo "path selected by lane ${LANE} forces its leg: $FIRST_MATCH" >&2
  emit true "lane-change:$FIRST_MATCH"
fi

echo "lane ${LANE}: no path in ${STAMP}..${HEAD_SHA} selects it" >&2
emit false lane-clean
