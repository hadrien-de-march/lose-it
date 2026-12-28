"""``review.session`` of ``.hstack.yaml``: whether session reviews run, and which files they may decide.

Read from the base branch, never from the change under review. Absent means off. ``hstack sync`` validates the same
block with ``src/hstack/review_session_knobs.py``; tests/test_session_review/test_session_review_policy.py keeps the two equal.
Python 3.8 and the standard library, but for PyYAML in ``load_settings``.
"""

from __future__ import annotations

import functools
import json
import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from session_review_git import Change

KEY = "review.session"
LATER, LATER_KEYS = "session_lists", ("two_session_paths", "always_tests", "tests_first_paths")
MODES = ("off", "shadow", "low", "on")
LISTS = ("low_paths", "server_only_paths", "never_lent_paths", "two_session_paths", "named_tests", "always_tests",
         "tests_first_paths")
#: The lists in which the word ``defaults`` stands for ``DEFAULT_SERVER_ONLY``.
CLOSED_LISTS = ("server_only_paths", "tests_first_paths")
FLAGS = ("sample_waits", "lent")
TEXTS = "known_harness_texts"
WHOLE = {"sample_percent": (0, 100), "new_session_samples": (0, 1000), "max_diff_bytes": (1, 10_000_000)}
SHARES = ("warn_claude_week_percent_per_day", "min_claude_week_left_percent")
#: hstack's list of the files it renders into a repository, by path.
RENDERED = ".hstack-rendered-hashes.json"
#: What ``server_only_paths`` means when it is left out, and what the word ``defaults`` in it stands for: the gate, CI,
#: hooks, agent settings, accounts, migrations and deploys. Every file hstack renders is closed beside it.
DEFAULT_SERVER_ONLY = (
    ".github/**", ".claude/**", ".codex/**", ".grok/**", ".agents/**", ".safety-hooks/**", "scripts/**", "shell/**",
    "**.hstack*", "**CLAUDE.md*", "**AGENTS.md*", "deploy/**", "infra/**", "ops/**", "**.env*", "**.sql", "**.tf",
    "**.plist", "**migration*", "**alembic*", "**deploy*", "**docker*", "**compose*.y*ml", "**auth*", "**login*",
    "**account*", "**credential*", "**secret*", "**password*", "**permission*", "**token*", "**conftest.py",
    "**pyproject.toml", "**requirements*.txt", "**package.json", "**lock.json", "**lock.yaml", "**.lock")
DEFAULTS = "defaults"
EVERYTHING = ("**",)
#: What no session decides on, whatever a repository writes: this review and its settings, the records of who pushed,
#: the merge gate, the workflows, and what an agent may do. A founder decides, or a server reviewer.
FOUNDERS_ONLY = (
    ".github/**", ".hstack.yaml", ".safety-hooks/**", ".claude/settings*", ".claude/hooks/**",
    ".claude/agents/session-reviewer.md", "**CLAUDE.md*", "**AGENTS.md*",
    *(f"{at}scripts/**{name}*" for at in ("", "**/") for name in (
        "agent-review", "agent_review", "session_review", "session-review", "own_pr_review", "guarded-gh-pr-merge",
        "pr-merge-preflight", "merge_gate", "agent_effort_gate", "pr_push_record", "pr_push_identity", "pr_push_store",
        "pr_push_evidence", "pr_push_verdict")))
#: What the owner's own review never decides on, whatever a repository writes: the same, and the other programs that
#: prove, push or merge a change, in every folder named ``scripts``. Where reviews are lent, another session
#: decides on these.
NEVER_OPEN = (
    *FOUNDERS_ONLY, ".hstack*",
    *(f"{at}scripts/**{name}*" for at in ("", "**/") for name in (
        "server_merge", "merge_hold", "pr-push", "pr_push", "subagent_stop", "managed_drift")))


class SettingsError(ValueError):
    """``review.session`` cannot be used as written; the message names the key."""


class UnknownKey(SettingsError):
    """A key that this copy of the code does not know: refused like any other error, everywhere."""


@dataclass(frozen=True)
class Settings:
    """The validated block. The defaults change nothing: the mode is off."""

    mode: str = "off"
    sample_percent: int = 25
    sample_waits: bool = False
    new_session_samples: int = 0
    max_diff_bytes: int = 100_000
    warn_claude_week_percent_per_day: float = 5.0
    min_claude_week_left_percent: float = 10.0
    low_paths: tuple[str, ...] = ()
    server_only_paths: tuple[str, ...] = DEFAULT_SERVER_ONLY
    known_harness_texts: tuple[str, ...] = ()
    named_tests: tuple[str, ...] = ()
    #: Whether the review of a session that did not write the change may stand in for a server reviewer.
    lent: bool = False
    #: Left out, each of the two closes every file: a list has to open one before a lender decides on it.
    never_lent_paths: tuple[str, ...] = EVERYTHING
    two_session_paths: tuple[str, ...] = EVERYTHING
    always_tests: tuple[str, ...] = ()
    #: What waits for its tests also under ``fast_platform``. None, the key left out, is all that ``server_only`` closes.
    tests_first_paths: tuple[str, ...] | None = None
    #: The files hstack renders, in small letters; from ``with_rendered``, never from the block.
    rendered: frozenset[str] = frozenset()


