#!/usr/bin/env bash
# Print the interpreter the Main CI selector runs under: one that imports PyYAML.
#
# The selector reads .hstack.yaml with PyYAML. Homebrew's python3.12 on a macOS runner has none, and PEP 668 blocks
# installing into it, so the mode job failed in 11 s and stamped no verdict (hstack#3376).
#
# MAIN_CI_PYTHON, when set, is the interpreter, used as given. Unset, the helper takes the first of
# $HSTACK_CONTROL_PYTHON, python3.12 and python3 that is on PATH, reports Python 3.12 or newer, and either imports
# PyYAML or can build a venv (imports ensurepip): the candidate order of the control workflows' resolver,
# templates/ci/workflows/control-python.partial.j2. A consumer's Linux control boxes ship only python3 3.14, so a
# bare python3.12 default failed there (hstack#5886). None qualifies: it refuses, naming each candidate and what it
# said. A candidate whose PyYAML is there but does not import is not passed over: the helper refuses at once, with its
# traceback. The partial is inline workflow bash that this script cannot include, and this script runs from the checked
# out commit, which a workflow template cannot read: so each keeps its own loop, and
# tests/test_main_ci/test_main_ci_python_helper.py pins the order and the refusal wording of both.
#
# The chosen interpreter is printed by its resolved path when it imports yaml. When yaml is absent, the selector
# gets a venv with PyYAML only under RUNNER_TEMP, made on a job's first call and reused by its next ones;
# RUNNER_TEMP belongs to one job, so no two jobs share or race on a venv. An import that fails for any other reason
# fails here with its traceback instead of being papered over by a venv. Diagnostics go to stderr, because the
# caller captures stdout.
set -euo pipefail

skipped=""
found_version=""

# Record why one candidate was passed over; the refusal, or the notice when a later one wins, names them all.
skip() {
  skipped="${skipped}${skipped:+; }$1"
}

# Set found_version to "MAJOR.MINOR" of interpreter $2 (named $1), read from its stdout only: a warning on its
# stderr reaches the job log and is never parsed. Fails, after recording why, when it is not Python 3.12 or newer.
# A global, not a printed value, so that skip() runs in this shell and not in a command substitution.
python_version() {
  local name="$1" path="$2" version status=0
  version="$("${path}" -c 'import sys; print(*sys.version_info[:2])')" || status=$?
  if (( status != 0 )); then
    skip "${name} (${path}): the version probe exited ${status}, stdout '${version//$'\n'/ }' (its stderr is above)"
    return 1
  fi
  if ! [[ "${version}" =~ ^([0-9]+)\ ([0-9]+)$ ]]; then
    skip "${name} (${path}): printed '${version}' on stdout, not a version"
    return 1
  fi
  if (( BASH_REMATCH[1] < 3 || (BASH_REMATCH[1] == 3 && BASH_REMATCH[2] < 12) )); then
    skip "${name} (${path}): Python ${BASH_REMATCH[1]}.${BASH_REMATCH[2]}, older than 3.12"
    return 1
  fi
  found_version="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
}

# Fail the job on interpreter $1, whose PyYAML import failed with $2 for another reason than yaml being absent.
refuse_broken_yaml() {
  echo "::error title=Main CI refused::$1 has PyYAML but cannot import it; the traceback follows." >&2
  printf '%s\n' "$2" >&2
  exit 1
}

# Succeed when interpreter $2 (named $1, at version $3) imports PyYAML or can build a venv to install it into. A
# PyYAML that is there but broken ends the whole resolution (default_python runs in a command substitution, whose
# exit status set -e propagates): a later candidate would hide the traceback.
python_usable() {
  local name="$1" path="$2" version="$3" yaml_said pip_said
  if yaml_said="$("${path}" -c 'import yaml' 2>&1)"; then
    return 0
  fi
  [[ "${yaml_said}" == *"No module named 'yaml'"* ]] || refuse_broken_yaml "${path}" "${yaml_said}"
  if pip_said="$("${path}" -c 'import ensurepip' 2>&1)"; then
    return 0
  fi
  skip "${name} (${path}): Python ${version} imports neither PyYAML (${yaml_said##*$'\n'}) nor ensurepip, so it cannot build a venv for it (${pip_said##*$'\n'})"
  return 1
}

# Print the first candidate that qualifies, by its resolved path; refuse, naming every candidate, when none does.
default_python() {
  local candidate path version
  for candidate in "${HSTACK_CONTROL_PYTHON:-}" python3.12 python3; do
    [[ -n "${candidate}" ]] || continue
    if ! path="$(command -v -- "${candidate}")"; then
      skip "${candidate}: not on PATH"
      continue
    fi
    python_version "${candidate}" "${path}" || continue
    version="${found_version}"
    python_usable "${candidate}" "${path}" "${version}" || continue
    if [[ -n "${skipped}" ]]; then
      echo "::notice::Main CI selector Python: ${path} (Python ${version}); passed over: ${skipped}" >&2
    fi
    printf '%s\n' "${path}"
    return 0
  done
  echo "::error title=Main CI refused::no Python 3.12 or newer that imports PyYAML or can build a venv on runner ${RUNNER_NAME:-<unknown>}: tried HSTACK_CONTROL_PYTHON (${HSTACK_CONTROL_PYTHON:-unset}), python3.12 and python3. Each said: ${skipped:-nothing}. Install one, or set HSTACK_CONTROL_PYTHON (or MAIN_CI_PYTHON) in the runner environment to one." >&2
  return 1
}

if [[ -n "${MAIN_CI_PYTHON:-}" ]]; then
  if ! resolved="$(command -v -- "${MAIN_CI_PYTHON}")"; then
    echo "::error title=Main CI refused::the Main CI selector interpreter '${MAIN_CI_PYTHON}' (MAIN_CI_PYTHON) is not on PATH." >&2
    exit 1
  fi
else
  resolved="$(default_python)"
fi
if probe="$("${resolved}" -c 'import yaml' 2>&1)"; then
  printf '%s\n' "${resolved}"
  exit 0
fi
[[ "${probe}" == *"No module named 'yaml'"* ]] || refuse_broken_yaml "${resolved}" "${probe}"
venv="${RUNNER_TEMP:?is unset; scripts/main-ci-python.sh runs inside a GitHub Actions job}/main-ci-selector-python"
if [[ ! -x "${venv}/bin/python" ]]; then
  echo "::notice::${resolved} has no PyYAML; the Main CI selector runs from ${venv}, a venv with PyYAML only (hstack#3376)." >&2
  "${resolved}" -m venv "${venv}" >&2
  "${venv}/bin/python" -m pip install --quiet --disable-pip-version-check 'PyYAML>=6.0' >&2
fi
"${venv}/bin/python" -c 'import yaml' >&2
printf '%s\n' "${venv}/bin/python"
