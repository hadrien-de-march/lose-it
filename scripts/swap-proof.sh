#!/usr/bin/env bash
# swap-proof.sh -- prove that a guard test goes red when the bug it guards against is put back.
#
#   scripts/swap-proof.sh --file src/pkg/mod.py --test 'tests/test_mod.py::test_guard' -- sed -i.bak 's/>=/>/' src/pkg/mod.py
#
# The bug goes into a throwaway copy of HEAD, never into this checkout, and the test runs on a CI runner by default.
# Exit 0 proven, 1 not proven, 2 refused, 3 proven but the copy was not removed, 75 no test result, 128+N on signal N.
# Everything is in scripts/swap_proof.py; --help prints the options and the `swap_proof` settings of .hstack.yaml.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$SCRIPT_DIR/swap_proof.py" "$@"
