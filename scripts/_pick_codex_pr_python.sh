#!/usr/bin/env bash
# Sourceable helper: resolve a Python 3.11+ interpreter for the
# codex_own_pr package launchers (``codex-own-pr-daemon.sh``,
# ``codex-own-pr.sh``, ``codex-own-pr-batch.sh``).
#
# ``codex_own_pr/state.py`` imports ``datetime.UTC``, which only exists
# on CPython 3.11+. On macOS the system ``/usr/bin/python3`` is 3.9.6
# (Apple Command Line Tools); without a version guard each launcher
# ``exec python3 -m codex_own_pr ...`` reaches its first ``write_pulse``
# call and dies with an ``ImportError`` traceback that ends up in the
# daemon-loop's discarded stderr (hstack#634 defect 1).
#
# Behaviour:
#   * Probes named interpreters in order: ``python3.14``, ``python3.13``,
#     ``python3.12``, ``python3.11``. First one that resolves wins.
#   * Falls back to the unqualified ``python3`` only when it self-reports
#     ``sys.version_info >= (3, 11)``.
#   * Refuses to fall through to ``python3`` when its version is below
#     3.11, prints a loud actionable error naming the failing constraint
#     plus the interpreter actually found, and exits 1.
#   * On success exports ``CODEX_PR_PYTHON`` for the caller to ``exec``.
#
# Sourced (not exec'd) so failure modes terminate the calling launcher.
# Idempotent: re-sourcing is a no-op when ``CODEX_PR_PYTHON`` is already
# set and points at an interpreter that still exists.

# shellcheck shell=bash

# True when interpreter "$1" resolves on PATH AND self-reports 3.11+.
_codex_pr_python_is_supported() {
  command -v "$1" >/dev/null 2>&1 \
    && "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
      >/dev/null 2>&1
}

_codex_pr_pick_python() {
  # Operator override (``CODEX_PR_PYTHON`` already exported) is honored
  # only when the interpreter resolves AND self-reports 3.11+.  Without
  # the version probe a stale ``CODEX_PR_PYTHON=/usr/bin/python3`` on
  # macOS (3.9.6) bypasses the loud guard below and lets each launcher
  # hit the ``datetime.UTC`` import failure this helper exists to
  # prevent (#635 review MEDIUM).
  if [[ -n "${CODEX_PR_PYTHON:-}" ]] && _codex_pr_python_is_supported "$CODEX_PR_PYTHON"; then
    return 0
  fi
  local candidate
  for candidate in python3.14 python3.13 python3.12 python3.11; do
    if command -v "$candidate" >/dev/null 2>&1; then
      CODEX_PR_PYTHON="$candidate"
      export CODEX_PR_PYTHON
      return 0
    fi
  done
  if _codex_pr_python_is_supported python3; then
    CODEX_PR_PYTHON="python3"
    export CODEX_PR_PYTHON
    return 0
  fi
  _codex_pr_python_refuse
}

# No 3.11+ interpreter: name the constraint and what python3 actually is, then
# exit 1 -- this file is sourced, so the exit stops the calling launcher.
_codex_pr_python_refuse() {
  local found_python found_version
  if command -v python3 >/dev/null 2>&1; then
    found_python="$(command -v python3)"
    found_version="$(python3 -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || echo "unknown")"
  else
    found_python="(no python3 on PATH)"
    found_version="n/a"
  fi
  printf 'codex_own_pr: no Python >= 3.11 interpreter on PATH (need 3.11+ for datetime.UTC in codex_own_pr/state.py).\n' >&2
  printf '  searched: python3.14, python3.13, python3.12, python3.11, python3\n' >&2
  printf '  python3 resolved to: %s (version %s)\n' "$found_python" "$found_version" >&2
  printf '  install Python 3.11+ (e.g. ``brew install python@3.12``) or set PATH to a 3.11+ interpreter and retry.\n' >&2
  exit 1
}

_codex_pr_pick_python
