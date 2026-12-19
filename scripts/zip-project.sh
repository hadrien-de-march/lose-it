#!/usr/bin/env bash
# scripts/zip-project.sh — Create a clean project zip for handoffs.
# Usage: ./scripts/zip-project.sh [optional-title]
# Output: $LOSEIT_ZIPS/loseit-YYYY.MM.DD.HH.MM.SS-title.zip
#   (ZIP_PROJECT_DEST overrides the destination). The archive-name prefix and
#   the destination env var render from .hstack.yaml repo.zip_name_prefix and
#   repo.env_var_prefix, so no consumer inherits the names of another
#   (hstack#1994). The env var matches the <PREFIX>_ZIPS export of shell/hstack.zsh.

set -euo pipefail

TITLE="${1:-snapshot}"
TIMESTAMP=$(date +"%Y.%m.%d.%H.%M.%S")
ZIP_NAME_PREFIX='loseit'
FILENAME="${ZIP_NAME_PREFIX}-${TIMESTAMP}-${TITLE}.zip"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_ROOT="${ZIP_PROJECT_ROOT:-$(cd "$SCRIPT_DIR/.." && pwd -P)}"
ZIP_DEST="${ZIP_PROJECT_DEST:-${LOSEIT_ZIPS:-}}"

if [[ -z "$ZIP_DEST" ]]; then
  echo "ERROR: zip destination not set. Export \$LOSEIT_ZIPS or set ZIP_PROJECT_DEST." >&2
  exit 1
fi

cd "$PROJECT_ROOT"

# Every agent runtime's instruction assets: its instruction file and its
# asset directory. A consumer enables a runtime by carrying these files, so
# each entry is archived only when present. Listing a runtime here never
# forces it on a consumer that does not use it, while omitting one silently
# drops an enabled runtime's instructions from every handoff (hstack#1804:
# GROK.md and .grok were missing).
runtime_instruction_assets=(
  AGENTS.md
  CLAUDE.md .claude
  CODEX.md .codex
  GROK.md .grok
)

include_paths=()
for candidate in \
  "${runtime_instruction_assets[@]}" \
  .github \
  .gitignore \
  .hstack.yaml \
  README.md \
  coordination \
  docs \
  scripts \
  shell \
  src \
  tests \
  backend \
  frontend \
  docker-compose.yml \
  docker-compose.yaml \
  pyproject.toml \
  package.json \
  package-lock.json \
  pnpm-lock.yaml \
  yarn.lock \
  tsconfig.json \
  vite.config.ts \
  Dockerfile
do
  [[ -e "$candidate" ]] && include_paths+=("$candidate")
done

if [[ ${#include_paths[@]} -eq 0 ]]; then
  echo "ERROR: no known project files found under $PROJECT_ROOT to zip." >&2
  exit 1
fi

mkdir -p "$ZIP_DEST"

zip -r "${ZIP_DEST}/${FILENAME}" "${include_paths[@]}" \
  -x "*/__pycache__/*" "*/.mypy_cache/*" "*/.pytest_cache/*" \
     "*/.ruff_cache/*" "*/node_modules/*" "*/dist/*" "*/.venv/*" \
     "*/build/*" "*/.cache/*" "*/.claude/worktrees/*" "*.pyc"

SIZE=$(du -h "${ZIP_DEST}/${FILENAME}" | cut -f1)
echo "${ZIP_DEST}/${FILENAME} (${SIZE})"
