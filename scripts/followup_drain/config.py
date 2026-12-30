"""The ``followup_drain`` block of ``.hstack.yaml``. Absent, the defaults below apply; malformed, it is refused by key.

``hstack`` runs this same parser when it loads the config, so a typo stops the sync::

    followup_drain:
      enabled: true                 # false: every verb says so and reads nothing
      max_sections: 8               # sections in one batch
      max_bytes: 15000              # bytes of section text in one batch
      whole_trackers: true          # a batch takes every open section of a tracker, or none; the default is false
                                    # where `review.grades_originals` is true: a partial follow-up ticks sections there
      theme_order: [a, [b, c]]      # drained first to last; a list shares one place; other themes come next
      last_themes: [d]              # drained only when no batch of another theme waits
      deep_roots: [src]             # top folders whose clusters are three levels deep, not two
      owners: {a: some-session}     # who a theme's sections belong to (default: `any`)
      owner_aliases: {agent-x: some-session}   # a word of a section's `owner:` line -> an owner
      owner_rules: {some-session: "..."}       # a sentence the prompts of that owner's batches carry
      capacity: 8                   # builders in flight at once
      ready: 6                      # prompts that wait for a launch
      hold_hours: 6                 # how long a taken batch, or what a partial pickup left, stays out of the plan
      branch_idle_hours: 24         # a branch that never had a pull request holds this long after its last commit
      unowned_hours: 72             # the board names a tracker whose findings, older than this, nobody works on
      launch_percent: 0.131         # median AI % of the weekly limit of one builder
      room: {name: r, member: m}    # optional: where a tick posts what it queued
      author_first:                 # the session that pushed a merged parent repairs its findings first
        enabled: true               # false: they are anybody's at once
        quiet_hours: 1              # after the merge; then the author is told, once
        author_hours: 24            # after the merge; then they are anybody's
        gone_hours: 1               # an author the room cannot reach for this long loses them early
      targets: {net_per_day: 0, pickup_p90_days: 7, pickup_p90_days_by_theme: {d: 21}, percent_per_section: 0.05}
      dispatch:
        enabled: false              # true: the `dispatch` verb may launch one headless builder
        model: opus
        args: []                    # more arguments for the Claude CLI, for example its permission flags
        timeout_minutes: 120
        max_per_hour: 6             # these three may only be made stricter
        max_per_day: 20
        gap_minutes: 10
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final

SECTION: Final = "followup_drain"
#: The ruled ceiling on headless runs of one source (hstack#6573): a repository may only go below it.
CAP_PER_HOUR: Final = 6
CAP_PER_DAY: Final = 20
CAP_GAP_MINUTES: Final = 10
ANY_OWNER: Final = "any"


class DrainConfigError(ValueError):
    """The block cannot give the drain its settings; the message names the file and the key."""


@dataclass(frozen=True)
class Room:
    name: str
    member: str


@dataclass(frozen=True)
class AuthorFirst:
    """How long a merged parent's findings are its author's. UNVALIDATED: the reference consumer's values."""

    enabled: bool = True
    quiet_hours: int = 1
    author_hours: int = 24
    gone_hours: int = 1


@dataclass(frozen=True)
class Targets:
    net_per_day: float = 0.0
    pickup_p90_days: float = 7.0
    pickup_p90_days_by_theme: Mapping[str, float] = field(default_factory=dict)
    percent_per_section: float = 0.05

    def p90_days(self, theme: str) -> float:
        return self.pickup_p90_days_by_theme.get(theme, self.pickup_p90_days)


@dataclass(frozen=True)
class Dispatch:
    enabled: bool = False
    model: str = "opus"
    args: tuple[str, ...] = ()
    timeout_minutes: int = 120
    max_per_hour: int = CAP_PER_HOUR
    max_per_day: int = CAP_PER_DAY
    gap_minutes: int = CAP_GAP_MINUTES


