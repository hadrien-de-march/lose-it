#!/usr/bin/env python3
"""Coordinate local Apple-Silicon GPU training with the shared CI host.

The lease is intentionally host-local. A training launcher claims it before a
long MLX/Metal run, optionally asks Colima and GitHub Actions runner services
to yield, heartbeats while the job is alive, then releases it. CI heartbeat
jobs can call ``guard-colima-autostart`` before starting Colima; an active lease
returns exit 75 so the caller can skip autostart loudly.
"""

from __future__ import annotations

import argparse  # noqa: F401
import errno  # noqa: F401
import fcntl  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import secrets  # noqa: F401
import shlex  # noqa: F401
import shutil  # noqa: F401
import signal
import socket  # noqa: F401
import stat  # noqa: F401
import subprocess  # noqa: F401
import sys
import time  # noqa: F401
from collections.abc import Callable  # noqa: F401
from pathlib import Path
from types import ModuleType
from typing import NoReturn  # noqa: F401


class _HostGlobals:
    """This script's globals, read at call time: what the moved code saw as its own globals before the split.

    A name missing here falls back to builtins, exactly as a module-global lookup does. Built from
    ``globals()`` rather than ``sys.modules[__name__]`` so a script loaded without a ``sys.modules`` entry
    (``spec.loader.exec_module`` alone) still works."""

    __slots__ = ("_namespace",)

    def __init__(self, namespace: dict[str, object]) -> None:
        self._namespace = namespace

    def __getattr__(self, name: str) -> object:
        try:
            return self._namespace[name]
        except KeyError:
            import builtins

            try:
                return getattr(builtins, name)
            except AttributeError:
                raise AttributeError(f"{self._namespace.get('__name__')!r} has no attribute {name!r}") from None


def _load_split_part(stem: str, earlier: dict[str, object]) -> ModuleType:
    """Load ONE private copy of the sibling part ``stem`` for THIS ``gpu-training-lease`` instance (#1489 size cap).

    Tests load this script by path, several times and under different names, and patch names on the copy
    they loaded. A cached bare-name import would bind every instance to the first one, so each instance
    loads its own parts, tells them which instance they belong to (``_HOST``), and hands them the names
    of the parts loaded before them."""
    import importlib.util as _importlib_util

    host = _HostGlobals(globals())
    spec = _importlib_util.spec_from_file_location(f"{__name__}.{stem}", Path(__file__).with_name(f"{stem}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"gpu-training-lease: cannot load sibling part {stem}.py next to {__file__}")
    part = _importlib_util.module_from_spec(spec)
    part.__dict__.update(earlier)
    part.__dict__["_HOST"] = host
    # Registered first, like any import: dataclasses look the defining module up while it executes.
    sys.modules[spec.name] = part
    spec.loader.exec_module(part)
    return part


def _moved_names(part: ModuleType) -> dict[str, object]:
    """The names ``part`` defines for this script (its ``__all_moved__``), by name."""
    return {name: getattr(part, name) for name in part.__all_moved__}


_SPLIT_EARLIER: dict[str, object] = {}
_gpu_training_lease_part01_part = _load_split_part("gpu_training_lease_part01", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part01_part))
_gpu_training_lease_part02_part = _load_split_part("gpu_training_lease_part02", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part02_part))
_gpu_training_lease_part03_part = _load_split_part("gpu_training_lease_part03", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part03_part))
_gpu_training_lease_part04_part = _load_split_part("gpu_training_lease_part04", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part04_part))
_gpu_training_lease_part05_part = _load_split_part("gpu_training_lease_part05", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part05_part))
_gpu_training_lease_part06_part = _load_split_part("gpu_training_lease_part06", _SPLIT_EARLIER)
_SPLIT_EARLIER.update(_moved_names(_gpu_training_lease_part06_part))
_parser = _gpu_training_lease_part06_part._parser
# Every moved name is bound back here, so callers and tests keep using this module's attributes.
globals().update({name: value for name, value in _SPLIT_EARLIER.items() if name not in globals()})


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        signal.signal(signal.SIGINT, signal.SIG_DFL)
        return 130
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        if exc.code:
            print(exc.code, file=sys.stderr)
            return 1
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
