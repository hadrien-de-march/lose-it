"""The warnings of the brief lint that never refuse a launch (loaded by path from ``brief_lint.py``).

Beside the week's ``Class checks:`` block (``brief_lint_classes.py``), four warnings, each naming the line or the launch
setting that ends it. Each has its switch in ``agent_rules.brief_lint_warnings`` of ``.hstack.yaml``::

    agent_rules:
      brief_lint_warnings:
        effort_floor: medium   # off | medium (default) | high: a code launch below this effort is named
        docs_scope: on         # a critical brief whose `Owns PR:` scope opens as a docs or ledger PR
        estimate: on           # the `Estimate:` line against the measured class (brief_lint_measured.py)
        plan: on               # the `Programme:` line against the plan file (brief_lint_plan.py)

``brief_lint_mode: off`` silences them with the rest of the hook. These four read a header line only where it starts its
line outside a fenced block, so a brief that quotes another brief is not judged by the quote. A check that fails says so
in its own warning, and the launch goes on. A session reviewer's launch is left alone: its gate accepts only the exact
prompt that was prepared, so no line can be added to it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

KNOB, GLOBS_KEY = "brief_lint_warnings", "plan_globs"
FLOORS = ("off", "medium", "high")
SWITCHES = ("docs_scope", "estimate", "plan")
#: ``standing_programmes.plan_globs`` when absent: the default of ``check_standing_programmes.py``.
DEFAULT_GLOBS = ("docs/plans/*.md",)
#: The efforts a launch may set, weakest first (the Agent tool's own list).
EFFORTS = ("low", "medium", "high", "xhigh", "max")
#: The agent type whose prompt is prepared by a tool and must not change.
PREPARED_TYPE = "session-reviewer"
KEYS = ("Task class", "Owns PR", "Changes", "Programme", "Shape", "Estimate", "Effort override")
_HEADER = re.compile(rf"^({'|'.join(KEYS)}): (.*?)[ \t\r]*$", re.MULTILINE)
_FENCED = re.compile(r"^ {0,3}(```+|~~~+)[^\n]*\n.*?^ {0,3}\1[`~]*[ \t\r]*$", re.MULTILINE | re.DOTALL)
#: The one small diff that lowers a ``high`` floor to medium: a single path, then an optional reason.
ONE_FILE = re.compile(r"one-file fix in [^\s,;]+(?:: \S.*)?")
#: An ``Owns PR:`` scope that OPENS as a docs or ledger PR. PROVENANCE: the reference consumer, 1,478 finished critical
#: launches of 2026-11-25 to 12-02: 23 scopes matched and 22 were docs-only diffs, so it warns and never refuses.
DOCS_PR = re.compile(
    r"new: (?:(?:one|a|the) )?(?:reviewed )?(?:docs?[- ]ledger|findings[- ]ledger|issues?[- ]ledger) PR\b.*"
    r"|new: docs(?:\([a-z-]+\))?: .*", re.IGNORECASE)
Load = Callable[[str], ModuleType]


@dataclass(frozen=True)
class Settings:
    """The switches of the four warnings, and where the plan files are."""

    effort_floor: str = "medium"
    docs_scope: bool = True
    estimate: bool = True
    plan: bool = True
    globs: tuple[str, ...] = DEFAULT_GLOBS


def header(text: str) -> dict[str, str]:
    """The first value of each of ``KEYS`` stated alone on its line, outside fenced blocks."""
    found: dict[str, str] = {}
    for key, value in _HEADER.findall(_FENCED.sub("", text)):
        found.setdefault(key, value.strip())
    return found


def _block(config: object, key: str, path: Path) -> dict[object, object]:
    """The mapping ``key`` of ``config``; absent or null is empty, anything else raises naming it."""
    held = config.get(key) if isinstance(config, dict) else None
    if held is not None and not isinstance(held, dict):
        raise ValueError(f"{path}: `{key}` must be a mapping, got {held!r}")
    return held or {}


def _switch(block: Mapping[object, object], key: str, path: Path) -> bool:
    value = {"on": True, "off": False}.get(str(block.get(key, "on")), block.get(key))
    if not isinstance(value, bool):
        raise ValueError(f"{path}: `agent_rules.{KNOB}.{key}` must be on or off, got {value!r}")
    return value


def _globs(block: Mapping[object, object], path: Path) -> tuple[str, ...]:
    globs = block.get(GLOBS_KEY, list(DEFAULT_GLOBS))
    if not isinstance(globs, list) or not globs or not all(
            isinstance(g, str) and g.strip() and not g.startswith("/") and ".." not in g.split("/") for g in globs):
        raise ValueError(f"{path}: `standing_programmes.{GLOBS_KEY}` must be a non-empty list of repo-relative globs, "
                         f"got {globs!r}")
    return tuple(globs)


def settings(root: Path) -> Settings:
    """The switches of ``root/.hstack.yaml``. PyYAML is imported only for a config that names one of the keys read here;
    a value outside its list raises, naming the file and the key."""
    path = root / ".hstack.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Settings()
    if KNOB not in text and GLOBS_KEY not in text:
        return Settings()
    import yaml

    config = yaml.safe_load(text)
    block = _block(_block(config, "agent_rules", path), KNOB, path)
    if unknown := sorted(str(key) for key in set(block) - {"effort_floor", *SWITCHES}):
        raise ValueError(f"{path}: `agent_rules.{KNOB}` has no key {', '.join(unknown)}")
    floor = block.get("effort_floor", "medium")
    floor = "off" if floor is False else floor  # YAML reads an unquoted off as False
    if floor not in FLOORS:
        raise ValueError(f"{path}: `agent_rules.{KNOB}.effort_floor` must be one of {', '.join(FLOORS)}, got {floor!r}")
    docs, estimate, plan = (_switch(block, key, path) for key in SWITCHES)
    return Settings(str(floor), docs, estimate, plan, _globs(_block(config, "standing_programmes", path), path))


def effort_note(lines: Mapping[str, str], effort: str, floor: str) -> str:
    """A launch that writes reviewed code (``Task class: critical``, or ``Changes: code`` under any class) below
    ``floor``. An unset effort is the launch gate's own refusal, so nothing is said of it here."""
    code = lines.get("Changes", "").split(":", 1)[0] == "code"
    if floor == "off" or not effort or not (code or lines.get("Task class") == "critical"):
        return ""
    if effort in EFFORTS and EFFORTS.index(effort) >= EFFORTS.index(floor):
        return ""
    small = floor == "high" and effort == "medium"
    if small and ONE_FILE.fullmatch(lines.get("Effort override", "")):
        return ""
    what = "`Changes: code`" if code else "`Task class: critical`"
    remedy = f"launch it with effort `{floor}` or above"
    if small:
        remedy += ("; for a one-file fix add the line `Effort override: one-file fix in <path>`; a session over its AI "
                   "budget may stay at medium")
    return (f"a {what} brief launched at effort `{effort}`, below the floor `{floor}` "
            f"(`agent_rules.{KNOB}.effort_floor`): {remedy}")