@dataclass(frozen=True)
class Settings:
    enabled: bool = True
    max_sections: int = 8
    max_bytes: int = 15_000
    whole_trackers: bool = True
    theme_order: tuple[tuple[str, ...], ...] = ()
    last_themes: tuple[str, ...] = ()
    deep_roots: tuple[str, ...] = ()
    owners: Mapping[str, str] = field(default_factory=dict)
    owner_aliases: Mapping[str, str] = field(default_factory=dict)
    owner_rules: Mapping[str, str] = field(default_factory=dict)
    capacity: int = 8
    ready: int = 6
    hold_hours: int = 6
    branch_idle_hours: int = 24
    unowned_hours: int = 72
    launch_percent: float = 0.131
    room: Room | None = None
    author_first: AuthorFirst = field(default_factory=AuthorFirst)
    targets: Targets = field(default_factory=Targets)
    dispatch: Dispatch = field(default_factory=Dispatch)

    def rank(self, theme: str) -> int:
        """A theme's place in the drain: the declared order, then the themes nobody placed, then the last ones."""
        for place, themes in enumerate(self.theme_order):
            if theme in themes:
                return place
        return len(self.theme_order) + (1 if theme in self.last_themes else 0)

    def owner_of(self, line: str, theme: str) -> str:
        """Who a section belongs to: an owner or alias its ``owner:`` line names, else its theme's owner."""
        words = line.lower().replace(",", " ").split()
        known = {name.lower(): name for name in self.owners.values()}
        known.update({alias.lower(): owner for alias, owner in self.owner_aliases.items()})
        return next((known[word] for word in words if word in known), self.owners.get(theme, ANY_OWNER))


