#!/usr/bin/env python3
"""Refuse a merge that leaves a slim image's script manifest short of what the image runs.

A slim image ships only the files its manifest lists. A listed script that gains an import, or a deploy helper
that starts running ``python -m <package>.<x>`` inside the image, needs one more line in the manifest; without it
the image build or the deploy dies, long after the merge. A test that knows the rule does not help where the test
lanes are not merge gates, so the rule is a merge check of its own. The images are declared in ``.hstack.yaml``
(``image_manifests``, see ``image_manifest_config.py``); a repository that declares none gets no output.

* ``merge-gate`` is run by ``guarded-gh-pr-merge.sh`` through ``pre-merge-checks.d/image-manifest.sh`` on every
  route. It judges the tree the merge would leave, from the CURRENT base tip and the validated head, and refuses
  a finding the merge INTRODUCES. One the base already carries is printed and blocks nothing, so a red default
  branch never blocks its own repair.
* ``check`` judges a working tree, where every finding fails: for a local run, or as one of
  ``quality.static_gates``.

Each side is read with its own ``.hstack.yaml``, so a change may move a manifest together with its entry. An
image the merge stops declaring is named in the output.

Exit codes: 0 nothing introduced; 1 a finding, the merge is refused; 2 something could not be read, which is not
clean and also refuses.

Guard test: tests/test_image_manifest_check.py
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from check_runner_targets import CheckError, config_mapping  # noqa: E402 - sys.path bootstrap must precede the import
from conflict_autoresolve_git import GitUnreadableError, file_at, git, read_merge  # noqa: E402 - same bootstrap
from image_manifest_config import SECTION, ImageManifest, ImageManifestConfigError  # noqa: E402 - same bootstrap
from image_manifest_contract import ContractUnreadableError, Finding, findings  # noqa: E402 - same bootstrap
from image_manifest_git import (  # noqa: E402 - same bootstrap
    CONFIG_PATH,
    declared_images,
    fetch_union,
    images_at,
    origin_slug,
    snapshot_from_checkout,
    snapshot_from_tree,
)

NAME = "image-manifest"
EXIT_CLEAN, EXIT_DEFECT, EXIT_UNREADABLE = 0, 1, 2


@dataclass(frozen=True)
class Verdict:
    """The findings of the merged tree, split by whether the base already carries them."""

    base: str
    head: str
    introduced: tuple[Finding, ...]
    inherited: tuple[Finding, ...]
    dropped: tuple[str, ...]
    unread: tuple[str, ...] = ()  # what the base alone could not state


def _reads(path: str, images: tuple[ImageManifest, ...]) -> bool:
    return path == CONFIG_PATH or any(path in (image.manifest, *image.callers)
                                      or path.startswith(f"{image.scripts_dir}/") for image in images)


def _base_side(repo: Path, base: str) -> tuple[tuple[ImageManifest, ...], set[tuple[str, str, str]], list[str]]:
    """The base's images, what they already fall short of, and why any of it is unreadable.

    What the base cannot state excuses nothing and refuses nothing, so the change that repairs it can merge.
    """
    try:
        images = images_at(repo, base)
    except (CheckError, ImageManifestConfigError) as exc:
        return (), set(), [str(exc)]
    known: set[tuple[str, str, str]] = set()
    unread = []
    for image in images:
        try:
            known |= {found.identity for found in findings(image, snapshot_from_tree(repo, base, image))}
        except ContractUnreadableError as exc:
            unread.append(str(exc))
    return images, known, unread


def evaluate_union(repo: Path, base: str, head: str) -> Verdict:
    """The contract on the merge of ``head`` into ``base``, compared with ``base`` alone."""
    merge = read_merge(repo, base, head)
    base_images, known, unread = _base_side(repo, base)
    conflicted = [item.path for item in merge.conflicts]
    images = () if CONFIG_PATH in conflicted else images_at(repo, merge.tree)
    blocking = [path for path in conflicted if _reads(path, (*base_images, *images))]
    if blocking:
        raise ContractUnreadableError(f"merging {head[:12]} into {base[:12]} conflicts in {', '.join(blocking)}; "
                                      "resolve the conflict first")
    union = [found for image in images for found in findings(image, snapshot_from_tree(repo, merge.tree, image))]
    return Verdict(base, head, tuple(found for found in union if found.identity not in known),
                   tuple(found for found in union if found.identity in known),
                   tuple(sorted({image.name for image in base_images} - {image.name for image in images})),
                   tuple(unread))


def render(verdict: Verdict, label: str) -> str:
    into = f"{label} ({verdict.head[:12]}) into {verdict.base[:12]}"
    lines = [f"{NAME}: OK: merging {into} introduces no gap"]
    if verdict.introduced:
        lines = [f"{NAME}: REFUSED: merging {into} leaves an image short of what it runs:",
                 *(f"  - [{found.image}] {found.message}" for found in verdict.introduced),
                 "  Correct the manifest (one path per line) in this pull request."]
    if verdict.inherited:
        lines += [f"  Already on {verdict.base[:12]}, so it does not block this merge:",
                  *(f"  - [{found.image}] {found.message}" for found in verdict.inherited)]
    lines += [f"  {verdict.base[:12]} alone is unreadable, so none of it counts as already there: {why}"
              for why in verdict.unread]
    lines += [f"  This merge stops declaring image {name} in {CONFIG_PATH}; it is no longer checked."
              for name in verdict.dropped]
    return "\n".join(lines)


def _declared_locally(root: Path, base_ref: str) -> bool:
    """Whether the checkout, or the base branch as it was last fetched, names the block at all.

    Read before any network call, so a merge in a repository without slim images costs nothing and cannot fail
    here. A repository's first entry is therefore judged from the merge after the one that adds it.
    """
    path = root / CONFIG_PATH
    if path.is_file() and SECTION in path.read_text(encoding="utf-8"):
        return True
    ref = f"refs/remotes/origin/{base_ref}"
    if not git(root, "for-each-ref", "--format=%(refname)", ref).strip():
        return False
    return SECTION in (file_at(root, ref, CONFIG_PATH) or "")


def _repository(root: Path) -> str:
    """``repo.github`` of the checkout's config: the repository whose images are declared here."""
    config = config_mapping((root / CONFIG_PATH).read_text(encoding="utf-8"), CONFIG_PATH)
    block = config.get("repo")
    name = block.get("github") if isinstance(block, dict) else None
    if not isinstance(name, str) or not name:
        raise CheckError(f"{root / CONFIG_PATH}: `repo.github` must name owner/repository")
    return name


