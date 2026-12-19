#!/usr/bin/env bash
# Run local quality gate checks for Python and/or frontend projects.
#
# Usage: ./scripts/run-local-quality-gate.sh [--backend] [--frontend] [any extra flags...]
#
# Repo-specific extension: if ``${REPO_ROOT}/scripts/run-local-quality-gate.local.sh``
# exists and is executable, this script delegates to it entirely (``exec``,
# passing every flag through). That lets downstream repos with custom
# tooling — QTP's Docker/Alembic/billing-bypass variant, for example —
# keep the canonical entrypoint name while owning the body. The hstack
# canonical stays minimal (ruff/mypy/pytest + optional frontend) and is
# only invoked when no local override is present.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="${QUALITY_GATE_REPO_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd -P)}"

# The default above is absolute (``pwd -P``), but a caller-supplied
# ``QUALITY_GATE_REPO_ROOT`` may be RELATIVE to the invocation directory. Several
# steps below run inside a subshell that has already cd-ed into the project
# directory, so a relative root is re-interpreted against the WRONG base there:
# ``QUALITY_GATE_REPO_ROOT=repo`` passes the ``-f`` existence check from the
# invocation directory and then resolves to ``repo/repo/...`` inside the
# subshell, which silently records the pytest step as a failure instead of
# running it. Normalise once, here, so every consumer of ``$REPO_ROOT`` is
# chdir-proof.
if [[ ! -d "$REPO_ROOT" ]]; then
  echo "run-local-quality-gate: repo root is not a directory: ${REPO_ROOT}" \
    "(QUALITY_GATE_REPO_ROOT=${QUALITY_GATE_REPO_ROOT:-unset}, cwd=$(pwd -P))" >&2
  exit 1
fi
REPO_ROOT="$(cd "$REPO_ROOT" && pwd -P)"

# --- isolation guard ---------------------------------------------------------
# Deliberately ABOVE the repo-local override below, and above the
# backend/frontend split. The override replaces the canonical ruff/mypy/pytest
# gate — that is its documented job — but it must NOT be able to switch off
# hstack's cross-repo-reference invariant: the override `exec`s away, so a guard
# placed after it never runs for exactly the consumers that have one (the
# QTP-shaped consumer this script documents). Running it here means every
# consumer is covered whether or not it overrides the gate body.
#
# A MISSING guard is a hard failure, not a warning. `check-isolation.sh` ships
# in the `agent-safety` group, whose `scripts/*` render whenever `scripts` does
# — the same group as THIS file — so one sync always writes both, and a consumer
# still on an older pin has the OLD gate, which has no isolation step at all.
# "Not synced yet" therefore cannot reach this branch: only a deliberate
# sync-exclude or a manual deletion can, and both are exactly the cases that
# must not report green. There is deliberately no env-var bypass — one would
# recreate the silent skip this branch exists to close.
ISOLATION_GUARD="${REPO_ROOT}/scripts/check-isolation.sh"
echo "=== Isolation Guard ==="
# `-f` alone answered "is there a regular file here", and every NO was reported
# as a deletion or a sync-exclude. A directory, a dangling symlink and a device
# node are broken INSTALLS with different remedies, and naming the wrong one
# sends the operator to re-run a sync that will not fix it (round-3 review).
# A SYMLINK is refused even when it resolves, and the test comes FIRST because
# `-f` and `-d` both follow the link. Pointing the guard at an external script
# that exits 0 made this gate report success over foreign tracked content, which
# is the silent skip the hard failure exists to prevent (round-7 review). Every
# rendered agent-safety script is a regular file, so no legitimate install is
# refused here.
if [[ -L "${ISOLATION_GUARD}" || ! -f "${ISOLATION_GUARD}" ]]; then
  if [[ -L "${ISOLATION_GUARD}" ]]; then
    if [[ -e "${ISOLATION_GUARD}" ]]; then
      isolation_guard_state="a SYMLINK (it resolves, but a link runs whatever it points at, which is not the managed content this gate is entitled to run)"
    else
      isolation_guard_state="a symlink whose target does not exist (dangling)"
    fi
  elif [[ -d "${ISOLATION_GUARD}" ]]; then
    isolation_guard_state="a DIRECTORY"
  elif [[ -e "${ISOLATION_GUARD}" ]]; then
    isolation_guard_state="present but not a regular file (a socket, FIFO or device node)"
  else
    isolation_guard_state="MISSING (nothing exists at that path)"
  fi
  echo "run-local-quality-gate: isolation guard unusable at ${ISOLATION_GUARD}:" \
       "it is ${isolation_guard_state}." \
       "It ships in the agent-safety template group alongside THIS file, so a" \
       "MISSING guard means it was excluded from the sync or deleted locally — not" \
       "that the consumer is behind; any other state is a broken install that a" \
       "sync will not repair on its own. Restore it with 'hstack sync' after" \
       "removing whatever occupies the path, or drop this gate's own file too if" \
       "the repo genuinely renders no hstack scripts." >&2
  exit 5
