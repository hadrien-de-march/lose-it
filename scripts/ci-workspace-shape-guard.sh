#!/usr/bin/env bash
#
# ci-workspace-shape-guard.sh — refuse a CI job whose checkout is a
# PARTIAL clone, a SPARSE checkout, or an otherwise incomplete tree.
#
# Surface that triggered this script (measured 2026-09-08, hstack PR
# #1809, run 34188454031 attempt 2): a self-hosted runner's persistent
# workspace had been left, by something outside CI, as a ``blob:none``
# PARTIAL clone with a SPARSE pattern set —
#
#     core.sparseCheckout=true
#     remote.origin.promisor=true
#     remote.origin.partialclonefilter=blob:none
#     git sparse-checkout list -> a handful of directories
#
# ``actions/checkout@v4`` cannot repair that. It emitted 14
# ``Path '…' not uptodate; will not remove from working tree`` errors
# and then exited GREEN. The lane died four steps later on
# ``shasum: pyproject.toml: No such file or directory`` — a file the
# sparse pattern set had excluded — ran the cross-job fail-fast and
# cancelled its own run. The visible signal was "flaky CI": nothing in
# the log named the workspace, the sparse pattern set, or the runner.
# One of six workspaces in the pool carried the corruption, so roughly
# half the reruns of a two-workspace lane hit it and the other half
# passed, which is the shape that reads as flake rather than as a
# broken host.
#
# This guard turns that into the FIRST thing the lane says. It runs
# immediately after checkout, before any step that assumes the tree is
# whole, and refuses with a message naming the workspace, the runner,
# every offending setting, the paths git is deliberately not
# materialising, and the exact repair.
#
# Four independent assertions, because the corruption has two
# different signatures and only one of them is visible in
# ``git status``:
#
#   1. **Config.** ``core.sparseCheckout``, ``core.sparseCheckoutCone``
#      and every remote's ``promisor`` are Git BOOLEANS, so they are
#      read through git's OWN parser (``git config --type=bool --get``)
#      and only a value that parses TRUE is an offence. Every spelling
#      of "off" that git accepts — ``false``, ``0``, ``no``, ``off`` —
#      is the DISABLED state and is clean. That matters because a
#      healthy workspace legitimately carries both
#      ``core.sparseCheckout=0`` (what ``git sparse-checkout disable``
#      leaves behind) and ``remote.origin.promisor=false``: comparing
#      the RAW string against the literal ``false`` refused both.
#      A value git cannot parse as a Boolean at all is never read as a
#      pass — it stops the guard with exit 2, naming the key and the
#      value.
#
#      ``extensions.partialClone`` and
#      ``remote.<name>.partialclonefilter`` are NOT Booleans: their
#      values are the promisor remote's NAME (``origin``) and the
#      object filter SPEC (``blob:none``). They are read as strings,
#      and any value at all is an offence.
#
#      These settings are what MAKE the tree partial; they are also
#      what a rerun inherits, which is why a rerun on the same runner
#      reproduces exactly.
#
#   2. **Pattern set.** ``git sparse-checkout list`` must be empty, and
#      the ``info/sparse-checkout`` pattern file must not exist with
#      content — an inert pattern file is one ``core.sparseCheckout=true``
#      away from excluding the tree again. ``git sparse-checkout
#      disable`` does NOT remove that file (``builtin/sparse-checkout.c``
#      rewrites the config and the working tree only), so the printed
#      repair removes it explicitly; without that step the "repaired"
#      workspace is refused again by this very assertion.
#
#   3. **Materialisation census.** No tracked path may carry the
#      skip-worktree (``S``) or assume-unchanged (any LOWERCASE state
#      letter) bit, read from ``git ls-files -v``. This is the assertion
#      that catches the measured incident: sparse checkout implements
#      exclusion WITH the skip-worktree bit, so ``git status`` reports
#      the tree CLEAN while ``pyproject.toml`` is not on disk, and
#      ``git checkout --force`` will not materialise such a path. The
#      offence names the COUNT as well as the paths ("655 of 1376
#      tracked paths"), because the count is the reading that separates
#      a wholesale sparse exclusion from a stray bit on one file — and
#      it is the one reading ``git status`` cannot produce at all.
#      Repo-agnostic — it needs to know nothing about which files this
#      consumer's lanes read.
#
#   4. **Dirty tracked paths.** ``git status --porcelain
#      --untracked-files=no`` must be empty. ``actions/checkout`` has no
#      input that turns its ``not uptodate`` warnings into a failure, so
#      a tracked path left modified or deleted by a checkout that
#      "succeeded" is the only in-band trace of that class.
#
# Assertion 3 and assertion 4 are complements, not duplicates: a path
# git was TOLD to omit shows up only in 3, and a path something else
# deleted shows up only in 4.
#
# On top of those, ``CI_WORKSPACE_SHAPE_REQUIRE_PATHS`` names the paths
# THIS lane's first steps read (the dependency manifest, the source and
# test roots, …). It is a named-file cross-check on top of the
# repo-agnostic census, not a substitute for it: it turns
# "``shasum: pyproject.toml: No such file or directory`` four steps
# later" into "this workspace is missing pyproject.toml" at step one.
#
# The printed repair is TAILORED to what was actually found: it unsets
# exactly the keys this workspace has set, removes exactly this
# workspace's pattern file, and asks for the promisor refetch only when
# a partial-clone marker was found. Running the printed commands in
# order leaves a workspace this guard accepts — pinned by
# ``test_the_advertised_repair_makes_the_guard_pass``.
#
# Exit codes:
#
#   0  the workspace is a complete, non-sparse, non-partial checkout.
#   1  at least one assertion failed; every offence is named on stderr
#      together with the repair commands.
#   2  the guard itself could not establish the answer (the workspace is
#      not a git work tree, a setting is not a parsable Git Boolean, or
#      a ``git`` invocation failed for a reason other than "key not
#      set"). Never silently treated as a pass.
#
# Deliberately has NO disable knob. A guard whose refusal can be
# switched off by an environment variable gets switched off by the first
# lane it inconveniences, and this one refuses only states that are
# broken by construction.
#
# Configurable via environment variables:
#
#   CI_WORKSPACE_SHAPE_REQUIRE_PATHS  (default: empty)
#       Whitespace-separated paths, relative to the workspace, that must
#       exist. Empty means "run the repo-agnostic assertions only",
#       which is the right default for a canonical template: consumers
#       keep their dependency manifest in different places.
#
#   CI_WORKSPACE_SHAPE_MAX_NAMED_PATHS  (default: 20)
#       How many offending paths to name per assertion before
#       summarising the remainder as a count. The full list can be
#       thousands of entries on a sparse checkout of a large repo.
#
set -euo pipefail

