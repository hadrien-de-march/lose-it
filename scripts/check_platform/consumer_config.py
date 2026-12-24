"""The board config's lists of OTHER repositories: ``consumers`` and ``responsible_for`` of ``config.json``.

``consumers`` (hstack's own board only) are the repositories whose pin and own functions the ``consumers`` section
grades. ``responsible_for`` are the repositories with no session of their own that THIS repository looks after: the
``looked_after`` section grades each (OPERATOR REQUEST 2026-12-23). ``hstack sync`` validated both lists
(``hstack.check_platform_consumers``); these readers refuse a hand-edited file, naming the entry.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Consumer:
    """One consumer the ``consumers`` section grades from this repository (``check_platform.consumers``)."""

    repo: str
    checkout: str | None = None  #: an environment variable name or an absolute / ``~/`` path; ``None``: no checkout
    innovation_exclude: tuple[str, ...] = ()  #: globs of domain code left out of this consumer's innovation census
    #: Exact once-canonical paths this consumer took over and still uses (hstack#4452): kept by declaration.
    kept_retired: tuple[str, ...] = ()
    adopted: bool = True  #: ``False``: listed before its adoption PR merges, so both its rows read UNMEASURED
    looked_after_by: str | None = None  #: ``owner/name`` that answers for it: it has no session of its own


@dataclass(frozen=True)
class LookedAfter:
    """One repository this one looks after (``check_platform.responsible_for``)."""

    repo: str
    checkout: str | None = None  #: as :attr:`Consumer.checkout`; named in the rows' actions


def _names(item: Mapping[str, object], key: str, path: Path, error: type[Exception]) -> tuple[str, ...]:
    value = item.get(key)
    if not isinstance(value, list) or not all(isinstance(name, str) and name for name in value):
        raise error(f"{path}: {key!r} must be a list of non-empty strings, got {value!r}")
    return tuple(str(name) for name in value)


def _items(payload: Mapping[str, object], key: str, path: Path, error: type[Exception]) -> list[dict[str, object]]:
    raw = payload.get(key, [])
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise error(f"{path}: {key!r} must be a list of objects, got {raw!r}")
    return raw


def read_consumers(payload: Mapping[str, object], path: Path, error: type[Exception]) -> tuple[Consumer, ...]:
    """``consumers``: a list of ``{repo, checkout, innovation_exclude, kept_retired[, adopted, looked_after_by]}``;
    absent (an older render) is none; no ``kept_retired`` declares none (an entry before hstack#4452); no ``adopted``
    is adopted."""
    out: list[Consumer] = []
    for item in _items(payload, "consumers", path, error):
        repo, checkout, adopted = item.get("repo"), item.get("checkout"), item.get("adopted", True)
        keeper = item.get("looked_after_by")
        if (not isinstance(repo, str) or not repo or not (checkout is None or isinstance(checkout, str))
                or not isinstance(adopted, bool) or not (keeper is None or isinstance(keeper, str))):
            raise error(f"{path}: a 'consumers' entry needs a text 'repo', a text or null 'checkout', a boolean or "
                        f"absent 'adopted' and a text or absent 'looked_after_by', got {item!r}")
        kept = _names(item, "kept_retired", path, error) if "kept_retired" in item else ()
        out.append(Consumer(repo, checkout, _names(item, "innovation_exclude", path, error), kept, adopted, keeper))
    return tuple(out)


def read_responsible_for(payload: Mapping[str, object], path: Path, error: type[Exception]) -> tuple[LookedAfter, ...]:
    """``responsible_for``: a list of ``{repo, checkout}``; absent (none declared, or an older render) is none."""
    out: list[LookedAfter] = []
    for item in _items(payload, "responsible_for", path, error):
        repo, checkout = item.get("repo"), item.get("checkout")
        if (not isinstance(repo, str) or repo.count("/") != 1
                or not (checkout is None or isinstance(checkout, str))):
            raise error(f"{path}: a 'responsible_for' entry needs an 'owner/name' 'repo' and a text or null "
                        f"'checkout', got {item!r}")
        out.append(LookedAfter(repo, checkout))
    return tuple(out)
