#!/usr/bin/env bash
# Classify a failed GitHub Actions run as INFRA-cause vs CODE-cause.
#
# Thin bash wrapper over ``hstack.registry.ci_failure_classifier.classify``
# so the claude bash daemon can ask the question without re-implementing
# the signal table or the gh-API parsing in shell.
#
# Usage:
#   scripts/classify-ci-failure.sh <run-id> <repo>
#
# Argv 1: GitHub Actions run-id (integer).
# Argv 2: GitHub repo slug, e.g. ``owner/name``.
#
# Stdout: JSON ``{category, matched_signal, evidence_excerpt,
#                 failed_jobs, run_id}``; ``category`` is one of
#                 ``infra`` | ``code`` | ``uncertain``.
#
# Exit codes:
#   0  classification complete (see JSON).
#   1  usage error (bad argv count, non-integer run-id).
#   2  gh / python failure — caller MUST treat as ``uncertain`` and
#      fall back to today's CI_FAILED behavior.

set -euo pipefail

if [[ $# -ne 2 ]]; then
  printf 'usage: %s <run-id> <repo>\n' "$0" >&2
  exit 1
fi

run_id="$1"
repo="$2"

if ! [[ "$run_id" =~ ^[0-9]+$ ]]; then
  printf 'classify-ci-failure: run-id %q is not an integer\n' "$run_id" >&2
  exit 1
fi
if ! [[ "$repo" =~ ^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$ ]]; then
  printf 'classify-ci-failure: repo %q is not <owner>/<name>\n' "$repo" >&2
  exit 1
fi

# Locate the hstack source tree so ``hstack.registry.ci_failure_classifier``
# imports cleanly even when this script is invoked outside an installed
# hstack environment (e.g. consumer repos before ``pip install hstack``).
# Mirrors ``_registry_resolve_hstack_src`` in claude-own-pr-daemon.sh —
# canonical first, then walk up from this script's location for the
# self-running case where hstack is its own consumer.
_locate_hstack_src() {
  if [[ -n "${HSTACK_REPO:-}" && -d "${HSTACK_REPO}/src/hstack/registry" ]]; then
    printf '%s\n' "${HSTACK_REPO}/src"
    return 0
  fi
  # Walk up from the script's directory looking for ``src/hstack/registry``.
  # The canonical copy lives at ``<repo>/templates/scripts/`` (two levels
  # up); the in-repo mirror lives at ``<repo>/scripts/`` (one level up);
  # the in-package mirror lives at ``<install>/site-packages/hstack/
  # resources/templates/scripts/`` (where ``src/hstack/registry`` does
  # not exist — we'll bail at the root and let the caller install hstack
  # properly). Walking covers the first two cases without hard-coding
  # the directory layout.
  local probe
  probe="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  while [[ "$probe" != "/" && -n "$probe" ]]; do
    if [[ -d "${probe}/src/hstack/registry" ]]; then
      printf '%s\n' "${probe}/src"
      return 0
    fi
    probe="$(dirname "$probe")"
  done
  return 1
}

hstack_src="$(_locate_hstack_src)" || {
  printf 'classify-ci-failure: cannot locate hstack source tree (set HSTACK_REPO or run from a checkout containing src/hstack/registry)\n' >&2
  exit 2
}

# Run the classifier under an isolated PYTHONPATH so a polluted
# parent env can't ride along.
PYTHONPATH="${hstack_src}${PYTHONPATH:+:$PYTHONPATH}" python3 - "$run_id" "$repo" <<'PY' || exit 2
import json
import sys

from hstack.registry.ci_failure_classifier import classify

run_id = int(sys.argv[1])
repo = sys.argv[2]
result = classify(run_id=run_id, repo=repo)
print(json.dumps(result.to_dict()))
PY