def _globs(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(glob, str) or not glob.strip() for glob in value):
        raise SettingsError(f"{where} must be a list of file patterns; got {value!r}")
    return tuple(value)


def _with_defaults(globs: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(one for glob in globs for one in (DEFAULT_SERVER_ONLY if glob == DEFAULTS else (glob,)))


def _checksums(value: object, where: str) -> tuple[str, ...]:
    """Whole checksums only: a shortened one could name a second text that nobody read."""
    if not isinstance(value, list):
        raise SettingsError(f"{where} must be a list of sha256 checksums; got {value!r}")
    for entry in value:
        if not isinstance(entry, str) or not re.fullmatch(r"[0-9a-f]{64}", entry):
            raise SettingsError(f"{where} holds {entry!r}, not a sha256 checksum "
                                "(64 characters 0-9 and a-f, in quotes)")
    return tuple(value)


def _share(value: object, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
        raise SettingsError(f"{where} must be a percentage from 0 to 100; got {value!r}")
    return float(value)


def _whole(key: str, value: object, where: str) -> int:
    low, high = WHOLE[key]
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SettingsError(f"{where} must be a whole number from {low} to {high}; got {value!r}")
    return value


def _mode(value: object, where: str) -> str:
    if value is False:  # YAML reads a bare off as false
        return "off"
    if not isinstance(value, str) or value not in MODES:
        raise SettingsError(f'{where} must be one of "off", shadow, low, "on" (in quotes); got {value!r}')
    return value


def _yes_no(value: object, where: str) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{where} must be true or false; got {value!r}")
    return value


def _value(key: str, value: object, where: str) -> object:
    if key == "mode":
        return _mode(value, where)
    if key in FLAGS:
        return _yes_no(value, where)
    if key in LISTS:
        globs = _globs(value, where)
        return _with_defaults(globs) if key in CLOSED_LISTS else globs
    if key == TEXTS:
        return _checksums(value, where)
    if key in WHOLE:
        return _whole(key, value, where)
    if key in SHARES:
        return _share(value, where)
    raise UnknownKey(f"{where} is not a known key")


def _given(review: Mapping[object, object], where: str) -> dict[str, object]:
    """The keys of both blocks. ``session_lists`` holds those added later: a branch runs its own older copy of this file
    against main's setting, refuses a key of ``session`` it does not know, and then records no push."""
    given: dict[str, object] = {}
    for name in ("session", LATER):
        block = review.get(name, {})
        if not isinstance(block, dict):
            raise SettingsError(f"{where}: `review.{name}` must be a mapping; got {block!r}")
        for key, value in block.items():
            if (key in LATER_KEYS) != (name == LATER):
                raise UnknownKey(f"{where}: `review.{name}.{key}` is not a known key of this block")
            given[str(key)] = _value(str(key), value, f"{where}: `review.{name}.{key}`")
    return given


def parse_settings(review: Mapping[object, object], where: str) -> Settings:
    """Both blocks inside the ``review`` mapping; anything malformed or unknown is refused."""
    given = _given(review, where)
    if "session" not in review:
        return Settings()
    settings = Settings(**given)  # type: ignore[arg-type]
    if settings.mode != "off" and all(glob.startswith("!") for glob in settings.server_only_paths):
        raise SettingsError(f"{where}: `{KEY}.server_only_paths` closes nothing while the mode is {settings.mode}: "
                            "nothing is protected")
    if settings.lent and all(glob.startswith("!") for glob in settings.never_lent_paths):
        raise SettingsError(f"{where}: `{KEY}.never_lent_paths` closes nothing while `{KEY}.lent` is true: a lent "
                            "review could change the rules it is judged by")
    if settings.lent and all(glob.startswith("!") for glob in settings.two_session_paths):
        raise SettingsError(f"{where}: `review.{LATER}.two_session_paths` closes nothing while `{KEY}.lent` is true: "
                            "an author could decide on the checks it is judged by")
    return settings


def load_settings(config_text: str, where: str) -> Settings:
    """The settings in the text of a ``.hstack.yaml``."""
    try:
        import yaml
    except ImportError as error:
        raise SettingsError(f"{where}: PyYAML is not installed, so `{KEY}` cannot be read") from error
    try:
        document = yaml.safe_load(config_text)
    except yaml.YAMLError as error:
        raise SettingsError(f"{where} is not valid YAML: {error}") from error
    review = document.get("review", {}) if isinstance(document, dict) else None
    if not isinstance(review, dict):
        raise SettingsError(f"{where} has no usable `review` mapping")
    return parse_settings(review, where)


def with_rendered(settings: Settings, manifest: str) -> Settings:
    """*settings* that also keep every file hstack renders with the server; *manifest* is the text of ``RENDERED``."""
    try:
        files = json.loads(manifest)
    except ValueError as error:
        raise SettingsError(f"main's {RENDERED} is not valid JSON: {error}") from error
    if not isinstance(files, dict) or not files:
        raise SettingsError(f"main's {RENDERED} names no file")
    return replace(settings, rendered=frozenset(str(path).casefold() for path in files))


@functools.lru_cache(maxsize=512)
def _regex(glob: str, any_case: bool) -> re.Pattern[str]:
    """``**`` is any characters, ``*`` and ``?`` stay inside one name."""
    known = {"**": ".*", "*": "[^/]*", "?": "[^/]"}
    tokens = re.split(r"(\*\*|\*|\?)", glob)
    body = "".join(known.get(token) or re.escape(token) for token in tokens)
    return re.compile(rf"\A{body}\Z", re.DOTALL | (re.IGNORECASE if any_case else 0))


def matches(path: str, globs: tuple[str, ...], any_case: bool = False) -> bool:
    return any(_regex(glob, any_case).match(path) for glob in globs)


PLANS = "docs/plans/"


def _closed(path: str, globs: tuple[str, ...], floor: tuple[str, ...]) -> bool:
    """Whether *globs* close *path*. *floor* always does. Else the last entry that matches it, or a folder above it,
    says so: ``!`` in front opens again what an earlier entry closed, in its exact spelling only."""
    if not path.isascii():  # two spellings of one name on a Mac's disk, such as a joined "fl"
        return True
    places = [path]
    while posixpath.dirname(places[-1]):
        places.append(posixpath.dirname(places[-1]))
    if any(matches(place, floor, any_case=True) for place in places):
        return True
    for glob in reversed(globs):
        opens = glob.startswith("!")
        if any(_regex(glob[opens:], any_case=not opens).match(place) for place in places):
            return not opens
    return False


def server_only(path: str, settings: Settings) -> bool:
    """Whether only the server's reviewers may decide on *path*, or a session that did not write it and lends a review.
    What hstack renders always is, like ``NEVER_OPEN``."""
    return path.casefold() in settings.rendered or _closed(path, settings.server_only_paths, NEVER_OPEN)


def never_lent(path: str, settings: Settings) -> bool:
    """Whether *path* is the review itself, the merge gate or a permission of the agents: a founder decides on it, or a
    server reviewer, never a session."""
    return _closed(path, settings.never_lent_paths, FOUNDERS_ONLY)


def two_sessions(path: str, settings: Settings) -> bool:
    """Whether *path* is one its own author never decides on: another session lends the review, and that one decides."""
    return path.casefold() in settings.rendered or _closed(path, settings.two_session_paths, NEVER_OPEN)


def waits_for_tests(path: str, settings: Settings) -> bool:
    """Whether a change of *path* waits for a green test run also under ``fast_platform``: by ``tests_first_paths``, read
    like ``server_only_paths``; an empty list holds nothing back, and without the key the closed list counts."""
    globs = settings.tests_first_paths
    return server_only(path, settings) if globs is None else bool(globs) and _closed(path, globs, ())


def keeps_out(path: str, settings: Settings, lent: bool) -> bool:
    """Whether a review does not decide on *path*: a lent one on a founder's file, the owner's own on a server's file
    or, where reviews are lent, on one that is a founder's or another session's."""
    if lent:
        return never_lent(path, settings)
    if server_only(path, settings):
        return True
    return settings.lent and (never_lent(path, settings) or two_sessions(path, settings))


def low_risk(change: Change, settings: Settings) -> bool:
    """Whether a session review may decide on this file in mode ``low``."""
    if change.path.casefold().startswith(PLANS):  # a plan is a decision, whatever low_paths says
        return False
    if server_only(change.path, settings) or not matches(change.path, settings.low_paths):
        return False
    is_test = posixpath.basename(change.path).startswith("test_") and change.path.endswith(".py")
    return not is_test or (change.removed == 0 and change.status in ("A", "M"))


def refused_paths(changes: Iterable[Change], settings: Settings, lent: bool = False) -> tuple[str, ...]:
    """The files that keep this change with the server's reviewers in the current mode. A review lent by another
    session may cover ``server_only_paths`` but not ``never_lent_paths``; mode ``low`` is the same for both."""
    if settings.mode == "low":
        return tuple(change.path for change in changes if not low_risk(change, settings))
    return tuple(change.path for change in changes if keeps_out(change.path, settings, lent))
