#!/usr/bin/env bash
# hstack-quality-gate-override: 1
# The quality lane of a pull request runs what "Lose It tests" and the quality job of main run. The shared gate expects
# the tools in a [dev] extra; this repository keeps them in [dependency-groups] and uv.lock.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

uv="$(command -v uv || true)"
if [[ -z "$uv" ]]; then
  python3 -m venv .venv-uv
  .venv-uv/bin/python -m pip install --quiet uv
  uv=.venv-uv/bin/uv
fi
"$uv" sync --frozen --python 3.12
"$uv" run ruff check src tests
"$uv" run ruff format --check src tests
"$uv" run pytest
