"""The ``issue_flow`` block of ``.hstack.yaml``: every source that opens issues in the repository.

Absent, the repository has not turned the issue flow on: every command says so and exits 0. Present, anything
malformed raises :class:`IssueFlowConfigError` naming the file and the key; ``hstack`` runs this same parser when it
loads the config, so a typo stops the sync::

    issue_flow:
      window_days: 7                  # calendar days `flow` counts, today included (default 7)
      remaining_scope_days: 7         # past this age a task or finding states its remaining scope (default 7)
      timezone: Europe/Paris          # what a person reads; stored data stays UTC (default Europe/Paris)
      close_cap: 3                    # the most issues one `close --apply` closes (default 3)
      hourly_apply: false             # true lets the hourly job close and open pull requests (default false)
      verify_on_review: true          # Agent Review verifies a ledger pull request's lines again (default true)
      past_date_grade: warn           # warn | fail: the board's grade of an open issue past the date it states
      sources:                        # the first source an issue matches owns it, so order matters
        - id: alarm-main-red          # lower-case words joined by dashes, unique
          kind: alarm                 # alarm | outage | tracker | finding | task
          owner: platform
          match:                      # the marker alone matches; else every other field given must hold
            marker: "<!-- main-red"   # what the body opens with
            title: "main red: "       # regular expression, from the start of the title
            labels: [main-red]        # all of them on the issue
            authors: [github-actions]
            not_authors: [some-login]
          dedup: "<!-- main-red:(.+) -->"  # optional: group 1 is the key, one open issue per key
          openers: [scripts/x.py]     # optional: the files that open these issues
          # channel_self_close | ledger_auto | ledger_verified | followup_fixes | ledger_manual
          close: ledger_manual
          condition: "the shard is green on main again"
          clears:                     # optional: the fact `plan` and `close` read; without it they skip the source
            evaluator: board_row      # board_row | fixing_pr_merged | tracker_sealed
            board_row: main_shards    # required by board_row, refused by the others
          max_silence_hours: 6        # optional, only if the opener rewrites the text each run: longer is a WARN
          silent_after: "<!-- over"   # optional, beside it: with this text in the body the hours count no more
          cap: 1                      # required; null when no bound is ruled
          basis: "one rolling issue"  # required: where the cap, or its absence, comes from
          ruling: "..."               # optional

The repository read is ``repo.github``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Final, TypeVar
from zoneinfo import ZoneInfo

from .model import Clears, ClosePath, Evaluator, Kind, Match, Source

SECTION: Final = "issue_flow"
KEYS: Final = frozenset({"window_days", "remaining_scope_days", "timezone", "close_cap", "hourly_apply",
                         "verify_on_review", "past_date_grade", "sources"})
SOURCE_REQUIRED: Final = frozenset({"id", "kind", "owner", "match", "close", "condition", "cap", "basis"})
SOURCE_KEYS: Final = SOURCE_REQUIRED | {"dedup", "openers", "ruling", "clears", "max_silence_hours",
                                           "silent_after"}
MATCH_KEYS: Final = frozenset({"marker", "title", "labels", "authors", "not_authors"})
CLEARS_KEYS: Final = frozenset({"evaluator", "board_row"})
DEFAULT_DAYS: Final = 7
DEFAULT_CLOSE_CAP: Final = 3
#: Titles with nothing in common. A pattern that matches them all (``.+``, ``^.{1,}$``, ``(?!x)``) tells no source
#: apart: it would claim every issue, and no new alarm could ever read as unregistered.
_UNLIKE_TITLES: Final = (
    "main is red after a merge, run 51048525033", "Shard wall budget: 3 shards over 10 min on CX23",
    "[retro F20261203-37f17d] Give gating jobs priority", "`gh` 2.104 refuses escape sequences in a job log",
    "7 of 12 consumers lag the newest release", "\u00c9chec du d\u00e9ploiement, h\u00f4te injoignable (#12)",
)
DEFAULT_TIMEZONE: Final = "Europe/Paris"
_ID: Final = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
_REPO: Final = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
Choice = TypeVar("Choice", bound=Enum)


class IssueFlowConfigError(ValueError):
    """`.hstack.yaml` cannot give the issue flow its settings; the message names the file and the key."""


class PastDateGrade(Enum):
    """What the board says of an open issue past the date its own text states."""

    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class Settings:
    sources: tuple[Source, ...]
    window_days: int
    remaining_scope_days: int
    timezone: ZoneInfo
    close_cap: int = DEFAULT_CLOSE_CAP
    hourly_apply: bool = False
    verify_on_review: bool = True
    past_date_grade: PastDateGrade = PastDateGrade.WARN


def _mapping(where: str, raw: object, allowed: frozenset[str],
             required: frozenset[str] = frozenset()) -> Mapping[object, object]:
    if not isinstance(raw, dict):
        raise IssueFlowConfigError(f"{where} must be a mapping, got {raw!r}")
    unknown = sorted(str(key) for key in raw if key not in allowed)
    if unknown:
        raise IssueFlowConfigError(f"{where} has unknown keys {unknown}; allowed: {sorted(allowed)}")
    missing = sorted(required - {str(key) for key in raw})
    if missing:
        raise IssueFlowConfigError(f"{where} lacks the required keys {missing}")
    return raw


def _text(where: str, raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise IssueFlowConfigError(f"{where} must be a non-empty string, got {raw!r}")
    return raw


def _texts(where: str, raw: object) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise IssueFlowConfigError(f"{where} must be a non-empty list of strings, got {raw!r}")
    return tuple(_text(f"{where}[{index}]", item) for index, item in enumerate(raw))


def _count(where: str, raw: object) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 1:
        raise IssueFlowConfigError(f"{where} must be a whole number >= 1, got {raw!r}")
    return raw


def _flag(where: str, raw: object) -> bool:
    if not isinstance(raw, bool):
        raise IssueFlowConfigError(f"{where} must be true or false, got {raw!r}")
    return raw


def _choice(where: str, raw: object, options: type[Choice]) -> Choice:
    for option in options:
        if raw == option.value:
            return option
    raise IssueFlowConfigError(f"{where} must be one of {[option.value for option in options]}, got {raw!r}")


def _pattern(where: str, raw: object, *, groups: int = 0) -> re.Pattern[str]:
    try:
        pattern = re.compile(_text(where, raw), re.MULTILINE)
    except re.error as exc:
        raise IssueFlowConfigError(f"{where}: {raw!r} is not a regular expression: {exc}") from exc
    if pattern.groups < groups:
        raise IssueFlowConfigError(f"{where}: {raw!r} needs a group: group 1 is the dedup key")
    return pattern


def _match(where: str, raw: object) -> Match:
    section = _mapping(where, raw, MATCH_KEYS)
    if not section:
        raise IssueFlowConfigError(f"{where} declares nothing: such a source would claim no issue")
    title = _pattern(f"{where}.title", section["title"]) if "title" in section else None
    if title is not None and (title.match("") or all(title.match(sample) for sample in _UNLIKE_TITLES)):
        raise IssueFlowConfigError(f"{where}.title: {title.pattern!r} matches every title, so no issue could ever "
                                   "read as unregistered")
    names = {key: frozenset(_texts(f"{where}.{key}", section[key]))
             for key in ("labels", "authors", "not_authors") if key in section}
    return Match(marker=_text(f"{where}.marker", section["marker"]) if "marker" in section else None, title=title,
                 labels=names.get("labels", frozenset()), authors=names.get("authors", frozenset()),
                 not_authors=names.get("not_authors", frozenset()))


def _clears(where: str, raw: object) -> Clears:
    section = _mapping(where, raw, CLEARS_KEYS, frozenset({"evaluator"}))
    evaluator = _choice(f"{where}.evaluator", section["evaluator"], Evaluator)
    if (evaluator is Evaluator.BOARD_ROW) != ("board_row" in section):
        raise IssueFlowConfigError(f"{where}: `board_row` names the row the `board_row` evaluator reads: that evaluator "
                                   "requires it, the others refuse it")
    return Clears(evaluator, _text(f"{where}.board_row", section["board_row"]) if "board_row" in section else "")


def _source(where: str, raw: object) -> Source:
    row = _mapping(where, raw, SOURCE_KEYS, SOURCE_REQUIRED)
    identifier = _text(f"{where}.id", row["id"])
    if not _ID.fullmatch(identifier):
        raise IssueFlowConfigError(f"{where}.id: {identifier!r} is not lower-case words joined by dashes")
    where = f"{where} (`{identifier}`)"
    if "silent_after" in row and "max_silence_hours" not in row:
        raise IssueFlowConfigError(f"{where}.silent_after ends the hours of `max_silence_hours`: set both")
    return Source(
        id=identifier, kind=_choice(f"{where}.kind", row["kind"], Kind), owner=_text(f"{where}.owner", row["owner"]),
        match=_match(f"{where}.match", row["match"]), close=_choice(f"{where}.close", row["close"], ClosePath),
        condition=_text(f"{where}.condition", row["condition"]),
        cap=None if row["cap"] is None else _count(f"{where}.cap", row["cap"]),
        basis=_text(f"{where}.basis", row["basis"]),
        dedup=_pattern(f"{where}.dedup", row["dedup"], groups=1) if "dedup" in row else None,
        openers=_texts(f"{where}.openers", row["openers"]) if "openers" in row else (),
        ruling=_text(f"{where}.ruling", row["ruling"]) if "ruling" in row else "",
        clears=_clears(f"{where}.clears", row["clears"]) if "clears" in row else None,
        max_silence_hours=(_count(f"{where}.max_silence_hours", row["max_silence_hours"])
                           if "max_silence_hours" in row else None),
        silent_after=_text(f"{where}.silent_after", row["silent_after"]) if "silent_after" in row else "",
    )


def _sources(where: str, raw: object) -> tuple[Source, ...]:
    if not isinstance(raw, list) or not raw:
        raise IssueFlowConfigError(f"{where} must be a non-empty list of sources, got {raw!r}")
    sources = tuple(_source(f"{where}[{index}]", item) for index, item in enumerate(raw))
    ids = [source.id for source in sources]
    twins = sorted({name for name in ids if ids.count(name) > 1})
    if twins:
        raise IssueFlowConfigError(f"{where}: two sources share the id {twins}")
    return sources


def _timezone(where: str, raw: object) -> ZoneInfo:
    name = _text(where, raw)
    try:
        return ZoneInfo(name)
    except (OSError, ValueError) as exc:  # ZoneInfoNotFoundError is a KeyError, caught below
        raise IssueFlowConfigError(f"{where}: {name!r} is not a time zone: {exc}") from exc
    except KeyError as exc:
        raise IssueFlowConfigError(f"{where}: {name!r} is not a known time zone") from exc


def parse(path: str, config: Mapping[object, object]) -> Settings | None:
    """The settings a parsed ``.hstack.yaml`` declares, or ``None`` without the block; ``path`` names every error."""
    if SECTION not in config:
        return None
    where = f"{path}: {SECTION}"
    block = _mapping(where, config[SECTION], KEYS, frozenset({"sources"}))
    return Settings(
        sources=_sources(f"{where}.sources", block["sources"]),
        window_days=_count(f"{where}.window_days", block.get("window_days", DEFAULT_DAYS)),
        remaining_scope_days=_count(f"{where}.remaining_scope_days", block.get("remaining_scope_days", DEFAULT_DAYS)),
        timezone=_timezone(f"{where}.timezone", block.get("timezone", DEFAULT_TIMEZONE)),
        close_cap=_count(f"{where}.close_cap", block.get("close_cap", DEFAULT_CLOSE_CAP)),
        hourly_apply=_flag(f"{where}.hourly_apply", block.get("hourly_apply", False)),
        verify_on_review=_flag(f"{where}.verify_on_review", block.get("verify_on_review", True)),
        past_date_grade=_choice(f"{where}.past_date_grade", block.get("past_date_grade", "warn"), PastDateGrade),
    )


def env_prefix_of(config: Mapping[object, object]) -> str:
    """``repo.env_var_prefix``: what the repository's own variables start with (``HSTACK`` without one)."""
    repo = config.get("repo")
    prefix = repo.get("env_var_prefix") if isinstance(repo, dict) else None
    return prefix if isinstance(prefix, str) and prefix else "HSTACK"


def repo_of(path: str, config: Mapping[object, object]) -> str:
    """``repo.github`` as ``owner/name``: the repository whose issues are read."""
    repo = config.get("repo")
    github = repo.get("github") if isinstance(repo, dict) else None
    if not isinstance(github, str) or not _REPO.fullmatch(github):
        raise IssueFlowConfigError(f"{path}: repo.github must be `owner/name`, got {github!r}")
    return github


def read(path: Path) -> Mapping[object, object]:
    """The ``.hstack.yaml`` at ``path`` as a mapping; a missing or unreadable file raises, naming it."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        raise IssueFlowConfigError(f"{path}: cannot be read: {type(exc).__name__}: {exc}") from exc
    return loaded(str(path), text)


def loaded(where: str, text: str) -> Mapping[object, object]:
    """The text of a ``.hstack.yaml`` as a mapping; ``where`` names the file in every error."""
    try:
        import yaml

        config: object = yaml.safe_load(text)
    except Exception as exc:  # PyYAML missing or bad YAML: one answer, with the cause named
        raise IssueFlowConfigError(f"{where}: cannot be read: {type(exc).__name__}: {exc}") from exc
    if not isinstance(config, dict):
        raise IssueFlowConfigError(f"{where}: is not a mapping")
    return config