class _Block:
    """One mapping of the config, read key by key; a wrong value names its full key."""

    def __init__(self, where: str, raw: object, allowed: tuple[str, ...]) -> None:
        if not isinstance(raw, dict):
            raise DrainConfigError(f"{where} must be a mapping, got {raw!r}")
        unknown = sorted(str(key) for key in raw if key not in allowed)
        if unknown:
            raise DrainConfigError(f"{where} has unknown keys {unknown}; allowed: {sorted(allowed)}")
        self.where, self.raw = where, raw

    def flag(self, key: str, default: bool) -> bool:
        value = self.raw.get(key, default)
        if not isinstance(value, bool):
            raise DrainConfigError(f"{self.where}.{key} must be true or false, got {value!r}")
        return value

    def count(self, key: str, default: int, *, low: int = 1, high: int | None = None) -> int:
        value = self.raw.get(key, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < low or (high is not None and value > high):
            bound = f">= {low}" if high is None else f"from {low} to {high}"
            raise DrainConfigError(f"{self.where}.{key} must be a whole number {bound}, got {value!r}")
        return value

    def number(self, key: str, default: float, *, positive: bool = True) -> float:
        value, bound = self.raw.get(key, default), " above 0" if positive else ""
        if not isinstance(value, (int, float)) or isinstance(value, bool) or (positive and not value > 0):
            raise DrainConfigError(f"{self.where}.{key} must be a number{bound}, got {value!r}")
        return float(value)

    def text(self, key: str, default: str = "") -> str:
        return _text(f"{self.where}.{key}", self.raw.get(key, default))

    def texts(self, key: str) -> tuple[str, ...]:
        return _texts(f"{self.where}.{key}", self.raw.get(key, []))

    def names(self, key: str) -> dict[str, str]:
        where, value = f"{self.where}.{key}", self.raw.get(key, {})
        if not isinstance(value, dict):
            raise DrainConfigError(f"{where} must be a mapping of names, got {value!r}")
        return {_text(f"{where} key", name): _text(f"{where}.{name}", owner) for name, owner in value.items()}


def _text(where: str, raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise DrainConfigError(f"{where} must be a non-empty string, got {raw!r}")
    return raw


def _texts(where: str, raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise DrainConfigError(f"{where} must be a list of strings, got {raw!r}")
    return tuple(_text(f"{where}[{index}]", item) for index, item in enumerate(raw))


def _order(block: _Block) -> tuple[tuple[str, ...], ...]:
    where, raw = f"{block.where}.theme_order", block.raw.get("theme_order", [])
    if not isinstance(raw, list):
        raise DrainConfigError(f"{where} must be a list, got {raw!r}")
    places = tuple(_texts(f"{where}[{index}]", item if isinstance(item, list) else [item])
                   for index, item in enumerate(raw))
    named = [theme for place in places for theme in place] + list(block.texts("last_themes"))
    twice = sorted({theme for theme in named if named.count(theme) > 1})
    if twice:
        raise DrainConfigError(f"{where}: {twice} have two places in the drain order")
    return places


def _targets(where: str, raw: object) -> Targets:
    block = _Block(where, raw, ("net_per_day", "pickup_p90_days", "pickup_p90_days_by_theme", "percent_per_section"))
    by_theme = block.raw.get("pickup_p90_days_by_theme", {})
    if not isinstance(by_theme, dict):
        raise DrainConfigError(f"{where}.pickup_p90_days_by_theme must be a mapping, got {by_theme!r}")
    themes = _Block(f"{where}.pickup_p90_days_by_theme", by_theme, tuple(by_theme))
    plain = Targets()
    return Targets(block.number("net_per_day", plain.net_per_day, positive=False),
                   block.number("pickup_p90_days", plain.pickup_p90_days),
                   {str(name): themes.number(name, plain.pickup_p90_days) for name in by_theme},
                   block.number("percent_per_section", plain.percent_per_section))


def _dispatch(where: str, raw: object) -> Dispatch:
    keys = ("enabled", "model", "args", "timeout_minutes", "max_per_hour", "max_per_day", "gap_minutes")
    block, plain = _Block(where, raw, keys), Dispatch()
    return Dispatch(block.flag("enabled", plain.enabled), block.text("model", plain.model), block.texts("args"),
                    block.count("timeout_minutes", plain.timeout_minutes),
                    block.count("max_per_hour", CAP_PER_HOUR, high=CAP_PER_HOUR),
                    block.count("max_per_day", CAP_PER_DAY, high=CAP_PER_DAY),
                    block.count("gap_minutes", CAP_GAP_MINUTES, low=CAP_GAP_MINUTES))


def _room(where: str, raw: object) -> Room:
    block = _Block(where, raw, ("name", "member"))
    return Room(block.text("name"), block.text("member"))


def _author_first(where: str, raw: object) -> AuthorFirst:
    block, plain = _Block(where, raw, tuple(AuthorFirst.__dataclass_fields__)), AuthorFirst()
    found = AuthorFirst(block.flag("enabled", plain.enabled), block.count("quiet_hours", plain.quiet_hours),
                        block.count("author_hours", plain.author_hours), block.count("gone_hours", plain.gone_hours))
    if found.quiet_hours >= found.author_hours:
        raise DrainConfigError(f"{where}.quiet_hours must be below author_hours, got {found.quiet_hours} and "
                               f"{found.author_hours}: the author would never be told")
    return found


def _grades_originals(config: Mapping[object, object]) -> bool:
    """``review.grades_originals``; hstack's config loader refuses a malformed ``review`` block, none is judged here."""
    review = config.get("review")
    return isinstance(review, dict) and review.get("grades_originals") is True


def parse(path: str, config: Mapping[object, object]) -> Settings:
    """The settings of a parsed ``.hstack.yaml``; the defaults without the block. ``path`` names every error."""
    plain = Settings()
    block = _Block(f"{path}: {SECTION}", config.get(SECTION, {}), tuple(Settings.__dataclass_fields__))
    return Settings(
        enabled=block.flag("enabled", plain.enabled),
        max_sections=block.count("max_sections", plain.max_sections),
        max_bytes=block.count("max_bytes", plain.max_bytes),
        whole_trackers=block.flag("whole_trackers", not _grades_originals(config)),
        theme_order=_order(block), last_themes=block.texts("last_themes"), deep_roots=block.texts("deep_roots"),
        owners=block.names("owners"), owner_aliases=block.names("owner_aliases"),
        owner_rules=block.names("owner_rules"),
        capacity=block.count("capacity", plain.capacity), ready=block.count("ready", plain.ready),
        hold_hours=block.count("hold_hours", plain.hold_hours),
        branch_idle_hours=block.count("branch_idle_hours", plain.branch_idle_hours),
        unowned_hours=block.count("unowned_hours", plain.unowned_hours),
        launch_percent=block.number("launch_percent", plain.launch_percent),
        room=_room(f"{block.where}.room", block.raw["room"]) if "room" in block.raw else None,
        author_first=_author_first(f"{block.where}.author_first", block.raw.get("author_first", {})),
        targets=_targets(f"{block.where}.targets", block.raw.get("targets", {})),
        dispatch=_dispatch(f"{block.where}.dispatch", block.raw.get("dispatch", {})),
    )