WORKSPACE="${GITHUB_WORKSPACE:-$PWD}"
RUNNER="${RUNNER_NAME:-unknown (RUNNER_NAME unset)}"
MAX_NAMED_PATHS="${CI_WORKSPACE_SHAPE_MAX_NAMED_PATHS:-20}"

if ! [[ "$MAX_NAMED_PATHS" =~ ^[0-9]+$ ]] || [[ "$MAX_NAMED_PATHS" == "0" ]]; then
  echo "ci-workspace-shape-guard: CI_WORKSPACE_SHAPE_MAX_NAMED_PATHS must be a positive integer, got '$MAX_NAMED_PATHS'" >&2
  exit 2
fi

# Every offence found, one human-readable sentence each. Collected in
# full rather than short-circuiting on the first: an operator repairing
# a workspace by hand needs the whole list, and the measured incident
# had four settings plus 14 paths wrong at once.
offences=()

# The config keys this workspace actually has set to an offending value.
# The printed repair unsets exactly these, so every command it advertises
# applies to the workspace in front of the operator.
offending_config_keys=()

# How many of those are partial-clone markers (a promisor remote, a
# partial-clone filter, or the ``extensions.partialClone`` marker). Only
# a partial clone needs the ``git fetch --refetch`` step, and only that
# step needs a credential for ``origin``.
partial_clone_offences=0

# Absolute path of this workspace's sparse pattern file, resolved once in
# ``main`` so the repair can name the file it tells the operator to
# remove even when the pattern-set assertion was not the one that fired.
SPARSE_PATTERN_FILE=""

_git() {
  git -C "$WORKSPACE" "$@"
}

_fail_guard() {
  echo "ci-workspace-shape-guard: $1" >&2
  exit 2
}

