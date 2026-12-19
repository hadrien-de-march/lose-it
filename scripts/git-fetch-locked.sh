#!/usr/bin/env bash
# Shell entry point of git_fetch_locked.py (hstack#5742): a drop-in for `git` whose subcommand is
# `fetch`, run under the clone's host fetch lock with a bounded retry of a lost ref-lock race only.
#   bash scripts/git-fetch-locked.sh [git global options] fetch [fetch arguments]
# Exit code: git's own; 2 for a usage error; 75 when the host fetch lock stayed held past its wait.
set -euo pipefail
exec python3 "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/git_fetch_locked.py" "$@"
