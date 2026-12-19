#!/usr/bin/env bash
# Prepare the canonical Main CI heavy lane's toolchain before the quality gate:
# a FRESH Python dev venv (its bin/ prepended to $GITHUB_PATH) and the
# frontend's node_modules, each only when the checkout has that half.
#
# WHY A SCRIPT, NOT ci.yml's INLINE STEPS. ci.yml's quality lane checks out a PR
# HEAD, which can predate any script this repo ships, so its env steps must stay
# inline. Main CI checks out a commit ON the default branch, which carries this
# script by construction; keeping it here keeps main-ci.yml small and makes the
# body executable by a test (tests/test_main_ci_prepare_env.py).
#
# WHY A FRESH VENV EVERY RUN, NOT A KEYED CACHE. This run is the verification a
# waived merge owes; testing it against a venv built for OTHER pins is how Main
# CI would stamp a commit green that its own dependencies would fail. A reuse
# key has to model every dependency source pip reads (-r/-c includes, line
# continuations, setuptools dynamic `file =` metadata, ...), and each model
# missed one (review rounds 3-7 on hstack#2212). A venv built from scratch from
# the checked-out manifests has no key to get wrong. Speed comes from pip's own
# wheel cache, which is keyed by what pip actually resolved. Main CI runs per
# waived merge or per schedule tick, never per PR, so the rebuild is affordable.
#
# Environment:
#   MAIN_CI_PYTHON_BIN   interpreter to build the venv with (default python3.12)
#   MAIN_CI_VENV_DIR     where the per-run venv lives (default $RUNNER_TEMP/main-ci-venv)
#   GITHUB_PATH          the runner's PATH file (required)
set -euo pipefail

: "${GITHUB_PATH:?GITHUB_PATH must name the runner PATH file}"
PYTHON_BIN="${MAIN_CI_PYTHON_BIN:-python3.12}"
VENV_DIR="${MAIN_CI_VENV_DIR:-${RUNNER_TEMP:?RUNNER_TEMP or MAIN_CI_VENV_DIR must name a per-run directory}/main-ci-venv}"
REPO_ROOT="$(git rev-parse --show-toplevel)"

project_dir() {
  if [[ -f "${REPO_ROOT}/backend/pyproject.toml" ]]; then
    printf '%s\n' "${REPO_ROOT}/backend"
  elif [[ -f "${REPO_ROOT}/pyproject.toml" ]]; then
    printf '%s\n' "${REPO_ROOT}"
  fi
}

install_spec() {
  local dir="$1"
  "${PYTHON_BIN}" - "${dir}/pyproject.toml" <<'PYSPEC'
import sys, tomllib
from pathlib import Path
data = tomllib.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
project = data.get("project")
if not project:
    print("tool-only")
elif "dev" in project.get("optional-dependencies", {}) or (
    # A dev extra declared through setuptools dynamic metadata is still the
    # [dev] extra pip installs; missing it would install no dev tools.
    "optional-dependencies" in project.get("dynamic", [])
    and "dev" in data.get("tool", {}).get("setuptools", {}).get("dynamic", {}).get("optional-dependencies", {})
):
    print("project-with-dev")
else:
    print("project-no-dev")
PYSPEC
}

install_deps() {
  local dir="$1" venv="$2" shape
  shape="$(install_spec "${dir}")"
  case "${shape}" in
    project-with-dev) "${venv}/bin/pip" install --quiet -e "${dir}[dev]" ;;
    project-no-dev) "${venv}/bin/pip" install --quiet -e "${dir}" ;;
    tool-only)
      "${venv}/bin/pip" install --quiet ruff mypy pytest pytest-asyncio
      if [[ -f "${dir}/requirements.txt" ]]; then
        "${venv}/bin/pip" install --quiet -r "${dir}/requirements.txt"
      fi
      ;;
    *) echo "main-ci-prepare-env: unrecognised pyproject shape '${shape}' in ${dir}/pyproject.toml" >&2; exit 3 ;;
  esac
}

prepare_python() {
  local dir
  dir="$(project_dir)"
  if [[ -z "${dir}" ]]; then
    echo "main-ci-prepare-env: no pyproject.toml at ${REPO_ROOT}/backend or ${REPO_ROOT}; no Python venv to prepare."
    return 0
  fi
  command -v "${PYTHON_BIN}" >/dev/null || { echo "::error::main-ci-prepare-env: ${PYTHON_BIN} is not on PATH on runner ${RUNNER_NAME:-unknown}; install it (e.g. brew install python@3.12) or set MAIN_CI_PYTHON_BIN." >&2; exit 1; }
  if [[ -e "${VENV_DIR}" ]]; then
    echo "::error::main-ci-prepare-env: ${VENV_DIR} already exists; a per-run venv must start empty, and this script never deletes a directory it did not create. Point MAIN_CI_VENV_DIR at a fresh path." >&2
    exit 2
  fi
  echo "main-ci-prepare-env: building a fresh venv at ${VENV_DIR} from the checked-out manifests."
  "${PYTHON_BIN}" -m venv "${VENV_DIR}"
  "${VENV_DIR}/bin/pip" install --quiet --upgrade pip
  install_deps "${dir}" "${VENV_DIR}"
  "${VENV_DIR}/bin/python" --version
  echo "${VENV_DIR}/bin" >> "${GITHUB_PATH}"
}

prepare_frontend() {
  local dir=""
  if [[ -f "${REPO_ROOT}/frontend/package.json" ]]; then
    dir="${REPO_ROOT}/frontend"
  elif [[ -f "${REPO_ROOT}/package.json" ]]; then
    dir="${REPO_ROOT}"
  fi
  if [[ -z "${dir}" ]]; then
    echo "main-ci-prepare-env: no package.json; no frontend deps to install."
    return 0
  fi
  command -v npm >/dev/null || { echo "::error::main-ci-prepare-env: ${dir}/package.json is present but npm is not on PATH on runner ${RUNNER_NAME:-unknown}." >&2; exit 1; }
  if [[ -f "${dir}/package-lock.json" ]]; then
    (cd "${dir}" && npm ci --no-audit --no-fund)
  else
    (cd "${dir}" && npm install --no-audit --no-fund)
  fi
}

prepare_python
prepare_frontend