def docs_scope_note(lines: Mapping[str, str], load: Load) -> str:
    """A critical brief that says ``Changes: code`` while its ``Owns PR:`` scope opens as a docs or ledger PR."""
    owns = lines.get("Owns PR", "")
    code = lines.get("Changes", "").split(":", 1)[0] == "code"
    if lines.get("Task class") != "critical" or not code or not DOCS_PR.fullmatch(owns):
        return ""
    advice = load("brief_lint_reclass").reclass(("investigation",), "Changes: docs")
    return (f"a critical brief with `Changes: code` whose `Owns PR: {owns[:60]}` opens as a docs or ledger PR: "
            f"{advice}; a code PR states its code scope first")


def _said(what: str, check: Callable[[], str]) -> str:
    """The warning ``check`` returns, or the one naming why it could not be made."""
    try:
        found = check()
    except Exception as error:  # noqa: BLE001 - not swallowed: the warning names it
        return f"brief_lint: {what} was not checked ({type(error).__name__}: {error})."
    if not found or found.startswith("brief_lint"):  # the class checks word their own warning whole
        return found
    return f"brief_lint WARNING (the launch goes on): {found}."


def notes(text: str, root: Path, launch: Mapping[str, object], load: Load) -> str:
    """Every warning of one brief, one per line. ``launch`` holds the launch's ``model``, ``effort`` and
    ``subagent_type``; ``load`` gives the lint's sibling modules."""
    if launch.get("subagent_type") == PREPARED_TYPE:
        return ""
    model, effort = (str(launch.get(key) or "").strip().lower() for key in ("model", "effort"))
    found = [_said("the `Class checks:` block",
                   lambda: str(load("brief_lint_classes").warning(text, Path(__file__).resolve().parent)))]
    lines = header(text)
    try:
        chosen = settings(root)
    except Exception as error:  # noqa: BLE001 - not swallowed: the warning names it
        found.append("brief_lint: the effort, the scope, the estimate and the plan were not checked "
                     f"({type(error).__name__}: {error}).")
        return "\n".join(note for note in found if note)
    found.append(_said("the effort", lambda: effort_note(lines, effort, chosen.effort_floor)))
    if chosen.docs_scope:
        found.append(_said("the `Owns PR:` scope", lambda: docs_scope_note(lines, load)))
    if chosen.estimate:
        found.append(_said("the `Estimate:` line",
                           lambda: str(load("brief_lint_measured").note(lines, model, effort, root))))
    if chosen.plan and "Programme" in lines:
        found.append(_said("the plan of the `Programme:` line", lambda: str(
            load("brief_lint_plan").note(lines, root, chosen.globs, load("brief_lint_shape")))))
    return "\n".join(note for note in found if note)