# One config value verbatim, or the empty string when the key is not set.
# ``git config --get`` exits 1 with no output for a missing key, which
# is an answer and not a failure; any other non-zero exit is a real git
# failure. It RETURNS 3 rather than exiting, because every caller reads
# it through a command substitution — an ``exit`` inside one leaves only
# the subshell and the guard would carry on with an empty value.
_config_value() {
  local key="$1" value rc=0
  value="$(_git config --get "$key")" || rc=$?
  case "$rc" in
    0) printf '%s' "$value" ;;
    1) : ;;
    *)
      echo "ci-workspace-shape-guard: 'git config --get $key' failed with exit $rc in $WORKSPACE" >&2
      return 3
      ;;
  esac
}

# One Git BOOLEAN setting, normalised by git's own parser: prints
# ``true`` or ``false``, or nothing when the key is not set.
#
# ``git config --type=bool --get`` maps every spelling git accepts
# (``true``/``1``/``yes``/``on`` and ``false``/``0``/``no``/``off``, plus
# a valueless key as ``true``) onto the two words, exits 1 when the key
# is unset, and exits 128 when the value is not a Boolean at all. Reading
# the RAW string instead is what made ``core.sparseCheckout=0`` and
# ``remote.origin.promisor=false`` — both legitimate DISABLED states on a
# healthy workspace — read as offending.
#
# Asking GIT rather than reading ``.git/config`` is also what makes the
# answer correct under ``extensions.worktreeConfig``, which
# ``git sparse-checkout`` itself turns on: it writes
# ``core.sparseCheckout`` into ``.git/config.worktree``, which OVERRIDES
# ``.git/config``. Measured 2026-09-08 on a repaired fixture whose
# ``.git/config`` still read ``sparseCheckout = true`` while the
# effective value — the one git acts on, and the one this guard must
# judge — was ``false`` in the worktree config.
#
# Returns 3 on an unparsable value (or any other git failure) for the
# same command-substitution reason as ``_config_value``; the caller turns
# that into exit 2, so an unreadable setting is never read as a pass.
_bool_value() {
  local key="$1" value rc=0 raw raw_rc=0
  value="$(_git config --type=bool --get "$key")" || rc=$?
  case "$rc" in
    0) printf '%s' "$value" ;;
    1) : ;;
    *)
      raw="$(_git config --get "$key")" || raw_rc=$?
      [[ "$raw_rc" -eq 0 ]] || raw="<unreadable: 'git config --get $key' exited $raw_rc>"
      echo "ci-workspace-shape-guard: git config '$key' is set to '$raw', which git cannot parse as a Boolean ('git config --type=bool --get $key' exited $rc) in $WORKSPACE" >&2
      return 3
      ;;
  esac
}

# The assertions and the report live beside this file; see their headers for
# why they are sourced rather than run. ``BASH_SOURCE`` resolved first, because
# a symlinked script puts its LINK directory on the path and not the directory
# the file really lives in.
_shape_guard_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "${_shape_guard_dir}/ci-workspace-shape-checks.sh"
# shellcheck source=/dev/null
source "${_shape_guard_dir}/ci-workspace-shape-report.sh"

main() {
  if [[ ! -d "$WORKSPACE" ]]; then
    _fail_guard "workspace '$WORKSPACE' does not exist (GITHUB_WORKSPACE=${GITHUB_WORKSPACE:-<unset>})"
  fi
  if ! _git rev-parse --is-inside-work-tree >/dev/null; then
    # Two causes reach this line, and naming only the first misattributes
    # the second: the directory really is not a work tree, OR git refused
    # to read the repository config at all. A malformed value fatals HERE,
    # before any of the assertions below run — measured with
    # ``core.sparseCheckout=banana``, where git's own
    # ``fatal: bad boolean config value`` is the line that names the key.
    _fail_guard "'git rev-parse --is-inside-work-tree' failed in '$WORKSPACE', so its shape cannot be established: either it is not a git work tree, or git refused to read its config (a malformed config value fatals here first — git's own error, which names the key, is printed immediately above this line)"
  fi
  _resolve_sparse_pattern_file

  _check_forbidden_config
  _check_partial_clone_extension
  _check_promisor_remotes
  _check_sparse_pattern_set
  _check_materialisation_census
  _check_dirty_tracked_paths
  _check_required_paths

  if [[ "${#offences[@]}" -gt 0 ]]; then
    _report_and_refuse
    exit 1
  fi

  echo "ci-workspace-shape-guard: OK — $WORKSPACE on runner $RUNNER is a complete, non-sparse, non-partial checkout"
}

main "$@"
