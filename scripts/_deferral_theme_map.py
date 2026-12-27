"""``review.medium_trackers`` of the BASE branch: per-parent or theme trackers, and the theme map.

theme-medium-trackers PR 1.

QTP DECIDED #18222 c7273961784 + c7273970531. Shape (``docs/plans/theme-medium-trackers.md``)::

    review:
      medium_trackers:
        mode: theme            # per_parent (default) | theme
        default_theme: other   # optional
        themes:                # optional, ordered: name -> path globs
          ci: [".github/**", "scripts/ci/**"]
        gh_route: my_route     # optional: how the deferral tools read GitHub (gh_read_route.py)

A parent's theme is the theme whose globs match the most of its changed files; a tie goes to the theme
listed first; no match goes to ``default_theme``. ``**`` crosses ``/``; ``*`` and ``?`` stay inside one
path segment. Every other shape raises :class:`ThemeMapError` naming the key: a wrong theme files the
findings where nobody looks, so nothing here is guessed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from _deferral_theme_sections import THEME_NAME_PATTERN

KEY = "review.medium_trackers"
MODES = ("per_parent", "theme")
_KEYS = ("mode", "default_theme", "themes", "gh_route")
#: A script of ``scripts/``, named without its ``.py``: a module name, never a path.
ROUTE_NAME_PATTERN = r"[a-z_][a-z0-9_]*"


class ThemeMapError(ValueError):
    """``review.medium_trackers`` cannot be read; the message names the key and the value."""


@dataclass(frozen=True)
class TrackerPolicy:
    """The validated knob. The default is today's behaviour: one tracker per parent."""

    mode: str = "per_parent"
    default_theme: str = "other"
    themes: tuple[tuple[str, tuple[str, ...]], ...] = ()
    gh_route: str = ""


def glob_regex(pattern: str) -> re.Pattern[str]:
    """``pattern`` as an anchored regex: ``**`` any characters, ``*`` and ``?`` within one segment."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def _name(value: object, where: str) -> str:
    if not isinstance(value, str) or re.fullmatch(THEME_NAME_PATTERN, value) is None:
        raise ThemeMapError(f"{where} must be a theme name matching {THEME_NAME_PATTERN}; got {value!r}")
    return value


def _globs(theme: str, value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ThemeMapError(f"{where}.themes.{theme} must be a non-empty list of path globs; got {value!r}")
    for glob in value:
        if not isinstance(glob, str) or not glob.strip() or glob.startswith("/"):
            raise ThemeMapError(f"{where}.themes.{theme} has {glob!r}; each glob is a non-empty repo-relative path")
    return tuple(value)


def _route(block: Mapping[object, object], where: str) -> str:
    value = block.get("gh_route", "")
    if "gh_route" in block and (not isinstance(value, str) or re.fullmatch(ROUTE_NAME_PATTERN, value) is None):
        raise ThemeMapError(f"{where}.gh_route must name a script of scripts/ without its .py, matching "
                            f"{ROUTE_NAME_PATTERN}; got {value!r}")
    return str(value)


def parse_policy(review: Mapping[object, object], where: str = KEY) -> TrackerPolicy:
    """The policy from the base ``review`` mapping; absent means per-parent trackers. A key written with no value
    (an explicit null) is refused, never read as absent: it would file every parent where nobody looks (#5475)."""
    if "medium_trackers" not in review:
        return TrackerPolicy()
    block = review["medium_trackers"]
    if not isinstance(block, dict):
        raise ThemeMapError(f"{where} must be a mapping when present; got {block!r}")
    unknown = sorted(str(key) for key in block if key not in _KEYS)
    if unknown:
        raise ThemeMapError(f"{where} has unknown keys {unknown}; allowed: {list(_KEYS)}")
    mode = block.get("mode", "per_parent")
    if mode not in MODES:
        raise ThemeMapError(f"{where}.mode must be one of {list(MODES)}; got {mode!r}")
    default_theme = _name(block.get("default_theme", "other"), f"{where}.default_theme")
    raw_themes = block.get("themes", {})
    if not isinstance(raw_themes, dict):
        raise ThemeMapError(f"{where}.themes must be a mapping of theme name to globs; got {raw_themes!r}")
    themes = tuple(
        (_name(name, f"{where}.themes key"), _globs(str(name), globs, where)) for name, globs in raw_themes.items()
    )
    return TrackerPolicy(mode=str(mode), default_theme=default_theme, themes=themes, gh_route=_route(block, where))


def theme_of(paths: Sequence[str], policy: TrackerPolicy) -> str:
    """The theme matching the most of ``paths``; first listed on a tie; ``default_theme`` when none."""
    best_name, best_count = policy.default_theme, 0
    for name, globs in policy.themes:
        regexes = [glob_regex(glob) for glob in globs]
        count = sum(1 for path in paths if any(rx.match(path) for rx in regexes))
        if count > best_count:
            best_name, best_count = name, count
    return best_name


def read_policy(base_ref: str, *, show_base: Callable[[str], str | None] | None = None) -> TrackerPolicy:
    """``review.medium_trackers`` of ``origin/<base_ref>:.hstack.yaml``; an unreadable base raises."""
    from _own_pr_review_state_policy import ReviewKnobError, _fix_policy_review_mapping, _show_base

    # The CALLER's checkout, unlike the classifier's own base reads (hstack#5809): the gh wrapper serves
    # whichever repository it is run in.
    try:
        config_text = show_base(base_ref) if show_base is not None else _show_base(base_ref, cwd=".")
    except ReviewKnobError as exc:  # git never answered
        raise ThemeMapError(f"cannot read origin/{base_ref}:.hstack.yaml to resolve {KEY}: {exc}") from exc
    if config_text is None:
        raise ThemeMapError(
            f"cannot read origin/{base_ref}:.hstack.yaml to resolve {KEY} (fetch origin first); refusing to guess"
        )
    try:
        review = _fix_policy_review_mapping(base_ref, config_text, "medium_trackers")
    except ValueError as exc:
        raise ThemeMapError(str(exc)) from exc
    return parse_policy(review, f"{KEY} in origin/{base_ref}:.hstack.yaml")
