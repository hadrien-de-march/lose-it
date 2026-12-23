#!/usr/bin/env bash
# main-ci-alembic-graph.sh -- judge the alembic graph of the checked-out tree (a step of main-ci.yml).
#
# Two migration PRs, each clean on its own base, fork the chain once both are merged: only the merged tree shows it.
# Reads files only, no database. A repository with no alembic environment prints nothing. PyYAML is fetched only
# where .hstack.yaml names alembic, into a directory of this run.
set -euo pipefail

if [[ -f .hstack.yaml ]] && grep -q alembic .hstack.yaml \
    && ! python3 -c 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("yaml") else 1)'; then
  alembic_deps="${RUNNER_TEMP:?main-ci-alembic-graph.sh: RUNNER_TEMP is not set}/hstack-alembic-deps-${GITHUB_RUN_ID:-0}-${GITHUB_RUN_ATTEMPT:-0}"
  python3 -m pip install --quiet --target "$alembic_deps" pyyaml
  export PYTHONPATH="${alembic_deps}${PYTHONPATH:+:$PYTHONPATH}"
fi
python3 scripts/check_alembic_migrations.py --tree HEAD --repo-root "$PWD"
