"""The field grammars of a disk-runway record, shared by ``disk_runway_format.py`` and the growers (plan row f19d).

Moved out of ``disk_runway_format.py`` unchanged (``printable``, ``has_control``, ``text_field``, ``check_name``,
``byte_count``, :data:`MAX_BYTES`), so the version-3 ``growers`` field is validated by the SAME grammars as the six
fields of version 2 (the trust model's G5). This module imports no other runway module.

THE GROWERS FIELD (version 3, :func:`parse_growers`): a JSON object of at most :data:`MAX_GROWERS` keys; each key is
an absolute path (:func:`check_name`, then absolute); each value is EXACTLY ``{"private_bytes": <0..MAX_BYTES>}`` or
EXACTLY ``{"private_bytes": null, "reason": <text>}``. A grower that could not be measured is ``null`` with its reason,
never 0: a fake 0 followed by a real reading would read as growth.
"""

from __future__ import annotations

import posixpath
from dataclasses import dataclass

#: 2**63 - 1 bytes, what ``statvfs`` can report: everything the board divides or formats stays finite.
MAX_BYTES = 2**63 - 1
#: The most growers one record carries: the walk budget is shared between them, and the board fits each one.
MAX_GROWERS = 32


def printable(text: str, what: str) -> None:
    """``ValueError`` (the value ESCAPED) unless ``text`` encodes as UTF-8: a lone surrogate could not be printed."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{what} must be encodable as UTF-8 (an unpaired surrogate is not), "
                         f"got {ascii(text)}") from None


def byte_count(raw: object, what: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 0 <= raw <= MAX_BYTES:
        raise ValueError(f"{what} must be an integer from 0 to {MAX_BYTES}, got {raw!r}")
    return raw


def has_control(text: str) -> bool:
    """Whether ``text`` carries a NUL or any other control character (C0, DEL, C1): never part of a name."""
    return any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in text)


def text_field(raw: object, what: str) -> str:
    """A field that names something (host, volume, instant): a non-empty string, never a coerced ``None``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what} must be a non-empty string, got {raw!r}")
    if has_control(raw):
        raise ValueError(f"{what} must not contain a NUL or other control character, got {raw!r}")
    printable(raw, what)
    return raw


def check_name(raw: object, what: str) -> str:
    """A free-text name matched verbatim (``host``, ``volume``): :func:`text_field`, and no surrounding whitespace."""
    text = text_field(raw, what)
    if text != text.strip():
        raise ValueError(f"{what} must not have leading or trailing whitespace, got {text!r}")
    return text


def absolute_name(raw: object, what: str) -> str:
    """An ABSOLUTE path (``volume``, a grower), checked as written, never resolved against the reader's directory."""
    path = check_name(raw, what)
    if not posixpath.isabs(path):
        raise ValueError(f"{what} must be an absolute path, got {path!r}")
    return path


@dataclass(frozen=True)
class Grower:
    """One grower reading: its path and private bytes, or ``None`` and why it was not measured."""

    path: str
    private_bytes: int | None
    reason: str | None = None


def _grower(path: str, raw: object) -> Grower:
    """One value of the growers object: exactly one of the two shapes the module docstring names."""
    if not isinstance(raw, dict):
        raise ValueError(f"grower {path!r} must be a JSON object, got {type(raw).__name__}")
    if raw.get("private_bytes") is None and set(raw) == {"private_bytes", "reason"}:
        return Grower(path, None, text_field(raw["reason"], f"the reason of grower {path!r}"))
    if set(raw) != {"private_bytes"}:
        raise ValueError(f"grower {path!r} must be exactly {{private_bytes: <bytes>}} or "
                         f"{{private_bytes: null, reason: <text>}}, got the keys {sorted(raw)}")
    return Grower(path, byte_count(raw["private_bytes"], f"the private_bytes of grower {path!r}"))


def parse_growers(raw: object) -> tuple[Grower, ...]:
    """The version-3 ``growers`` field, sorted by path; ``ValueError`` naming the first defect."""
    if not isinstance(raw, dict):
        raise ValueError(f"growers must be a JSON object, got {type(raw).__name__}")
    if not 1 <= len(raw) <= MAX_GROWERS:
        raise ValueError(f"growers must name 1 to {MAX_GROWERS} paths, got {len(raw)}")
    return tuple(_grower(absolute_name(path, "a grower"), value) for path, value in sorted(raw.items()))
