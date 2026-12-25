"""The ``image_manifests`` block of ``.hstack.yaml``: the container images that ship only the scripts a list names.

A slim image copies the files its manifest lists and nothing else. A listed script that imports another one, or
a deploy helper that runs ``python -m <package>.<x>`` inside the image, needs that file listed too, or the image
build or the deploy dies on it. Each entry tells ``image_manifest_check.py`` where to look::

    image_manifests:
      - name: worker                            # lower-case words joined by dashes, unique
        manifest: deploy/worker-scripts.txt     # one path per line, relative to scripts_dir
        scripts_dir: app/scripts                # the directory the image copies from
        package: scripts                        # optional: its import name (default: its last segment)
        entrypoints: [worker_main.py]           # optional: files the manifest must always list
        callers: [scripts/deploy-worker.sh]     # optional: files that run `-m <package>.<x>` inside the image

Absent, the check has nothing to judge and says nothing. ``hstack`` runs this same parser when it loads the
config, so a typo stops the sync. Standard library only: both sides import it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath

SECTION = "image_manifests"
REQUIRED = ("name", "manifest", "scripts_dir")
KEYS = (*REQUIRED, "package", "entrypoints", "callers")
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_PACKAGE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")


class ImageManifestConfigError(ValueError):
    """A malformed ``image_manifests`` block; the message names the file and the key."""


@dataclass(frozen=True)
class ImageManifest:
    """One image: its manifest, the directory it lists and what runs inside it."""

    name: str
    manifest: str
    scripts_dir: str
    package: str
    entrypoints: tuple[str, ...] = ()
    callers: tuple[str, ...] = ()


def _path(where: str, value: object) -> str:
    """A normalized repo-relative path without ``..``."""
    text = value if isinstance(value, str) else ""
    pure = PurePosixPath(text)
    if not text or pure.is_absolute() or pure.as_posix() != text or ".." in pure.parts or text == ".":
        raise ImageManifestConfigError(f"{where} must be a normalized repo-relative path; got {value!r}")
    return text


def _paths(where: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ImageManifestConfigError(f"{where} must be a list of paths; got {value!r}")
    return tuple(_path(where, item) for item in value)


def _entry(where: str, raw: object) -> ImageManifest:
    if not isinstance(raw, dict):
        raise ImageManifestConfigError(f"{where} must be a mapping of {', '.join(KEYS)}; got {raw!r}")
    unknown = sorted(str(key) for key in raw if key not in KEYS)
    missing = [key for key in REQUIRED if key not in raw]
    if unknown or missing:
        raise ImageManifestConfigError(f"{where}: unknown keys {unknown or 'none'}, missing keys {missing or 'none'}; "
                                       f"allowed: {', '.join(KEYS)}")
    name, scripts_dir = raw["name"], _path(f"{where}.scripts_dir", raw["scripts_dir"])
    package = raw.get("package", PurePosixPath(scripts_dir).name)
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise ImageManifestConfigError(f"{where}.name must be lower-case words joined by dashes; got {name!r}")
    if not isinstance(package, str) or not _PACKAGE.fullmatch(package):
        raise ImageManifestConfigError(f"{where}.package must be a dotted Python package name; got {package!r}")
    return ImageManifest(name, _path(f"{where}.manifest", raw["manifest"]), scripts_dir, package,
                         _paths(f"{where}.entrypoints", raw.get("entrypoints", [])),
                         _paths(f"{where}.callers", raw.get("callers", [])))


def parse_image_manifests(source: str, config: Mapping[str, object]) -> tuple[ImageManifest, ...]:
    """Every declared image of a parsed ``.hstack.yaml``; an absent block declares none."""
    if SECTION not in config:
        return ()
    raw = config[SECTION]
    if not isinstance(raw, list) or not raw:
        raise ImageManifestConfigError(f"{source}: `{SECTION}` must be a nonempty list of images; got {raw!r}")
    images = tuple(_entry(f"{source}: `{SECTION}[{index}]`", item) for index, item in enumerate(raw))
    names = [image.name for image in images]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ImageManifestConfigError(f"{source}: `{SECTION}` names {', '.join(repeated)} more than once")
    return images