def run_merge_gate(args: argparse.Namespace) -> int:
    if not _declared_locally(args.repo_dir, args.base_ref):
        return EXIT_CLEAN
    guarded = _repository(args.repo_dir)
    if args.repo.lower() != guarded.lower():
        print(f"{NAME}: NOT APPLICABLE: PR #{args.pr} is in {args.repo}; the images declared here are {guarded}'s")
        return EXIT_CLEAN
    origin = origin_slug(args.repo_dir)
    if origin.lower() != guarded.lower():
        raise GitUnreadableError(f"origin of {args.repo_dir} is {origin}, but `repo.github` is {guarded}; refusing to "
                                 "judge the merge against another repository's base")
    repo, base = fetch_union(args.repo_dir, guarded, args.base_ref, args.head)
    verdict = evaluate_union(repo, base, args.head)
    print(render(verdict, f"PR #{args.pr}"), file=sys.stderr if verdict.introduced else sys.stdout)
    return EXIT_DEFECT if verdict.introduced else EXIT_CLEAN


def run_check(args: argparse.Namespace) -> int:
    root: Path = args.repo_dir
    path = root / CONFIG_PATH
    images = declared_images(path.read_text(encoding="utf-8") if path.is_file() else "", str(path))
    found = [item for image in images for item in findings(image, snapshot_from_checkout(root, image))]
    for item in found:
        print(f"{NAME}: [{item.image}] {item.message}", file=sys.stderr)
    if images and not found:
        print(f"{NAME}: OK: {', '.join(image.name for image in images)} list everything they run")
    return EXIT_DEFECT if found else EXIT_CLEAN


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check the script manifests of the slim images.")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="judge a working tree")
    check.add_argument("--repo-dir", type=Path, default=Path.cwd())
    check.set_defaults(run=run_check)
    gate = sub.add_parser("merge-gate", help="refuse a gap that merging the PR head into the current base introduces")
    gate.add_argument("--repo-dir", type=Path, required=True)
    gate.add_argument("--repo", required=True, help="owner/name of the pull request's repository")
    gate.add_argument("--pr", type=int, required=True)
    gate.add_argument("--head", required=True, help="the validated head the merge is pinned to")
    gate.add_argument("--base-ref", required=True)
    gate.set_defaults(run=run_merge_gate)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.run(args))
    except (CheckError, ContractUnreadableError, GitUnreadableError, ImageManifestConfigError, OSError,
            UnicodeDecodeError) as exc:
        print(f"{NAME}: UNREADABLE: {exc}\n  The manifests could not be judged, which is not the same as clean: "
              "refusing.", file=sys.stderr)
        return EXIT_UNREADABLE


if __name__ == "__main__":
    raise SystemExit(main())
