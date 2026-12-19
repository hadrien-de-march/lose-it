#!/usr/bin/env python3
"""Resolve existing Darwin RAM scratch and create links without overwriting paths."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import stat
import subprocess
import sys
from pathlib import Path

# Exit statuses are a consumer contract (docs/ci_scratch_routing.md): 0 = verified RAM route or link,
# DEGRADED_EXIT = the explicitly permitted fallback was selected, REFUSED_EXIT = nothing usable.
DEGRADED_EXIT = 3
REFUSED_EXIT = 75
NOT_RAM = "not a ram:// image"


class ScratchError(ValueError):
    """The requested scratch identity could not be proven."""


def directory(path: Path) -> os.stat_result:
    if not path.is_absolute() or path.resolve() != path:
        raise ScratchError(f"{path}: require an absolute directory without symlink components")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not os.access(path, os.W_OK | os.X_OK):
        raise ScratchError(f"{path}: require an existing writable directory")
    return info


def plist(command: list[str]) -> dict[str, object]:
    result = subprocess.run(command, capture_output=True, timeout=10, check=False)
    if result.returncode:
        raise ScratchError(f"{command[0]} rc={result.returncode}: {result.stderr.decode(errors='replace').strip()}")
    row = plistlib.loads(result.stdout)
    if not isinstance(row, dict):
        raise ScratchError(f"{command[0]}: expected a plist dictionary")
    return row


def image_rejection(image: object, volume: dict[str, object], root: Path) -> str | None:
    """Return why one hdiutil image does not bind root, or None when it does."""
    if not isinstance(image, dict) or not re.fullmatch(r"ram://[1-9][0-9]*", str(image.get("image-path"))):
        return NOT_RAM
    name, owner = image["image-path"], image.get("owner-uid")
    if type(owner) is not int or owner != os.getuid():
        return f"{name}: owner-uid expected {os.getuid()}, observed {owner!r}"
    entities = image.get("system-entities")
    if not isinstance(entities, list) or not all(isinstance(row, dict) for row in entities):
        return f"{name}: system-entities is not a list of dictionaries"
    devices = sorted({row["dev-entry"] for row in entities if isinstance(row.get("dev-entry"), str)})
    stores = volume.get("APFSPhysicalStores")
    if not isinstance(stores, list) or not stores:
        return f"{name}: diskutil reports no APFSPhysicalStores for {root}"
    wanted = [f"/dev/{row.get('APFSPhysicalStore')}" if isinstance(row, dict) else repr(row) for row in stores]
    if not all(store in devices for store in wanted):
        return f"{name}: physical stores expected {wanted} among image devices, observed {devices}"
    mounted = [row.get("dev-entry") for row in entities if row.get("mount-point") == str(root)]
    if mounted != [volume.get("DeviceNode")]:
        return f"{name}: expected one entity {volume.get('DeviceNode')} mounted at {root}, observed {mounted}"
    return None


def unique_image(images: object, volume: dict[str, object], root: Path) -> None:
    if not isinstance(images, list):
        raise ScratchError(f"{root}: hdiutil info reports no images list")
    verdicts = [(row, image_rejection(row, volume, root)) for row in images]
    matching = [str(row.get("image-path")) for row, reason in verdicts if reason is None and isinstance(row, dict)]
    if len(matching) == 1:
        return
    rejected = [reason for _, reason in verdicts if reason not in (None, NOT_RAM)]
    detail = f"matching images {matching}" if matching else "; ".join(rejected) or "no ram:// image is attached"
    raise ScratchError(
        f"{root}: no unique owned ram:// image binds this mounted volume and its physical stores "
        f"({len(matching)} of {len(images)} images match; {detail})"
    )


def ram_volume(root: Path) -> dict[str, object]:
    if sys.platform != "darwin":
        raise ScratchError(f"{root}: Darwin RAM-volume verification is unavailable on {sys.platform}")
    if not os.path.ismount(root):
        raise ScratchError(f"{root}: not a mounted volume")
    volume = plist(["/usr/sbin/diskutil", "info", "-plist", str(root)])
    if volume.get("MountPoint") != str(root) or volume.get("FilesystemType") != "apfs":
        raise ScratchError(f"{root}: diskutil does not identify this exact mounted APFS volume")
    if not re.fullmatch(r"/dev/disk[0-9]+s[0-9]+", str(volume.get("DeviceNode"))):
        raise ScratchError(f"{root}: diskutil volume device is missing or malformed")
    if not isinstance(volume.get("VolumeUUID"), str) or not volume["VolumeUUID"]:
        raise ScratchError(f"{root}: diskutil volume UUID is missing")
    if volume.get("WritableVolume") is not True:
        raise ScratchError(f"{root}: mounted volume is not writable")
    unique_image(plist(["/usr/bin/hdiutil", "info", "-plist"]).get("images"), volume, root)
    return volume


def resolve_ram(root: Path) -> dict[str, object]:
    before = directory(root)
    tmp = root / "tmp"
    temporary = directory(tmp)
    if temporary.st_dev != before.st_dev or root.parent.stat().st_dev == before.st_dev:
        raise ScratchError(f"{tmp}: scratch must share the mounted volume device, separate from its parent")
    volume = ram_volume(root)
    after, current = directory(root), directory(tmp)
    if (before.st_dev, before.st_ino, temporary.st_dev, temporary.st_ino) != (
        after.st_dev,
        after.st_ino,
        current.st_dev,
        current.st_ino,
    ):
        raise ScratchError(f"{root}: mount or tmp identity changed during verification")
    return dict(
        version=1,
        kind="ram",
        path=str(tmp),
        device=after.st_dev,
        inode=current.st_ino,
        volume_uuid=volume.get("VolumeUUID"),
        reason="verified owned RAM-backed APFS volume",
    )


def resolve(root: Path, fallback: Path | None) -> dict[str, object]:
    try:
        return resolve_ram(root)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if fallback is None:
            raise ScratchError(f"RAM scratch {root} refused: {exc}") from exc
        info = directory(fallback / "tmp")
        return dict(
            version=1,
            kind="fallback",
            path=str(fallback / "tmp"),
            device=info.st_dev,
            inode=info.st_ino,
            reason=f"RAM scratch {root} unavailable: {exc}",
        )


def link(target: Path, destination: Path) -> None:
    directory(target)
    directory(target / "tmp")
    if not destination.is_absolute():
        raise ScratchError(f"{destination}: link path must be absolute")
    directory(destination.parent)
    try:
        os.symlink(str(target), destination)
    except FileExistsError:
        if not destination.is_symlink() or os.readlink(destination) != str(target):
            raise ScratchError(f"{destination}: occupied path is not the requested symlink; preserve it") from None
    if not destination.is_symlink() or os.readlink(destination) != str(target):
        raise ScratchError(f"{destination}: link identity changed during setup")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    select = commands.add_parser("resolve", help="read-only verification; never mounts, allocates or prunes")
    select.add_argument("--ram-root", type=Path, required=True)
    select.add_argument("--fallback-root", type=Path)
    make = commands.add_parser("link", help="create only an absent link, or accept its identical existing target")
    make.add_argument("--target", type=Path, required=True)
    make.add_argument("--link", dest="destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.action == "link":
            link(args.target, args.destination)
            return 0
        selected = resolve(args.ram_root, args.fallback_root)
        print(json.dumps(selected, sort_keys=True))
        if selected["kind"] != "fallback":
            return 0
        cause, destination = selected["reason"], selected["path"]
        print(f"ci-scratch-route: DEGRADED: {cause}; using NON-RAM fallback {destination}", file=sys.stderr)
        return DEGRADED_EXIT
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ci-scratch-route: REFUSING: {exc}", file=sys.stderr)
        return REFUSED_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
