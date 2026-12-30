"""The git reads of ``image_manifest_check.py``: the tree a merge would leave, and the files the contract reads.

Every failure raises (``GitUnreadableError`` or ``ContractUnreadableError``), so "git could not answer" is never
taken for "the manifest is complete". Nothing here moves a ref or touches a working tree. The merge itself is
computed by ``conflict_autoresolve_git.read_merge``, as ``git merge`` would.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

from check_runner_targets import config_mapping
from conflict_autoresolve_git import GitUnreadableError, file_at, git
from image_manifest_config import SECTION, ImageManifest, parse_image_manifests
from image_manifest_contract import ContractUnreadableError, Snapshot, listed_sources

CONFIG_PATH = ".hstack.yaml"
_SHA = re.compile(r"[0-9a-f]{40}")
_SLUG = re.compile(r"(?:https://(?:[^/@]+@)?|git@|ssh://git@)github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?/?")


def declared_images(text: str, source: str) -> tuple[ImageManifest, ...]:
    """The images a ``.hstack.yaml`` text declares; one never naming the block needs no YAML parser."""
    return parse_image_manifests(source, config_mapping(text, source)) if SECTION in text else ()


def images_at(repo: Path, treeish: str) -> tuple[ImageManifest, ...]:
    return declared_images(file_at(repo, treeish, CONFIG_PATH) or "", f"{treeish[:12]}:{CONFIG_PATH}")


def origin_slug(repo: Path) -> str:
    """``owner/name`` of the checkout's ``origin`` on GitHub."""
    url = git(repo, "config", "--get", "remote.origin.url").strip()
    match = _SLUG.fullmatch(url)
    if match is None:
        raise GitUnreadableError(f"origin of {repo} is not a github.com repository (its address is not shown: "
                                 "it may hold a login)")
    return match[1]


def _private_cache(slug: str) -> Path:
    """A ``blob:none`` bare clone kept between merges, for a checkout too shallow to hold the merge base.

    It signs in through ``gh``, the identity that runs the merge: the empty helper first resets the host's own.
    """
    root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache = root / "hstack-image-manifest" / f"{slug.replace('/', '__')}.git"
    if not cache.exists():
        cache.parent.mkdir(parents=True, exist_ok=True)
        git(cache.parent, "init", "--bare", "--quiet", str(cache))
        git(cache, "config", "remote.origin.url", f"https://github.com/{slug}.git")
        git(cache, "config", "remote.origin.promisor", "true")
        git(cache, "config", "remote.origin.partialclonefilter", "blob:none")
        git(cache, "config", "--add", "credential.helper", "")
        git(cache, "config", "--add", "credential.helper", "!gh auth git-credential")
    return cache


def _holds_merge_base(repo: Path, base: str, head: str) -> bool:
    """Whether a shallow checkout reaches a common ancestor. Git answers no with exit 1; any other failure raises."""
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != "true":
        return True
    done = subprocess.run(["git", "-C", str(repo), "merge-base", base, head], capture_output=True, text=True,
                          check=False)
    if done.returncode not in (0, 1):
        raise GitUnreadableError(f"git merge-base {base} {head} in {repo} exited {done.returncode}: "
                                 f"{done.stderr.strip()}")
    return done.returncode == 0


def fetch_union(repo: Path, slug: str, base_ref: str, head: str) -> tuple[Path, str]:
    """The repository holding the CURRENT tip of ``base_ref`` and ``head``, and that tip.

    Fetched by commit id, so no ref and no ``FETCH_HEAD`` of a shared checkout moves.
    """
    ref = f"refs/heads/{base_ref}"
    rows = [line.split("\t") for line in git(repo, "ls-remote", "--quiet", "origin", ref).splitlines()]
    tips = [row[0] for row in rows if len(row) == 2 and row[1] == ref]
    if len(tips) != 1 or not _SHA.fullmatch(tips[0]) or not _SHA.fullmatch(head):
        raise GitUnreadableError(f"origin does not name exactly one {ref} (got {tips}), or the head {head!r} is not "
                                 "a full commit id")
    fetch = ("fetch", "--no-tags", "--no-write-fetch-head", "--quiet")
    git(repo, *fetch, "origin", tips[0], head)
    if _holds_merge_base(repo, tips[0], head):
        return repo, tips[0]
    cache = _private_cache(slug)
    git(cache, *fetch, "--filter=blob:none", "origin", tips[0], head)
    return cache, tips[0]


def _tree_files(repo: Path, treeish: str, paths: Iterable[str]) -> dict[str, str]:
    """``path -> blob id`` of every regular file under ``paths``."""
    found = {}
    for record in git(repo, "ls-tree", "-r", "-z", treeish, "--", *paths).split("\0"):
        meta, _, path = record.partition("\t")
        if meta.split()[1:2] == ["blob"]:
            found[path] = meta.split()[2]
    return found


def _texts(repo: Path, blobs: dict[str, str]) -> dict[str, str]:
    """``path -> text`` for ``path -> blob id``, read in one ``cat-file --batch``."""
    ordered = sorted(set(blobs.values()))
    done = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"], check=False, capture_output=True,
                          input="".join(f"{oid}\n" for oid in ordered).encode())
    if done.returncode != 0:
        raise GitUnreadableError(f"git cat-file --batch in {repo} exited {done.returncode}: "
                                 f"{done.stderr.decode('utf-8', 'replace').strip()}")
    contents, rest = {}, done.stdout
    for oid in ordered:
        header, _, rest = rest.partition(b"\n")
        words = header.decode("utf-8", "replace").split()
        if len(words) != 3 or words[:2] != [oid, "blob"]:
            raise GitUnreadableError(f"git cat-file --batch in {repo} could not read blob {oid}: {words}")
        contents[oid], rest = rest[:int(words[2])], rest[int(words[2]) + 1:]
    try:
        return {path: contents[oid].decode("utf-8") for path, oid in blobs.items()}
    except UnicodeDecodeError as exc:
        raise ContractUnreadableError(f"a file the image manifest contract reads is not UTF-8: {exc}") from exc


def snapshot_from_tree(repo: Path, treeish: str, image: ImageManifest) -> Snapshot:
    """One image's contract inputs, read from a commit or from the tree a merge would leave."""
    prefix = f"{image.scripts_dir}/"
    tree = _tree_files(repo, treeish, (image.manifest, prefix, *image.callers))
    absent = [path for path in (image.manifest, *image.callers) if path not in tree]
    if absent:
        raise ContractUnreadableError(f"{treeish[:12]} has no {', '.join(absent)}, which image_manifests names for "
                                      f"{image.name}")
    fixed = _texts(repo, {path: tree[path] for path in (image.manifest, *image.callers)})
    files = frozenset(path[len(prefix):] for path in tree if path.startswith(prefix))
    sources = listed_sources(fixed[image.manifest], files)
    texts = _texts(repo, {prefix + name: tree[prefix + name] for name in sources})
    return Snapshot(fixed[image.manifest], files, {name: texts[prefix + name] for name in sources},
                    {caller: fixed[caller] for caller in image.callers})


def snapshot_from_checkout(root: Path, image: ImageManifest) -> Snapshot:
    """The same inputs, read from a working tree."""
    scripts = root / image.scripts_dir
    files = frozenset(path.relative_to(scripts).as_posix() for path in scripts.rglob("*") if path.is_file())
    manifest = (root / image.manifest).read_text(encoding="utf-8")
    return Snapshot(manifest, files,
                    {name: (scripts / name).read_text(encoding="utf-8") for name in listed_sources(manifest, files)},
                    {caller: (root / caller).read_text(encoding="utf-8") for caller in image.callers})