fi
if ! (cd "$REPO_ROOT" && bash scripts/check-isolation.sh); then
  echo "run-local-quality-gate: isolation guard FAILED (see above)." >&2
  exit 5
fi

# Delegate to repo-local override when present, forwarding all original
# arguments. The override is free to define its own flags (``--migrations``,
# ``--billing-bypass``, etc.) and orchestrate Docker stacks or anything
# else the consumer needs; the hstack-synced copy never inspects them.
#
# Two safeguards prevent silent bypass of the canonical ruff/mypy/pytest
# gate:
#   1. The override script must declare intent on its first line with
#      ``# hstack-quality-gate-override: 1``. Merely dropping in an
#      executable file is not enough — adding the marker is the moment a
#      reviewer can see the consumer is opting out.
#   2. We log a loud NOTICE line on stderr identifying the override path,
#      so CI logs and local invocations make the delegation visible
#      rather than burying it.
LOCAL_OVERRIDE="${REPO_ROOT}/scripts/run-local-quality-gate.local.sh"
LOCAL_OVERRIDE_MARKER='# hstack-quality-gate-override: 1'
if [[ -x "${LOCAL_OVERRIDE}" && " ${*:-} " != *" --static "* ]]; then
  if ! head -n 5 "${LOCAL_OVERRIDE}" | grep -Fxq "${LOCAL_OVERRIDE_MARKER}"; then
    echo "run-local-quality-gate: refusing to delegate to ${LOCAL_OVERRIDE}" \
         "— missing required opt-in marker '${LOCAL_OVERRIDE_MARKER}' in the" \
         "first 5 lines. Add the marker to the override file to confirm" \
         "the canonical ruff/mypy/pytest gate is being intentionally" \
         "replaced." >&2
    exit 4
  fi
  echo "run-local-quality-gate: NOTICE — delegating to repo-local override" \
       "${LOCAL_OVERRIDE} (canonical hstack gate skipped)." >&2
  exec "${LOCAL_OVERRIDE}" "$@"
fi

# The rest of this script lives in sibling parts (size cap, #1489), sourced below in their original order so
# every statement runs exactly as before, in this shell. Every part is checked before any loads: a missing one
# stops the run before anything partial executes. The directory is found without dirname (test harnesses run
# this script under a PATH holding only the tools they stub) and made absolute.
_run_local_quality_gate_dir="${BASH_SOURCE[0]%/*}"
[[ "$_run_local_quality_gate_dir" != "${BASH_SOURCE[0]}" ]] || _run_local_quality_gate_dir=.
[[ "$_run_local_quality_gate_dir" == /* ]] || _run_local_quality_gate_dir="$PWD/$_run_local_quality_gate_dir"
for _run_local_quality_gate_part in helpers run; do
  if [[ ! -f "$_run_local_quality_gate_dir/run-local-quality-gate-$_run_local_quality_gate_part.sh" ]]; then
    printf 'run-local-quality-gate: required part %s is missing; refusing to run partially\n' "$_run_local_quality_gate_dir/run-local-quality-gate-$_run_local_quality_gate_part.sh" >&2
    exit 1
  fi
done
unset _run_local_quality_gate_part
# shellcheck source=run-local-quality-gate-helpers.sh
source "$_run_local_quality_gate_dir/run-local-quality-gate-helpers.sh"
# shellcheck source=run-local-quality-gate-run.sh
source "$_run_local_quality_gate_dir/run-local-quality-gate-run.sh"
