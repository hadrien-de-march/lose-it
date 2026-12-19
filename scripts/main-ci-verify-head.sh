#!/bin/bash
# Prove the checked-out tree IS the supplied merge SHA, and that the commit is
# on the default branch.
#
# ``actions/checkout``'s ``ref:`` ASKS for the SHA; this script PROVES the
# runner produced it. A stale workspace, a partial fetch or a ref that resolved
# to something else all show up here as a mismatch instead of as a green
# verification of the wrong code. Reachability from the default branch is what
# makes this a MAIN CI verdict rather than a verdict on an arbitrary commit.
#
# On success it exports ``verified_sha`` -- the value the verdict job compares
# against, so a job that never reached this step exports nothing and can never
# be stamped green.
#
# Inputs (environment):
#   MERGE_SHA       the dispatched ``inputs.merge_sha``
#   DEFAULT_BRANCH  the repository default branch
#   GITHUB_OUTPUT   the step-output file
set -euo pipefail

actual="$(git rev-parse HEAD)"
if [ "${actual}" != "${MERGE_SHA}" ]; then
  echo "::error title=Main CI refused::checkout produced HEAD=${actual} but the dispatch asked for ${MERGE_SHA}. Refusing to test one commit and report on another."
  exit 1
fi
git cat-file -e "${MERGE_SHA}^{commit}"
# The landed merge commit is on the default branch by construction, so a
# failure here means the commit was rewritten out of history -- in which case
# stamping it green would attest to code that is no longer on main.
git fetch --no-tags --quiet origin "${DEFAULT_BRANCH}"
if ! git merge-base --is-ancestor "${MERGE_SHA}" FETCH_HEAD; then
  echo "::error title=Main CI refused::${MERGE_SHA} is NOT reachable from origin/${DEFAULT_BRANCH} ($(git rev-parse FETCH_HEAD)). A Main CI verdict may only be issued for a commit that is actually on the default branch."
  exit 1
fi
echo "HEAD=${actual} confirmed, and reachable from origin/${DEFAULT_BRANCH}."
echo "verified_sha=${actual}" >> "$GITHUB_OUTPUT"
