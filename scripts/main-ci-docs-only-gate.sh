#!/usr/bin/env bash
# Main CI docs-only lane gate.
#
# Usage: main-ci-docs-only-gate.sh <stamp-file> <head-sha>
#
# Decides whether the Main CI pytest lanes must run for a push to main. The
# stamp file holds the SHA of the last main commit whose FULL test lanes ran and
# passed; the gate diffs the CUMULATIVE <stamp>..<head> range — not the push's
# before..after — so a merge-train supersession (code commit A's pending run
# replaced by docs commit B) still sees A's code files and runs the full suite.
#
# Prints exactly two lines: `run_tests=true|false` and `reason=<token>`.
# Exit 0 on every classification outcome. Every degraded state fails OPEN to
# run_tests=true with a NAMED reason — the gate may only skip when the range is
# provably pytest-inert Markdown. The reason is also what
# main_ci_mode_select.py reads to decide whether the range is provable.
#
# WHICH Markdown is inert is the consumer's policy, read from `.hstack.yaml`
# `main_ci.docs_inert_paths` (ci_lanes path dialect, last match wins) by
# main_ci_policy.py. A doc a test reads is excluded there with a leading `!`,
# or by a row of the list `main_ci.docs_read_file` names (main_ci_docs_read.py);
# a list that cannot be used runs the tests (`docs-read-file-unusable`);
# a NON-.md file is never inert, whatever the patterns say, and neither is the
# policy file the gate read, wherever it lives in the checkout. An unreadable
# policy is a real defect, not a classification: the gate exits 2 naming the
# file and key rather than guessing.
#
#   MAIN_CI_HSTACK_CONFIG  the .hstack.yaml to read (default: the checkout's)
#   MAIN_CI_PYTHON         the interpreter (default: python3); without PyYAML it
#                          reads scripts/main_ci_gate_policy.json, rendered by hstack sync
#
# The diff uses --no-renames: default rename detection collapses a code->md
# rename (`git mv foo.py docs/foo.md`) into a single row for the .md side,
# hiding the source-side .py deletion — which IS pytest-visible. --no-renames
# lists both sides, so the deletion fails closed.
#
# Guard test: tests/test_main_ci/test_main_ci_docs_only_gate.py
set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "usage: main-ci-docs-only-gate.sh <stamp-file> <head-sha>" >&2
  exit 64
fi
STAMP_FILE="$1"
HEAD_SHA="$2"
POLICY="$(dirname -- "${BASH_SOURCE[0]}")/main_ci_policy.py"
PYTHON="${MAIN_CI_PYTHON:-python3}"
TOPLEVEL="$(git rev-parse --show-toplevel)"
CONFIG="${MAIN_CI_HSTACK_CONFIG:-$TOPLEVEL/.hstack.yaml}"

emit() {
  printf 'run_tests=%s\nreason=%s\n' "$1" "$2"
  exit 0
}

# A fail-open is a DETECTED problem: say which one on stderr, so a caller that
# captures only the two machine-readable lines still leaves it in the log.
fail_open() {
  printf 'main-ci-docs-only-gate: %s — running the full suite\n' "$2" >&2
  emit true "$1"
}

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

# Route the diff through a REAL file, not a process substitution: its exit
# status is invisible to `set -e`, and a failed git diff would look like an
# EMPTY range -> silent skip.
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

# A policy-read failure (exit 2) aborts the gate here, loudly, instead of reading
# as "every path was inert". Exit 3 is the list of documents alone: run the tests.
POLICY_RC=0
FIRST_NON_INERT="$("$PYTHON" "$POLICY" --config "$CONFIG" --repo-root "$TOPLEVEL" --nul first-non-inert < "$DIFF_FILE")" \
  || POLICY_RC=$?
[ "$POLICY_RC" -ne 3 ] || fail_open docs-read-file-unusable "the list of documents that tests read cannot be used"
[ "$POLICY_RC" -eq 0 ] || exit "$POLICY_RC"
if [ -n "$FIRST_NON_INERT" ]; then
  echo "non-inert path forces full suite: $FIRST_NON_INERT" >&2
  emit true "non-inert:$FIRST_NON_INERT"
fi

# An empty range (stamp tree == HEAD tree, e.g. a rerun of the stamped SHA)
# lands here too: sound by construction — that tree already passed.
echo "docs-only: every path in ${STAMP}..${HEAD_SHA} is pytest-inert Markdown" >&2
emit false docs-only
