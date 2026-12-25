#!/usr/bin/env bash
# image-manifest.sh -- canonical pre-merge check run by guarded-gh-pr-merge.sh.
#
# Refuses a merge that leaves a slim container image without a script it runs. The images are declared in
# `.hstack.yaml` (`image_manifests`); with none declared this hook proves nothing, makes no network call and
# lets the merge proceed. The rule is scripts/image_manifest_check.py.
#
# Contract (every hook in merge_gate.pre_merge_checks_dir):
#   image-manifest.sh <owner/repo> <pr-number> <validated-head-sha> <base-ref>
# run from the repository root. Exit 0 lets the merge proceed; ANY non-zero refuses it, and no waiver reaches it.
set -euo pipefail

if [[ $# -ne 4 ]]; then
  echo "image-manifest: usage: image-manifest.sh <owner/repo> <pr-number> <head-sha> <base-ref> (got $# args)" >&2
  exit 2
fi

repo_root="$(git rev-parse --show-toplevel)"
checker="${repo_root}/scripts/image_manifest_check.py"
if [[ ! -f "$checker" ]]; then
  echo "image-manifest: ${checker} is missing -- refusing rather than merging unchecked. Re-run hstack sync to restore it." >&2
  exit 2
fi

exec python3 "$checker" merge-gate --repo-dir "$repo_root" --repo "$1" --pr "$2" --head "$3" --base-ref "$4"
